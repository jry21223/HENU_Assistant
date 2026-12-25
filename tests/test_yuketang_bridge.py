"""Offline integration tests for the self-hosted yuketang_bridge server."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import requests

from henu_plugin import bridge_client, yuketang_config
from yuketang_bridge.config_adapter import build_upstream_config
from yuketang_bridge.protocol import canonical_hash, open_envelope, seal_envelope
from yuketang_bridge.server import create_server
from yuketang_bridge.state import BridgeState

SECRET = "test-secret-key-at-least-32-bytes-long!"


@pytest.fixture()
def bridge_server(tmp_path: Path):
    daemon_dir = tmp_path / "upstream"
    state_dir = tmp_path / "state"
    state = BridgeState(state_dir, daemon_dir=daemon_dir, daemon_wired=True)
    server = create_server("127.0.0.1", 0, SECRET, state)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://{host}:{port}"
    try:
        yield url, state, daemon_dir
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _rpc(url: str, path: str, payload: dict, *, secret: str = SECRET) -> dict:
    body = bridge_client._seal(secret, path, payload)
    resp = requests.post(url + path, data=body, headers={"Content-Type": "application/json"}, timeout=5)
    assert resp.status_code == 200, resp.text
    return bridge_client._open(secret, path, resp.content)


def test_healthz(bridge_server):
    url, _, _ = bridge_server
    resp = requests.get(url + "/healthz", timeout=5)
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_protocol_hash_and_replay_protection(bridge_server):
    url, _, _ = bridge_server
    cfg = yuketang_config.sanitize_config(yuketang_config.default_config())
    assert canonical_hash(cfg) == bridge_client.canonical_hash(cfg)

    body = bridge_client._seal(SECRET, "/v1/status", {"openid": "qq-replay"})
    first = requests.post(url + "/v1/status", data=body, headers={"Content-Type": "application/json"}, timeout=5)
    assert first.status_code == 200
    replay = requests.post(url + "/v1/status", data=body, headers={"Content-Type": "application/json"}, timeout=5)
    assert replay.status_code == 401

    bad = bridge_client._seal("wrong-secret-0123456789abcdef", "/v1/status", {"openid": "qq-replay"})
    rejected = requests.post(url + "/v1/status", data=bad, headers={"Content-Type": "application/json"}, timeout=5)
    assert rejected.status_code == 401


def test_config_push_status_export_and_logout(bridge_server):
    url, _, daemon_dir = bridge_server
    cfg = yuketang_config.default_config()
    cfg["enabled"] = True
    cfg["exam"]["classroomWhiteList"] = ["高数一班"]
    cfg["exam"]["llm"] = True
    cfg["exam"]["an"] = True
    sanitized = yuketang_config.sanitize_config(cfg)
    digest = bridge_client.canonical_hash(sanitized)

    pushed = _rpc(url, "/v1/config", {"openid": "user-1001", "config": sanitized, "hash": digest})
    assert pushed == {"ok": True, "hash": digest}

    exported = json.loads((daemon_dir / "config.json").read_text(encoding="utf-8"))
    users = exported["yuketang"]["users"]
    assert len(users) == 1
    assert users[0]["enabled"] is True
    assert users[0]["exam"]["classroomWhiteList"] == ["高数一班"]
    assert users[0]["exam"]["useAI"] is True
    assert users[0]["exam"]["autoSubmitAnswers"] is True
    assert users[0]["exam"]["sendPaper"] is False

    status = _rpc(url, "/v1/status", {"openid": "user-1001"})
    assert status["ok"] is True
    assert status["daemon_wired"] is True
    assert status["config_present"] is True
    assert status["config_hash"] == digest
    assert "user-1001" in status["daemon"]["openids"]
    assert 0 <= status["daemon"]["age_s"] <= 75
    assert status["capabilities"]["leases"] is True
    assert status["capabilities"]["tasks"] is True

    logged_out = _rpc(url, "/v1/logout", {"openid": "user-1001"})
    assert logged_out["ok"] is True
    status_after = _rpc(url, "/v1/status", {"openid": "user-1001"})
    assert "user-1001" not in status_after["daemon"]["openids"]


def test_login_session_lifecycle(bridge_server):
    url, _, _ = bridge_server
    started = _rpc(url, "/v1/login/password", {"openid": "user-1002", "account": "13800000000", "password": "fake"})
    assert started["ok"] is True
    sid = started["session_id"]
    result = _rpc(url, "/v1/login/result", {"session_id": sid})
    assert result["ok"] is True
    assert result["status"] == "pending"


def test_exclusive_lease_and_conflict(bridge_server):
    url, state, _ = bridge_server
    first = _rpc(url, "/v1/lease/acquire", {
        "openid": "user-2001", "classroom_id": "100", "assessment_type": "quiz",
        "assessment_id": "999", "owner": "worker-a", "mode": "takeover", "ttl_s": 60,
    })
    assert first["ok"] is True
    assert first["reused"] is False
    lease_id = first["lease"]["lease_id"]

    # Same owner reuses lease cleanly
    reused = _rpc(url, "/v1/lease/acquire", {
        "openid": "user-2001", "classroom_id": "100", "assessment_type": "quiz",
        "assessment_id": "999", "owner": "worker-a", "mode": "takeover", "ttl_s": 60,
    })
    assert reused["ok"] is True
    assert reused["reused"] is True

    # Conflicting writer is rejected
    conflict = _rpc(url, "/v1/lease/acquire", {
        "openid": "user-2001", "classroom_id": "100", "assessment_type": "quiz",
        "assessment_id": "999", "owner": "direct-cli", "mode": "direct", "ttl_s": 60,
    })
    assert conflict["ok"] is False
    assert conflict["error_code"] == "lease_conflict"

    # Another user cannot release someone else's lease
    forbidden = _rpc(url, "/v1/lease/release", {"openid": "user-other", "lease_id": lease_id})
    assert forbidden["ok"] is False
    assert forbidden["error_code"] == "lease_forbidden"

    # Owner releases lease; direct writer can now acquire
    released = _rpc(url, "/v1/lease/release", {"openid": "user-2001", "lease_id": lease_id})
    assert released["ok"] is True and released["released"] is True

    now_ok = _rpc(url, "/v1/lease/acquire", {
        "openid": "user-2001", "classroom_id": "100", "assessment_type": "quiz",
        "assessment_id": "999", "owner": "direct-cli", "mode": "direct", "ttl_s": 60,
    })
    assert now_ok["ok"] is True

    # Force expiry and verify recovery
    state._data["leases"]["user-2001|quiz|100|999"]["expires_at"] = time.time() - 1
    recovered = _rpc(url, "/v1/lease/acquire", {
        "openid": "user-2001", "classroom_id": "100", "assessment_type": "quiz",
        "assessment_id": "999", "owner": "worker-b", "mode": "takeover", "ttl_s": 60,
    })
    assert recovered["ok"] is True


def test_task_idempotency_receipt_and_no_auto_submit(bridge_server):
    url, _, _ = bridge_server
    # auto_submit=True is strictly rejected
    denied = _rpc(url, "/v1/task/submit", {
        "openid": "user-3001", "classroom_id": "200", "assessment_type": "quiz",
        "assessment_id": "555", "auto_submit": True,
    })
    assert denied["ok"] is False
    assert denied["error_code"] == "auto_submit_disallowed"

    # First submit creates task and acquires takeover lease
    created = _rpc(url, "/v1/task/submit", {
        "openid": "user-3001", "classroom_id": "200", "assessment_type": "quiz",
        "assessment_id": "555", "question_count": 20,
    })
    assert created["ok"] is True
    assert created["reused"] is False
    task_id = created["task"]["task_id"]
    lease_id = created["lease"]["lease_id"]
    assert created["task"]["submission_state"] == "not_submitted"

    # Duplicate submit reuses the active task
    dup = _rpc(url, "/v1/task/submit", {
        "openid": "user-3001", "classroom_id": "200", "assessment_type": "quiz",
        "assessment_id": "555", "question_count": 20,
    })
    assert dup["ok"] is True
    assert dup["reused"] is True
    assert dup["task"]["task_id"] == task_id

    # Wrong lease_id cannot update task
    bad_upd = _rpc(url, "/v1/task/update", {
        "openid": "user-3001", "task_id": task_id, "lease_id": "lease-wrong",
        "status": "saved", "saved_count": 20,
    })
    assert bad_upd["ok"] is False
    assert bad_upd["error_code"] == "lease_mismatch"

    # Valid lease updates progress to saved (not_submitted) and releases lease
    saved = _rpc(url, "/v1/task/update", {
        "openid": "user-3001", "task_id": task_id, "lease_id": lease_id,
        "status": "saved", "saved_count": 20, "question_count": 20,
        "submission_state": "not_submitted",
        "receipt": {"verified_cache": True},
    })
    assert saved["ok"] is True
    assert saved["task"]["status"] == "saved"
    assert saved["task"]["saved_count"] == 20
    assert saved["task"]["submission_state"] == "not_submitted"

    # Status query returns the durable receipt
    fetched = _rpc(url, "/v1/task/status", {"openid": "user-3001", "task_id": task_id})
    assert fetched["ok"] is True
    assert fetched["task"]["receipt"] == {"verified_cache": True}

    # Lease was released on terminal status, so direct CLI can now acquire it
    direct = _rpc(url, "/v1/lease/acquire", {
        "openid": "user-3001", "classroom_id": "200", "assessment_type": "quiz",
        "assessment_id": "555", "owner": "direct-cli", "mode": "direct",
    })
    assert direct["ok"] is True


def test_config_adapter_mapping():
    cfg = yuketang_config.default_config()
    cfg["enabled"] = True
    cfg["lesson"]["autoEnter"] = True
    cfg["lesson"]["llm"] = False
    cfg["exam"]["llm"] = True
    cfg["exam"]["an"] = False
    cfg["exam"]["isMaster"] = True
    cfg["exam"]["isSlave"] = False
    cfg["other"]["classroomCodeList"] = ["6CXASA"]
    extras = {
        "send": {
            "services": [
                {"name": "wechat", "enabled": False, "type": "wechat"},
                {"name": "dingtalk", "enabled": True, "type": "dingtalk"},
                {"name": "feishu", "enabled": True, "type": "feishu"},
            ]
        },
        "llm": {"models": [{"name": "custom-model", "enabled": True}]},
    }
    upstream = build_upstream_config({"qq-1": cfg}, extras=extras)
    user = upstream["yuketang"]["users"][0]
    assert user["lesson"]["autoLocationCheckin"] is True
    assert user["lesson"]["autoReadAnnouncements"] is True
    assert user["lesson"]["autoOnlineLearning"] is True
    assert user["lesson"]["notifySlideChanges"] is True
    assert user["lesson"]["sendSlides"] is False
    assert user["lesson"]["useAI"] is False
    assert user["exam"]["useAI"] is True
    assert user["exam"]["autoSubmitAnswers"] is False
    assert user["exam"]["sendPaper"] is False
    assert user["exam"]["isMaster"] is True
    assert user["exam"]["isSlave"] is False
    assert user["other"]["classroomCodeList"] == ["6CXASA"]
    assert user["services"] == ["dingtalk", "feishu"]
    assert upstream["llm"]["models"][0]["name"] == "custom-model"


def test_envelope_roundtrip_compat():
    payload = {"ok": True, "msg": "合成测试"}
    raw = seal_envelope(SECRET, "/v1/status", payload)
    assert bridge_client._open(SECRET, "/v1/status", raw) == payload
    raw2 = bridge_client._seal(SECRET, "/v1/status", payload)
    assert open_envelope(SECRET, "/v1/status", raw2) == payload


class _FakeQuizClient:
    """Synthetic 20-question quiz matching the required shape (never submits)."""

    def __init__(self, *, fail_save: bool = False):
        self.fail_save = fail_save
        self.revision = "rev-sim-20"
        self.saved: dict[str, object] = {}
        self.submitted = False
        # 1-7 fill, 8 single, 9 multi, 10-14 fill, 15-16 single, 17-18 multi, 19-20 fill
        fill_blanks = {
            1: 1, 2: 2, 3: 3, 4: 1, 5: 2, 6: 3, 7: 3,
            10: 3, 11: 4, 12: 12, 13: 6, 14: 2,
            19: 3, 20: 5,
        }
        self.questions: dict[int, dict] = {}
        for idx in range(1, 21):
            if idx in fill_blanks:
                self.questions[idx] = {
                    "number": str(idx),
                    "type": "fill_blank",
                    "blanks": fill_blanks[idx],
                    "revision": self.revision,
                }
            elif idx in {8, 15, 16}:
                self.questions[idx] = {
                    "number": str(idx),
                    "type": "single_choice",
                    "options": ["A", "B", "C", "D"],
                    "revision": self.revision,
                }
            else:
                self.questions[idx] = {
                    "number": str(idx),
                    "type": "multiple_choice",
                    "options": ["A", "B", "C", "D"],
                    "revision": self.revision,
                }

    def show(self) -> dict:
        return {
            "success": True,
            "quiz": {
                "status": 2 if self.submitted else 1,
                "question_count": 20,
                "saved_count": len(self.saved),
                "revision": self.revision,
            },
        }

    def question(self, index: int) -> dict:
        return {"success": True, "question": self.questions[index]}

    def save(self, revision: str, answers_json: str) -> dict:
        if self.fail_save:
            return {"success": False, "error_code": "upstream_timeout"}
        assert revision == self.revision
        data = json.loads(answers_json)
        self.saved = data
        return {"success": True, "saved_count": len(self.saved)}


def _synthetic_answer(question: dict):
    qtype = question["type"]
    if qtype == "fill_blank":
        return [f"ans-{question['number']}-{b}" for b in range(1, question["blanks"] + 1)]
    if qtype == "single_choice":
        return ["A"]
    return ["A", "C"]


def test_quiz_worker_20q_draft_only_and_receipt(tmp_path: Path):
    from yuketang_bridge.quiz_worker import QuizTakeoverWorker

    state = BridgeState(tmp_path / "state", daemon_wired=True)
    worker = QuizTakeoverWorker(state, owner="wsl-worker-1")
    client = _FakeQuizClient()

    result = worker.run_once(
        openid="user-4001",
        classroom_id="300",
        quiz_id="777",
        quiz_client=client,
        answer_provider=_synthetic_answer,
    )
    assert result["ok"] is True
    assert result["reused"] is False
    task = result["task"]
    assert task["status"] == "saved"
    assert task["saved_count"] == 20
    assert task["question_count"] == 20
    assert task["submission_state"] == "not_submitted"
    assert task["auto_submit"] is False
    assert task["receipt"]["verified_cache"] is True
    assert client.submitted is False
    assert len(client.saved["12"]) == 12
    assert len(client.saved["20"]) == 5

    # After terminal status, lease is released so another direct op is allowed.
    lease = state.acquire_lease(
        "user-4001", "300", "quiz", "777", owner="direct-cli", mode="direct"
    )
    assert lease["ok"] is True


def test_quiz_worker_failure_marks_failed_and_releases_lease(tmp_path: Path):
    from yuketang_bridge.quiz_worker import QuizTakeoverWorker

    state = BridgeState(tmp_path / "state", daemon_wired=True)
    worker = QuizTakeoverWorker(state, owner="wsl-worker-2")
    client = _FakeQuizClient(fail_save=True)

    result = worker.run_once(
        openid="user-4002",
        classroom_id="300",
        quiz_id="778",
        quiz_client=client,
        answer_provider=_synthetic_answer,
    )
    assert result["ok"] is False
    assert result["error_code"] == "quiz_takeover_failed"
    assert result["retry_safe"] is False

    fetched = state.get_task("user-4002", result["task_id"])
    assert fetched["ok"] is True
    assert fetched["task"]["status"] == "failed"
    assert fetched["task"]["submission_state"] == "unverified"
    assert fetched["task"]["last_error"] == "upstream_timeout"

    # Lease released cleanly so operator can inspect/recover.
    status = state.status("user-4002")
    assert status["leases"] == []
