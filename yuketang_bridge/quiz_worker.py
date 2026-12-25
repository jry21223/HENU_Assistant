"""Type=4 student quiz auto-takeover worker coordinating through BridgeState.

Acquires an exclusive lease via BridgeState.submit_task(), reads questions
through an authorized quiz client (real RainQuiz or compatible test double),
collects structured answers from an injected answer_provider, saves DRAFT
answers only (never submits final paper), verifies official readback, and
persists a durable receipt before releasing the lease.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from typing import Any, Callable

from yuketang_bridge.state import BridgeState, DEFAULT_LEASE_TTL

AnswerProvider = Callable[[dict[str, Any]], Any]


class QuizTakeoverWorker:
    def __init__(
        self,
        state: BridgeState,
        *,
        owner: str = "bridge-quiz-worker",
        ttl_s: float = DEFAULT_LEASE_TTL,
        max_workers: int = 4,
    ) -> None:
        self.state = state
        self.owner = owner
        self.ttl_s = ttl_s
        self.max_workers = max(1, int(max_workers))

    def run_once(
        self,
        *,
        openid: str,
        classroom_id: str,
        quiz_id: str,
        quiz_client: Any,
        answer_provider: AnswerProvider,
        task_id: str | None = None,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute one draft-only takeover pass for a type=4 quiz.

        When task_id + lease_id are provided (by TaskDispatcher), reuses the
        already-enqueued task/lease instead of creating a new one.
        """
        overview = quiz_client.show()
        if not overview.get("success") or not isinstance(overview.get("quiz"), dict):
            if task_id and lease_id:
                self.state.update_task(
                    openid, task_id, lease_id, status="failed",
                    submission_state="unverified",
                    last_error=str(overview.get("error_code") or "quiz_overview_failed"),
                )
            return {
                "ok": False,
                "error_code": overview.get("error_code", "quiz_overview_failed"),
                "msg": overview.get("msg", "无法读取测验状态"),
            }
        quiz = overview["quiz"]
        question_count = quiz.get("question_count")
        status = quiz.get("status")
        if status == 2:
            if task_id and lease_id:
                self.state.update_task(
                    openid, task_id, lease_id, status="submitted",
                    saved_count=quiz.get("saved_count"),
                    question_count=question_count if type(question_count) is int else None,
                    submission_state="submitted",
                    last_error="quiz_already_submitted",
                )
            return {
                "ok": False,
                "error_code": "quiz_already_submitted",
                "msg": "测验已交卷，拒绝自动接管写入",
            }
        if status != 1:
            if task_id and lease_id:
                self.state.update_task(
                    openid, task_id, lease_id, status="failed",
                    submission_state="not_submitted",
                    last_error="quiz_not_in_progress",
                )
            return {
                "ok": False,
                "error_code": "quiz_not_in_progress",
                "msg": "测验尚未处于进行中状态，请先由本人确认开始",
            }
        if not isinstance(question_count, int) or question_count <= 0:
            if task_id and lease_id:
                self.state.update_task(
                    openid, task_id, lease_id, status="failed",
                    submission_state="unverified",
                    last_error="quiz_invalid_question_count",
                )
            return {
                "ok": False,
                "error_code": "quiz_invalid_question_count",
                "msg": "测验题数无效",
            }

        # Step 1: Acquire task & exclusive lease if not supplied by dispatcher.
        if not task_id or not lease_id:
            submitted = self.state.submit_task(
                openid,
                classroom_id,
                "quiz",
                quiz_id,
                owner=self.owner,
                question_count=question_count,
                auto_submit=False,
                ttl_s=self.ttl_s,
            )
            if not submitted.get("ok"):
                return submitted
            if submitted.get("reused"):
                return {
                    "ok": True,
                    "reused": True,
                    "task": submitted["task"],
                    "msg": "已有进行中的接管任务，未重复创建",
                }
            task_id = submitted["task"]["task_id"]
            lease_id = submitted["lease"]["lease_id"]

        try:
            self.state.update_task(
                openid,
                task_id,
                lease_id,
                status="running",
                saved_count=quiz.get("saved_count") or 0,
                question_count=question_count,
                submission_state="not_submitted",
            )

            # Determine already-cached answers when real RainQuiz snapshot() exists.
            cached_ids: set[str] = set()
            if callable(getattr(quiz_client, "snapshot", None)):
                snap = quiz_client.snapshot()
                cache = getattr(snap, "cache", None)
                if isinstance(cache, dict):
                    cached_ids = {str(k) for k, v in cache.items() if v}

            # Step 2: Fetch each unanswered question and solve concurrently.
            pending: list[tuple[int, str, dict[str, Any]]] = []
            revision = str(quiz.get("paper_revision") or quiz.get("revision") or "")
            for idx in range(1, question_count + 1):
                q_resp = quiz_client.question(idx)
                if not q_resp.get("success") or not isinstance(q_resp.get("question"), dict):
                    raise RuntimeError(f"question_{idx}_unavailable")
                question = q_resp["question"]
                if not revision:
                    revision = str(question.get("paper_revision") or question.get("revision") or "")
                key = str(question.get("problem_id") or question.get("number") or idx)
                if key in cached_ids:
                    continue
                pending.append((idx, key, question))

            answers: dict[str, Any] = {}
            if pending:
                if self.max_workers <= 1 or len(pending) == 1:
                    for idx, key, question in pending:
                        answer = answer_provider(question)
                        if answer is None:
                            raise RuntimeError(f"answer_{idx}_missing")
                        answers[key] = answer
                else:
                    with ThreadPoolExecutor(max_workers=min(self.max_workers, len(pending))) as pool:
                        futures = [(idx, key, pool.submit(answer_provider, question)) for idx, key, question in pending]
                        for idx, key, fut in futures:
                            answer = fut.result()
                            if answer is None:
                                raise RuntimeError(f"answer_{idx}_missing")
                            answers[key] = answer

            # Step 3: Save DRAFT answers only (never auto-submit final paper).
            if answers:
                save_resp = quiz_client.save(revision, json.dumps(answers, ensure_ascii=False))
                if not save_resp.get("success"):
                    error_code = str(save_resp.get("error_code") or "quiz_save_failed")
                    raise RuntimeError(error_code)

            # Step 4: Verify via official readback.
            after = quiz_client.show()
            if not after.get("success") or not isinstance(after.get("quiz"), dict):
                raise RuntimeError("quiz_readback_failed")
            after_quiz = after["quiz"]
            saved_count = int(after_quiz.get("saved_count") or 0)
            submission_state = "submitted" if after_quiz.get("status") == 2 else "not_submitted"

            updated = self.state.update_task(
                openid,
                task_id,
                lease_id,
                status="saved",
                saved_count=saved_count,
                question_count=question_count,
                submission_state=submission_state,
                receipt={
                    "verified_cache": saved_count == question_count,
                    "answered_keys": sorted(answers.keys(), key=lambda x: (len(x), x)),
                    "skipped_cached_count": len(cached_ids),
                    "saved_count": saved_count,
                    "question_count": question_count,
                    "auto_submit": False,
                },
            )
            return {
                "ok": updated.get("ok", False),
                "reused": False,
                "task": updated.get("task"),
            }
        except Exception as exc:
            self.state.update_task(
                openid,
                task_id,
                lease_id,
                status="failed",
                submission_state="unverified",
                last_error=str(exc),
            )
            return {
                "ok": False,
                "error_code": "quiz_takeover_failed",
                "msg": str(exc),
                "task_id": task_id,
                "retry_safe": False,
            }
