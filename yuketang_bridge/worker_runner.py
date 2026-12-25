"""Background task dispatcher wiring queued takeover tasks to real workers."""
from __future__ import annotations

import threading
from typing import Any

from yuketang_bridge.llm_solver import resolve_llm_config, solve_question
from yuketang_bridge.quiz_worker import QuizTakeoverWorker
from yuketang_bridge.state import BridgeState


class TaskDispatcher:
    def __init__(self, state: BridgeState, *, poll_interval_s: float = 2.0) -> None:
        self.state = state
        self.poll_interval_s = poll_interval_s
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.quiz_worker = QuizTakeoverWorker(state, owner="bridge-dispatcher")

    def notify(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ykt-task-dispatch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            task = self.state.next_queued_task()
            if task is None:
                self._wake.wait(timeout=self.poll_interval_s)
                self._wake.clear()
                continue
            self._run_task(task)

    def _run_task(self, task: dict[str, Any]) -> None:
        openid = task["openid"]
        task_id = task["task_id"]
        lease_id = task["lease_id"]
        classroom_id = task["classroom_id"]
        assessment_type = task["assessment_type"]
        assessment_id = task["assessment_id"]

        cookie_info = self.state.get_cookie(openid)
        if not isinstance(cookie_info, dict) or not cookie_info.get("cookie"):
            self.state.update_task(
                openid, task_id, lease_id, status="failed",
                submission_state="not_submitted", last_error="rain_login_required",
            )
            return

        llm_cfg = resolve_llm_config(self.state.get_extras())
        if llm_cfg is None:
            self.state.update_task(
                openid, task_id, lease_id, status="failed",
                submission_state="not_submitted", last_error="llm_unconfigured",
            )
            return

        if assessment_type != "quiz":
            # Exam auto-takeover runs through the supervised thuhollow2/yuketang daemon
            # when configured with classroomWhiteList and valid session.
            self.state.update_task(
                openid, task_id, lease_id, status="failed",
                submission_state="not_submitted",
                last_error="exam_handled_by_upstream_daemon",
            )
            return

        try:
            from henu_plugin.yuketang_catalog import RainCatalog, resolve_classroom
            from henu_plugin.yuketang_quiz import RainQuiz

            domain = str(cookie_info.get("domain") or "www.yuketang.cn")
            cookie = str(cookie_info["cookie"])
            catalog = RainCatalog(domain, cookie)
            classroom = resolve_classroom(catalog.courses(), "", classroom_id=classroom_id)
            activities = catalog.exams(classroom, quizzes_only=True)
            matches = [a for a in activities if str(a.get("quiz_id") or "") == str(assessment_id)]
            if len(matches) != 1:
                self.state.update_task(
                    openid, task_id, lease_id, status="failed",
                    submission_state="not_submitted", last_error="quiz_target_not_found",
                )
                return
            client = RainQuiz(catalog.domain, cookie, classroom, matches[0])
            self.quiz_worker.run_once(
                openid=openid,
                classroom_id=classroom_id,
                quiz_id=assessment_id,
                quiz_client=client,
                answer_provider=lambda q: solve_question(llm_cfg, q),
                task_id=task_id,
                lease_id=lease_id,
            )
        except Exception as exc:
            self.state.update_task(
                openid, task_id, lease_id, status="failed",
                submission_state="unverified",
                last_error=type(exc).__name__,
            )
