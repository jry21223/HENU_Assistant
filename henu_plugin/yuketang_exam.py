"""Official exam session, draft and submission transport.

The caller owns user confirmation, durable write fences and job scheduling.
Every external write is attempted at most once by this transport.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from http.cookies import SimpleCookie
import math
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests

from henu_plugin.yuketang_catalog import CatalogError
from henu_plugin.yuketang_config import VALID_DOMAINS
from henu_plugin.yuketang_quiz import QuizError, RainQuiz, digest


class ExamError(CatalogError):
    def __init__(self, code: str, message: str, *, attempted: bool = False, committed: bool = False):
        super().__init__(code, message)
        self.attempted = attempted
        self.committed = committed


@dataclass
class ExamSnapshot:
    exam: dict[str, Any]
    questions: list[dict[str, Any]]
    cache: dict[str, Any]
    user_id: int
    records: dict[str, dict[str, Any]]


def _verification_required(payload: dict[str, Any]) -> bool:
    values = (payload, payload.get("data"))
    required_flags = (
        "captcha_required", "need_captcha", "requires_captcha", "verification_required",
        "needs_verification", "online_proctor", "identity_auth", "web_random_take_face_photo",
        "page_switch_detection", "is_manual_review", "capture_screen", "app_capture_screen",
        "app_front_random_snap", "open_screen_cuts", "open_access_restriction",
        "open_access_restriction_for_graph",
    )
    for value in values:
        if not isinstance(value, dict):
            continue
        if any(str(value.get(key)) == "400403" for key in ("errcode", "error_code", "code")):
            return True
        if any(flag in value and value[flag] not in (0, False, None) for flag in required_flags):
            return True
        face = value.get("face_auth_status")
        if isinstance(face, dict) and any(
            flag in face and face[flag] not in (0, False, None)
            for flag in ("online_proctor", "screen_capture", "identity_auth", "is_manual_review")
        ):
            return True
    return False


class _Body(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.texts: list[str] = []
        self.images: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.texts.append(data.strip())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "img":
            url = dict(attrs).get("src")
            if url:
                self.images.append(url)


def _body(value: Any) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    images: list[str] = []

    def visit(item: Any) -> None:
        if isinstance(item, str):
            parser = _Body()
            parser.feed(item)
            texts.extend(parser.texts)
            images.extend(parser.images)
        elif isinstance(item, list):
            for part in item:
                visit(part)
        elif isinstance(item, dict):
            for key in ("text", "Text", "content", "Content", "value", "body", "Body"):
                if key in item:
                    visit(item[key])
            for key in ("url", "URL", "src"):
                if isinstance(item.get(key), str) and item[key]:
                    images.append(item[key])

    visit(value)
    for url in images:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username or parsed.password or len(url) > 2048
                or not host.endswith((".yuketang.cn", ".xuetangx.com"))):
            raise ExamError("exam_image_untrusted", "试题图片地址无法核验。")
    return texts, images


def _question(problem: dict[str, Any], number: int, *, prefix: tuple[list[str], list[str]]) -> dict[str, Any]:
    identifier = str(problem.get("ProblemID", ""))
    kind = problem.get("ProblemType")
    if not re.fullmatch(r"[1-9][0-9]*", identifier) or type(kind) is not int:
        raise ExamError("exam_paper_invalid", "试卷题目标识无效。")
    labels = {1: "MultipleChoice", 2: "MultipleChoiceMA", 4: "FillBlank", 6: "MultipleChoice"}
    texts, images = _body(problem.get("Body", ""))
    texts = [*prefix[0], *texts]
    images = [*prefix[1], *images]
    options = problem.get("Options", [])
    blanks = problem.get("Blanks", [])
    if (not isinstance(options, list) or any(not isinstance(item, dict) for item in options)
            or not isinstance(blanks, list)):
        raise ExamError("exam_paper_invalid", "试题选项或填空格式无效。")
    choices = []
    for option in options:
        label = option.get("key")
        if not isinstance(label, str) or not label or len(label) > 16:
            raise ExamError("exam_paper_invalid", "试题选项标识无效。")
        option_text, option_images = _body(option.get("value", ""))
        choices.append({"Label": label, "Text": " ".join(option_text), "ImageURLs": option_images})
    if len({item["Label"] for item in choices}) != len(choices):
        raise ExamError("exam_paper_invalid", "试题选项标识重复。")
    numbers = []
    for index, blank in enumerate(blanks, 1):
        if not isinstance(blank, dict):
            raise ExamError("exam_paper_invalid", "填空信息无效。")
        number_value = blank.get("Num", index)
        if type(number_value) is not int or number_value < 1:
            raise ExamError("exam_paper_invalid", "填空编号无效。")
        numbers.append(number_value)
    if len(set(numbers)) != len(numbers):
        raise ExamError("exam_paper_invalid", "填空编号重复。")
    mapped = labels.get(kind, "Unsupported")
    supported = mapped != "Unsupported" and (bool(numbers) if kind == 4 else bool(choices))
    return {"number": number, "problem_id": identifier, "type": mapped, "texts": texts,
            "image_urls": images, "choices": choices, "blank_numbers": numbers, "supported": supported}


class RainExam:
    def __init__(self, domain: str, cookie: str, classroom: dict[str, str], activity: dict[str, Any],
                 *, session: Any = None):
        if domain not in VALID_DOMAINS or not isinstance(cookie, str) or not cookie:
            raise ExamError("exam_login_required", "请先登录雨课堂。")
        classroom_id = str(classroom.get("classroom_id", ""))
        exam_id = str(activity.get("assessment_id", activity.get("exam_id", "")))
        if (not re.fullmatch(r"[1-9][0-9]{0,17}", classroom_id)
                or not re.fullmatch(r"[1-9][0-9]{0,17}", exam_id)
                or activity.get("assessment_type") != "exam"
                or ("exam_id" in activity and str(activity["exam_id"]) != exam_id)
                or ("classroom_id" in activity and str(activity["classroom_id"]) != classroom_id)
                or not isinstance(activity.get("title"), str) or not activity["title"]):
            raise ExamError("exam_target_invalid", "考试目标无效。")
        self.domain, self.cookie = domain, cookie
        self.classroom, self.activity = dict(classroom), dict(activity)
        self.classroom_id, self.exam_id = classroom_id, exam_id
        self.session = session or requests.Session()
        self.exam_session_ready = False
        self.user_id: int | None = None
        self.attempted = False
        self.committed = False
        self._csrf = SimpleCookie()
        self._csrf.load(cookie)

    def _request(self, method: str, url: str, *, payload: dict | None = None,
                 params: dict | None = None, write: bool = False, login: bool = False) -> Any:
        headers = {"User-Agent": "Mozilla/5.0"}
        if urlsplit(url).hostname == self.domain:
            headers["Cookie"] = self.cookie
            headers["Referer"] = f"https://{self.domain}/v2/web/exam/{self.classroom_id}/{self.exam_id}"
            if method == "POST":
                if "csrftoken" not in self._csrf:
                    raise ExamError("exam_login_required", "雨课堂登录校验信息缺失。")
                headers["X-CSRFToken"] = self._csrf["csrftoken"].value
        elif urlsplit(url).hostname == "examination.xuetangx.com":
            headers["Referer"] = f"https://examination.xuetangx.com/exam/{self.exam_id}?isFrom=2"
            headers["Origin"] = "https://examination.xuetangx.com"
        else:
            raise ExamError("exam_host_invalid", "考试服务地址无效。")
        if write:
            self.attempted = True
        try:
            response = self.session.request(method, url, headers=headers, json=payload, params=params,
                                            timeout=15, allow_redirects=False)
            if login:
                if response.status_code not in (200, 302, 303):
                    raise ExamError("exam_login_failed", "无法建立考试会话。")
                location = response.headers.get("Location")
                if location and urlsplit(urljoin(url, location)).hostname != "examination.xuetangx.com":
                    raise ExamError("exam_login_failed", "考试会话跳转地址无法核验。")
                return response
            data = response.json()
        except (requests.RequestException, ValueError):
            if write:
                raise ExamError("exam_write_unknown", "操作结果未确认，请先查询考试状态。", attempted=True) from None
            raise ExamError("exam_query_failed", "无法读取考试信息。") from None
        if isinstance(data, dict) and _verification_required(data):
            raise ExamError("exam_manual_verification", "雨课堂要求本人完成验证。", attempted=write)
        if response.status_code != 200 or not isinstance(data, dict):
            raise ExamError("exam_write_unknown" if write else "exam_query_failed", "考试服务响应无法核验。",
                            attempted=write)
        if write:
            if data.get("errcode") != 0:
                raise ExamError("exam_write_unknown", "考试操作没有明确成功回执，请先查询状态。", attempted=True)
            self.committed = True
        return data

    def _ykt(self, path: str, **kwargs: Any) -> Any:
        return self._request("GET", f"https://{self.domain}{path}", **kwargs)

    def _exam(self, path: str, **kwargs: Any) -> dict[str, Any]:
        if not self.exam_session_ready:
            raise ExamError("exam_session_required", "请先建立当前考试会话。")
        payload = self._request("GET", "https://examination.xuetangx.com/exam_room/" + path,
                                params={"exam_id": self.exam_id}, **kwargs)
        if payload.get("errcode") != 0 or not isinstance(payload.get("data"), dict):
            raise ExamError("exam_query_failed", "无法读取考试状态或答案。")
        return payload["data"]

    def inspect(self) -> dict[str, Any]:
        account = self._ykt("/v2/api/web/userinfo")
        users = account.get("data")
        user_id = users[0].get("user_id") if isinstance(users, list) and users and isinstance(users[0], dict) else None
        if account.get("errcode") != 0 or type(user_id) is not int or user_id <= 0:
            raise ExamError("exam_identity_invalid", "无法核验考试登录身份。")
        courses = self._ykt("/v2/api/web/courses/list?identity=2")
        data = courses.get("data")
        rows = data.get("list") if isinstance(data, dict) else None
        if courses.get("errcode") != 0 or not isinstance(rows, list):
            raise ExamError("exam_query_failed", "无法读取课程班级。")
        rows = list(rows)
        page = 0
        while data.get("next_page") is not None and data.get("next_page") is not False:
            next_page = data["next_page"]
            if type(next_page) is not int or not page < next_page <= 32:
                raise ExamError("exam_query_failed", "课程分页无法核验。")
            page = next_page
            courses = self._ykt(f"/v2/api/web/courses/list?identity=2&page={page}")
            data = courses.get("data")
            if courses.get("errcode") != 0 or not isinstance(data, dict) or not isinstance(data.get("list"), list):
                raise ExamError("exam_query_failed", "无法读取完整课程班级。")
            rows.extend(data["list"])
        matches = [row for row in rows if isinstance(row, dict) and str(row.get("classroom_id")) == self.classroom_id
                   and row.get("name") == self.classroom.get("classroom_label")]
        if len(matches) != 1:
            raise ExamError("exam_target_changed", "当前账号没有唯一匹配的考试班级。")
        activities = self._ykt(f"/v2/api/web/logs/learn/{self.classroom_id}?actype=5&page=0&offset=100&sort=-1")
        rows = activities.get("data", {}).get("activities") if isinstance(activities.get("data"), dict) else None
        if activities.get("errcode") != 0 or not isinstance(rows, list):
            raise ExamError("exam_query_failed", "无法读取考试列表。")
        matches = [row for row in rows if isinstance(row, dict) and row.get("type") == 5
                   and str(row.get("courseware_id")) == self.exam_id and row.get("title") == self.activity["title"]]
        if len(matches) != 1 or type(matches[0].get("status")) is not int:
            raise ExamError("exam_target_changed", "当前班级没有唯一匹配的考试。")
        state = matches[0]["status"]
        if state not in (0, 1, 2, 3):
            raise ExamError("exam_status_unknown", "无法核验考试状态。")
        cover = self._ykt(f"/v/exam/cover?exam_id={self.exam_id}&classroom_id={self.classroom_id}")
        data = cover.get("data")
        if (cover.get("status") != 200 or not isinstance(data, dict)
                or str(data.get("classroom_id")) != self.classroom_id
                or data.get("title") != self.activity["title"]
                or ("exam_id" in data and str(data["exam_id"]) != self.exam_id)):
            raise ExamError("exam_target_changed", "考试封面与选择的目标不一致。")
        exam_user = data.get("user")
        exam_user_id = exam_user.get("user_id") if isinstance(exam_user, dict) else None
        if type(exam_user_id) is not int or exam_user_id <= 0:
            raise ExamError("exam_identity_invalid", "无法核验考试封面账号。")
        selected_activity = matches[0]
        for name in ("deadline", "start_time", "limit", "problem_count"):
            activity_value = selected_activity.get(name)
            cover_value = data.get(name)
            if activity_value is not None and cover_value is not None:
                if name in ("deadline", "start_time") and type(activity_value) in (int, float) and type(cover_value) in (int, float):
                    activity_value = activity_value / 1000 if activity_value > 1e12 else activity_value
                    cover_value = cover_value / 1000 if cover_value > 1e12 else cover_value
                if activity_value != cover_value:
                    raise ExamError("exam_target_changed", "考试活动与封面信息不一致。")
        for activity_key, cover_key in (("question_count", "problem_count"), ("limit_seconds", "limit")):
            selected_value = self.activity.get(activity_key)
            if selected_value is not None and selected_value != data.get(cover_key):
                raise ExamError("exam_target_changed", "已选考试信息发生变化。")
        if (data.get("course_name") is not None and self.classroom.get("course_name")
                and data["course_name"] != self.classroom["course_name"]):
            raise ExamError("exam_target_changed", "考试课程信息不一致。")
        for name in ("deadline", "start_time"):
            selected_value = self.activity.get(name + "_china")
            if selected_value and data.get(name):
                try:
                    selected_seconds = datetime.fromisoformat(selected_value).timestamp()
                    cover_seconds = data[name] / 1000 if data[name] > 1e12 else data[name]
                except (ValueError, TypeError, OverflowError):
                    raise ExamError("exam_metadata_invalid", "考试时间无法核验。") from None
                if selected_seconds != cover_seconds:
                    raise ExamError("exam_target_changed", "已选考试时间发生变化。")
        if (self.activity.get("max_attempts") is not None
                and self.activity["max_attempts"] != data.get("max_retry")):
            raise ExamError("exam_target_changed", "已选考试作答次数发生变化。")
        for flag in ("online_proctor", "identity_auth", "web_random_take_face_photo",
                     "page_switch_detection", "is_manual_review", "en_crypt", "force_confirm", "is_offline"):
            if data.get(flag) not in (0, False):
                raise ExamError("exam_manual_verification", "此考试需要在雨课堂完成验证或其他步骤。")
        for flag in ("open_screen_cuts", "capture_screen", "app_capture_screen", "app_front_random_snap",
                     "open_access_restriction", "open_access_restriction_for_graph"):
            if flag in data and data[flag] not in (0, False, None):
                raise ExamError("exam_manual_verification", "此考试需要在雨课堂完成验证或其他步骤。")
        count, limit, deadline, start = (data.get("problem_count"), data.get("limit"),
                                         data.get("deadline"), data.get("start_time"))
        if (type(count) is not int or not 1 <= count <= 500 or type(limit) not in (int, float)
                or not math.isfinite(limit) or limit < 0
                or type(deadline) not in (int, float) or not math.isfinite(deadline)
                or type(start) not in (int, float) or not math.isfinite(start)):
            raise ExamError("exam_metadata_invalid", "考试时间、限时或题数无法核验。")
        seconds = deadline / 1000 if deadline > 1e12 else deadline
        start_seconds = start / 1000 if start > 1e12 else start
        binding = {"domain": self.domain, "classroom_id": self.classroom_id, "exam_id": self.exam_id,
                   "user_id": user_id, "exam_user_id": exam_user_id, "title": self.activity["title"],
                   "question_count": count,
                   "limit_seconds": limit, "deadline": deadline, "start_time": start,
                   "max_attempts": data.get("max_retry"),
                   "limit_early_submission": data.get("limit_early_submission"),
                   "limit_early_submission_time": data.get("limit_early_submission_time")}
        return {**binding, "classroom": self.classroom, "assessment_type": "exam", "status": state,
                "status_label": {0: "未开始", 1: "未完成", 2: "已截止", 3: "已完成"}[state],
                "deadline_china": datetime.fromtimestamp(seconds, ZoneInfo("Asia/Shanghai")).isoformat() if seconds else None,
                "expired": bool(seconds and seconds <= time.time()),
                "not_yet_open": bool(start_seconds and start_seconds > time.time()),
                "metadata_revision": digest(binding)}

    def open_session(self, revision: str) -> None:
        metadata = self.inspect()
        if metadata["metadata_revision"] != revision:
            raise ExamError("exam_revision_changed", "考试信息或登录身份已变化，请重新核对。")
        if metadata["expired"] or metadata["not_yet_open"] or metadata["status"] not in (0, 1):
            raise ExamError("exam_not_available", "当前考试不可开始或继续。")
        data = self._request("POST", f"https://{self.domain}/v/exam/gen_token",
                             payload={"exam_id": self.exam_id, "classroom_id": self.classroom_id})
        token_data = data.get("data")
        exam_user_id = metadata["exam_user_id"]
        if (data.get("errcode") not in (None, 0) or data.get("status") not in (None, 200)
                or not isinstance(token_data, dict) or not isinstance(token_data.get("token"), str)
                or not token_data["token"] or type(token_data.get("user_id")) is not int
                or token_data["user_id"] != exam_user_id):
            raise ExamError("exam_login_failed", "无法核验考试会话身份。")
        self._request("GET", "https://examination.xuetangx.com/login", login=True,
                      params={"exam_id": self.exam_id, "user_id": exam_user_id, "crypt": token_data["token"],
                              "next": f"https://examination.xuetangx.com/exam/{self.exam_id}?isFrom=2", "language": "zh"})
        if isinstance(self.session.cookies, requests.cookies.RequestsCookieJar):
            authenticated = any(
                item.name == "x_access_token" and item.value
                and item.domain.lstrip(".") in {"xuetangx.com", "examination.xuetangx.com"}
                for item in self.session.cookies
            )
        else:
            authenticated = bool(self.session.cookies.get("x_access_token"))
        if not authenticated:
            raise ExamError("exam_login_failed", "考试会话未返回有效登录信息。")
        self.user_id = metadata["user_id"]
        self.exam_session_ready = True
        try:
            self._verify_session(metadata)
        except Exception:
            self.exam_session_ready = False
            raise

    def _verify_session(self, metadata: dict[str, Any]) -> None:
        cover = self._exam("cover")
        user = cover.get("user")
        if (str(cover.get("classroom_id")) != self.classroom_id
                or ("title" in cover and cover["title"] != metadata["title"])
                or cover.get("problem_count") != metadata["question_count"]
                or not isinstance(user, dict) or str(user.get("user_id")) != str(metadata["exam_user_id"])
                or ("exam_id" in cover and str(cover["exam_id"]) != self.exam_id)):
            raise ExamError("exam_target_changed", "考试会话与当前班级、试卷或账号不一致。")
        for name in ("deadline", "start_time", "limit"):
            expected_name = "limit_seconds" if name == "limit" else name
            if name in cover and cover[name] != metadata[expected_name]:
                raise ExamError("exam_target_changed", "考试会话的时间或限时不一致。")
        for name, metadata_name in (("max_retry", "max_attempts"),
                                    ("limit_early_submission", "limit_early_submission"),
                                    ("limit_early_submission_time", "limit_early_submission_time")):
            if name in cover and metadata.get(metadata_name) is not None and cover[name] != metadata[metadata_name]:
                raise ExamError("exam_target_changed", "考试会话的次数或交卷限制不一致。")

    def _write(self, endpoint: str, payload: dict[str, Any]) -> None:
        if not self.exam_session_ready:
            raise ExamError("exam_session_required", "请先建立当前考试会话。")
        self._request("POST", f"https://examination.xuetangx.com/exam_room/{endpoint}",
                      payload=payload, write=True)

    def start(self, revision: str) -> dict[str, Any]:
        before = self.inspect()
        if before["metadata_revision"] != revision or self.user_id != before["user_id"]:
            raise ExamError("exam_revision_changed", "考试信息或登录身份已变化。")
        if before["status"] != 0 or before["expired"] or before["not_yet_open"]:
            raise ExamError("exam_not_startable", "考试状态已变化，请重新查看。")
        self._verify_session(before)
        entry = self._exam("entry_info")
        if entry.get("limit") != before["limit_seconds"] or entry.get("online_proctor", 0) != 0:
            raise ExamError("exam_manual_verification", "考试条件已变化，请在雨课堂核对。")
        self._write("start_paper", {"exam_id": self.exam_id})
        after = self.inspect()
        if after["status"] != 1 or after["metadata_revision"] != revision:
            raise ExamError("exam_start_unverified", "开考请求已受理，但考试状态尚未核验。",
                            attempted=True, committed=True)
        return after

    def snapshot(self) -> ExamSnapshot:
        before = self.inspect()
        if before["status"] != 1 or before["expired"] or self.user_id != before["user_id"]:
            raise ExamError("exam_not_active", "考试当前无法读取作答草稿。")
        self._verify_session(before)
        paper = self._exam("show_paper")
        if paper.get("title") != before["title"] or not isinstance(paper.get("problems"), list):
            raise ExamError("exam_paper_invalid", "试卷内容与目标不一致。")
        if type(paper.get("has_problem_dict")) not in (bool, int) or paper["has_problem_dict"] not in (0, 1):
            raise ExamError("exam_paper_invalid", "试卷题目结构无法核验。")
        questions = []
        for entry in paper["problems"]:
            if not isinstance(entry, dict):
                raise ExamError("exam_paper_invalid", "试卷题目格式无效。")
            if paper["has_problem_dict"]:
                if not isinstance(entry.get("problems"), list):
                    raise ExamError("exam_paper_invalid", "试卷题组格式无效。")
                prefix = _body(entry.get("Body", ""))
                for problem in entry["problems"]:
                    questions.append(_question(problem, len(questions) + 1, prefix=prefix))
            else:
                questions.append(_question(entry, len(questions) + 1, prefix=([], [])))
        identifiers = {question["problem_id"] for question in questions}
        if len(questions) != before["question_count"] or len(identifiers) != len(questions):
            raise ExamError("exam_paper_invalid", "试卷题数或题目标识不一致。")
        rows = self._exam("cache_results").get("results")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ExamError("exam_cache_invalid", "考试草稿格式无法核验。")
        cache = {}
        records = {}
        by_id = {question["problem_id"]: question for question in questions}
        for row in rows:
            identifier = str(row.get("problem_id", ""))
            if identifier not in identifiers or identifier in cache:
                raise ExamError("exam_cache_invalid", "考试草稿中的题目标识无效。")
            value = row.get("result")
            if value:
                if by_id[identifier]["type"] == "FillBlank" and isinstance(value, list):
                    if len(value) != len(by_id[identifier]["blank_numbers"]):
                        raise ExamError("exam_cache_invalid", "考试填空草稿与题目空位不匹配。")
                    value = dict(zip(map(str, by_id[identifier]["blank_numbers"]), value, strict=True))
                try:
                    value = RainQuiz._answer(by_id[identifier], value, cached=True)
                except QuizError:
                    raise ExamError("exam_cache_invalid", "考试草稿中的答案格式无法核验。") from None
            cache[identifier] = value
            wire_value = ([value[str(index)] for index in by_id[identifier]["blank_numbers"]]
                          if value and by_id[identifier]["type"] == "FillBlank" else value)
            records[identifier] = {"problem_id": int(identifier), "result": wire_value}
            if "time" in row:
                if type(row["time"]) not in (int, float) or not math.isfinite(row["time"]):
                    raise ExamError("exam_cache_invalid", "考试草稿时间格式无效。")
                records[identifier]["time"] = row["time"]
        after = self.inspect()
        if after["status"] != 1 or after["metadata_revision"] != before["metadata_revision"]:
            raise ExamError("exam_revision_changed", "读取期间考试或身份已变化。")
        paper_revision = digest({"metadata": before["metadata_revision"], "questions": questions})
        cache_revision = digest(cache)
        exam = {**before, "paper_revision": paper_revision, "cache_revision": cache_revision,
                "submission_revision": digest({"paper": paper_revision, "answers": cache}),
                "saved_count": sum(bool(value) for value in cache.values())}
        return ExamSnapshot(exam, questions, cache, before["user_id"], records)

    def save(self, revision: str, answers: dict[str, Any]) -> ExamSnapshot:
        before = self.snapshot()
        if not revision or revision != before.exam["paper_revision"]:
            raise ExamError("exam_revision_changed", "试题或登录身份已变化。")
        by_id = {question["problem_id"]: question for question in before.questions}
        if not isinstance(answers, dict) or not answers or set(answers) - set(by_id):
            raise ExamError("exam_answer_invalid", "答案中的题目与当前考试不匹配。")
        expected = dict(before.cache)
        records = []
        for identifier, answer in answers.items():
            try:
                normalized = RainQuiz._answer(by_id[identifier], answer)
            except QuizError:
                raise ExamError("exam_answer_invalid", "考试答案格式无效。") from None
            existing = expected.get(identifier)
            if existing and existing != normalized:
                raise ExamError("exam_answer_conflict", "考试已有不同答案，请先核对。")
            if not existing:
                expected[identifier] = normalized
                wire_value = ([normalized[str(index)] for index in by_id[identifier]["blank_numbers"]]
                              if by_id[identifier]["type"] == "FillBlank" else normalized)
                records.append({"problem_id": int(identifier), "result": wire_value, "time": int(time.time() * 1000)})
        if records:
            self._write("answer_problem", {"exam_id": self.exam_id, "record": [], "results": records})
        after = self.snapshot()
        if after.exam["paper_revision"] != revision or after.cache != expected:
            raise ExamError("exam_save_unverified", "答案已发送，但完整回读未核验。",
                            attempted=bool(records), committed=bool(records))
        return after

    def submit(self, revision: str) -> dict[str, Any]:
        state = self.snapshot()
        if not revision or state.exam["submission_revision"] != revision:
            raise ExamError("exam_revision_changed", "考试或草稿已变化，请重新核对。")
        if state.exam["saved_count"] != state.exam["question_count"]:
            raise ExamError("exam_answers_incomplete", "尚有未保存的题目。")
        results = [state.records[question["problem_id"]] for question in state.questions]
        self._write("submit_paper", {"exam_id": self.exam_id, "results": results})
        after = self.inspect()
        if (after["status"] != 3 or after["metadata_revision"] != state.exam["metadata_revision"]
                or after["user_id"] != state.user_id):
            raise ExamError("exam_submit_unverified", "交卷请求已受理，但最终状态尚未核验。",
                            attempted=True, committed=True)
        return after
