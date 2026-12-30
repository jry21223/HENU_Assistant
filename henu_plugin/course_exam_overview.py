"""Bare course name -> multi-college final exam overview card via HENU-Kit Library MCP."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
import json
import os
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from henu_plugin.qq_cards import Card, cache, card_chain, escape, scope as card_scope

CHINA_TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_LIBRARY_MCP_URL = "https://henukit.cn/mcp/library"
EXAM_SCOPE_BASE_URL = "https://henukit.cn/exam-scope"
LIBRARY_BASE_URL = "https://henukit.cn/library"
PRACTICE_BASE_URL = "https://henukit.cn/practice"

DEFAULT_REQUEST_TIMEOUT = 4.0
DEFAULT_TOTAL_TIMEOUT = 6.0
DEFAULT_CACHE_TTL = 300.0
DEFAULT_CACHE_MAX_ENTRIES = 128

_DISQUALIFY_WORDS = (
    "课表",
    "上课",
    "下节",
    "几节",
    "成绩",
    "绩点",
    "gpa",
    "雨课堂",
    "作业",
    "签到",
    "补考",
    "重修",
    "挂科",
    "老师",
    "教室",
    "自习",
    "座位",
    "电费",
    "预约",
    "绑定",
    "账号",
    "登录",
    "请假",
    "河宝",
    "怎么",
    "如何",
    "为什么",
    "帮我",
    "请问",
    "能不能",
    "可以吗",
    "什么时候",
    "第几周",
    "在哪",
    "哪里",
    "安装",
    "报错",
    "配置",
    "代码",
    "题解",
    "帮做",
    "代做",
)

_EXAM_SUFFIX_RE = re.compile(
    r"[\s·\-]*(?:期末(?:复习|考试)?范围|期末复习|期末考试|期末总览|期末|考试范围|复习范围|考纲|范围|复习|资料|真题)$"
)

_VALID_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")

_MATERIAL_TYPE_LABELS = {
    "handout": "讲义",
    "exam": "真题",
    "note": "笔记",
    "exercise": "题库",
    "answer": "答案",
    "slides": "课件",
    "textbook": "教材",
}

_MATERIAL_TYPE_PRIORITY = {
    "handout": 0,
    "exam": 1,
    "note": 2,
    "exercise": 3,
    "answer": 4,
    "slides": 5,
    "textbook": 6,
}

_REDUNDANT_TYPE_TOKENS = (
    "往年真题",
    "期末真题",
    "真题",
    "考前复习知识点讲义",
    "复习讲义",
    "讲义",
    "期末复习笔记",
    "复习笔记",
    "笔记",
    "题库练习",
    "题库",
    "参考答案",
    "答案",
    "课件",
    "教材",
)


@dataclass(frozen=True)
class CourseSpec:
    canonical_key: str
    display_name: str
    aliases: tuple[str, ...]
    scope_keywords: tuple[str, ...]
    library_subject: str = ""
    library_query: str = ""
    material_match_terms: tuple[str, ...] = ()
    subvariant_aliases: tuple[tuple[str, str], ...] = ()


COURSE_SPECS: tuple[CourseSpec, ...] = (
    CourseSpec(
        canonical_key="probability",
        display_name="概率论与数理统计",
        aliases=("概率论", "概率论与数理统计", "概率论与数理统计a", "概率论与数理统计b", "概率统计", "概统", "概率"),
        scope_keywords=("概率论", "概率论与数理统计"),
        library_subject="概率论与数理统计",
        material_match_terms=("概率论", "数理统计"),
    ),
    CourseSpec(
        canonical_key="advanced-math",
        display_name="高等数学",
        aliases=(
            "高数",
            "高等数学",
            "高数上",
            "高数下",
            "高数一",
            "高数二",
            "高数a",
            "高数a一",
            "高数a二",
            "高数a1",
            "高数a2",
            "高数b",
            "高数b二",
            "高数b2",
            "高数c",
            "高等数学a",
            "高等数学a一",
            "高等数学a二",
            "高等数学a1",
            "高等数学a2",
            "高等数学b",
            "高等数学b二",
            "高等数学b2",
            "高等数学c",
        ),
        scope_keywords=("高等数学", "高数"),
        library_subject="高等数学",
        material_match_terms=("高等数学", "高数"),
        subvariant_aliases=(
            ("高数上", "advanced-math-a1"),
            ("高数一", "advanced-math-a1"),
            ("高数a一", "advanced-math-a1"),
            ("高数a1", "advanced-math-a1"),
            ("高等数学a一", "advanced-math-a1"),
            ("高等数学a1", "advanced-math-a1"),
            ("高数a二", "advanced-math-a2"),
            ("高数a2", "advanced-math-a2"),
            ("高等数学a二", "advanced-math-a2"),
            ("高等数学a2", "advanced-math-a2"),
            ("高数b", "advanced-math-b2"),
            ("高数b二", "advanced-math-b2"),
            ("高数b2", "advanced-math-b2"),
            ("高等数学b", "advanced-math-b2"),
            ("高等数学b二", "advanced-math-b2"),
            ("高等数学b2", "advanced-math-b2"),
            ("高数c", "advanced-math-c"),
            ("高等数学c", "advanced-math-c"),
        ),
    ),
    CourseSpec(
        canonical_key="data-structures",
        display_name="数据结构",
        aliases=("数据结构", "数构"),
        scope_keywords=("数据结构",),
        library_subject="数据结构",
        material_match_terms=("数据结构",),
    ),
    CourseSpec(
        canonical_key="computer-networks",
        display_name="计算机网络",
        aliases=("计网", "计算机网络"),
        scope_keywords=("计算机网络",),
        library_subject="计算机网络",
        material_match_terms=("计算机网络", "计网"),
    ),
    CourseSpec(
        canonical_key="mao-overview",
        display_name="毛概",
        aliases=("毛概", "毛泽东思想和中国特色社会主义理论体系概论"),
        scope_keywords=("毛概", "毛泽东思想"),
        library_query="毛泽东思想",
        material_match_terms=("毛概", "毛泽东思想"),
    ),
    CourseSpec(
        canonical_key="modern-history",
        display_name="中国近现代史纲要",
        aliases=("近代史", "近现代史", "史纲", "中国近现代史纲要"),
        scope_keywords=("近现代史", "近代史", "史纲"),
        library_query="近现代史",
        material_match_terms=("近现代史", "近代史", "史纲"),
    ),
    CourseSpec(
        canonical_key="marxism",
        display_name="马克思主义基本原理概论",
        aliases=("马原", "马克思主义基本原理", "马克思主义基本原理概论"),
        scope_keywords=("马克思主义基本原理", "马原"),
        library_query="马克思主义基本原理",
        material_match_terms=("马克思主义", "马原"),
    ),
    CourseSpec(
        canonical_key="xi-thought",
        display_name="习近平新时代中国特色社会主义思想概论",
        aliases=("习概", "习思想", "习近平新时代中国特色社会主义思想概论"),
        scope_keywords=("习近平新时代中国特色社会主义思想", "习概"),
        library_subject="习近平新时代中国特色社会主义思想概论",
        library_query="习近平新时代中国特色社会主义思想概论",
        material_match_terms=("习近平新时代", "新时代中国特色社会主义", "习概"),
    ),
    CourseSpec(
        canonical_key="linear-algebra",
        display_name="线性代数",
        aliases=("线代", "线性代数", "线代a", "线代b", "线性代数a", "线性代数b"),
        scope_keywords=("线性代数", "线代"),
        library_subject="线性代数",
        material_match_terms=("线性代数", "线代"),
    ),
    CourseSpec(
        canonical_key="discrete-math",
        display_name="离散数学",
        aliases=("离散", "离散数学"),
        scope_keywords=("离散数学",),
        library_subject="离散数学",
        material_match_terms=("离散数学",),
    ),
    CourseSpec(
        canonical_key="college-physics",
        display_name="大学物理",
        aliases=("大物", "大学物理", "大学物理电磁学"),
        scope_keywords=("大学物理",),
        library_subject="大学物理",
        material_match_terms=("大学物理", "大物"),
    ),
    CourseSpec(
        canonical_key="cpp",
        display_name="程序设计基础（C/C++）",
        aliases=("c++", "cpp", "c/c++", "程序设计基础", "c++程序设计"),
        scope_keywords=("程序设计基础", "c/c++", "c++"),
        library_subject="C++程序设计",
        material_match_terms=("c++", "c语言", "程序设计基础"),
    ),
    CourseSpec(
        canonical_key="web",
        display_name="Web 编程基础",
        aliases=("web", "web编程", "web编程基础", "web开发"),
        scope_keywords=("web 编程基础", "web编程基础"),
        library_subject="Web编程基础",
        material_match_terms=("web编程", "web 编程"),
    ),
    CourseSpec(
        canonical_key="java",
        display_name="面向对象程序设计（Java）",
        aliases=("java", "java程序设计", "面向对象程序设计", "面向对象程序设计java"),
        scope_keywords=("面向对象程序设计", "java"),
        library_subject="Java程序设计",
        material_match_terms=("java", "面向对象程序设计"),
    ),
    CourseSpec(
        canonical_key="digital-logic",
        display_name="数字逻辑",
        aliases=("数字逻辑", "数逻"),
        scope_keywords=("数字逻辑",),
        library_subject="数字逻辑",
        material_match_terms=("数字逻辑",),
    ),
    CourseSpec(
        canonical_key="python",
        display_name="Python 开发与应用",
        aliases=("python", "python开发", "python开发与应用", "python程序设计"),
        scope_keywords=("python",),
        library_subject="Python程序设计",
        material_match_terms=("python",),
    ),
)


@dataclass(frozen=True)
class CourseQueryMatch:
    raw_text: str
    normalized: str
    spec: CourseSpec
    preferred_slug: str = ""


def _normalize_token(text: str) -> str:
    value = str(text or "").strip()
    value = re.sub(r"[\u200b-\u200f\ufeff]", "", value)
    value = value.strip("《》「」【】\"'“”‘’")
    value = value.rstrip("?？!！。.,，；;")
    value = value.strip()
    # Fold fullwidth parens/spaces and lowercase ASCII for alias lookup.
    value = value.replace("（", "(").replace("）", ")").replace("　", " ")
    value = re.sub(r"\s+", "", value).lower()
    value = value.replace("(", "").replace(")", "")
    return value


def _build_alias_index() -> dict[str, tuple[CourseSpec, str]]:
    index: dict[str, tuple[CourseSpec, str]] = {}
    for spec in COURSE_SPECS:
        sub_map = {_normalize_token(k): v for k, v in spec.subvariant_aliases}
        for alias in spec.aliases:
            norm = _normalize_token(alias)
            index[norm] = (spec, sub_map.get(norm, ""))
    return index


_ALIAS_INDEX = _build_alias_index()


def match_course_query(text: str) -> CourseQueryMatch | None:
    """Match a bare course name (or light '<course> 期末/考试范围' variant)."""
    raw = str(text or "").strip()
    if not raw or "\n" in raw or "\r" in raw or len(raw) > 30:
        return None
    lowered = raw.lower()
    if any(word in lowered for word in _DISQUALIFY_WORDS):
        return None

    cleaned = raw.strip("《》「」【】\"'“”‘’").rstrip("?？!！。.,，；;").strip()
    direct_norm = _normalize_token(cleaned)
    hit = _ALIAS_INDEX.get(direct_norm)
    if hit is not None:
        return CourseQueryMatch(raw, direct_norm, hit[0], hit[1])

    stripped = _EXAM_SUFFIX_RE.sub("", cleaned).strip("《》「」【】\"'“”‘’ ")
    if stripped and stripped != cleaned:
        stripped_norm = _normalize_token(stripped)
        hit = _ALIAS_INDEX.get(stripped_norm)
        if hit is not None:
            return CourseQueryMatch(raw, stripped_norm, hit[0], hit[1])
    return None


class _TTLCache:
    def __init__(
        self,
        *,
        ttl: float = DEFAULT_CACHE_TTL,
        max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl = ttl
        self.max_entries = max_entries
        self.clock = clock
        self._store: OrderedDict[tuple[Any, ...], tuple[float, Any]] = OrderedDict()

    def get(self, key: tuple[Any, ...]) -> tuple[bool, Any]:
        entry = self._store.get(key)
        if entry is None:
            return False, None
        expires_at, value = entry
        if expires_at <= self.clock():
            self._store.pop(key, None)
            return False, None
        self._store.move_to_end(key)
        return True, value

    def put(self, key: tuple[Any, ...], value: Any) -> None:
        self._store[key] = (self.clock() + self.ttl, value)
        self._store.move_to_end(key)
        while len(self._store) > self.max_entries:
            self._store.popitem(last=False)


def _validated_mcp_url(url: str | None = None) -> str:
    candidate = (url or os.environ.get("HENU_LIBRARY_MCP_URL", "") or DEFAULT_LIBRARY_MCP_URL).strip()
    parsed = urlsplit(candidate)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return DEFAULT_LIBRARY_MCP_URL
    return candidate


def _parse_mcp_body(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("empty MCP response")
    if text.startswith("{"):
        return json.loads(text)
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                return json.loads(payload)
    raise ValueError("unparseable MCP SSE payload")


def _extract_tool_payload(rpc_data: dict[str, Any]) -> dict[str, Any]:
    if "error" in rpc_data:
        raise RuntimeError(f"MCP error: {rpc_data['error']}")
    result = rpc_data.get("result") or {}
    if result.get("isError"):
        raise RuntimeError("MCP tool returned isError=true")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            txt = str(item.get("text") or "").strip()
            if txt.startswith("{"):
                return json.loads(txt)
    return {}


class HenukitLibraryMCPClient:
    """Read-only Streamable HTTP client for https://henukit.cn/mcp/library with TTL cache."""

    def __init__(
        self,
        *,
        url: str | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        clock: Callable[[], float] = time.monotonic,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = _validated_mcp_url(url)
        self.request_timeout = request_timeout
        self.total_timeout = total_timeout
        self.cache = _TTLCache(ttl=cache_ttl, clock=clock)
        self.transport = transport

    def _http_client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(
            connect=min(2.0, self.request_timeout),
            read=self.request_timeout,
            write=min(2.0, self.request_timeout),
            pool=min(2.0, self.request_timeout),
        )
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "follow_redirects": False,
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(**kwargs)

    async def _rpc(
        self,
        client: httpx.AsyncClient,
        method: str,
        params: dict[str, Any],
        req_id: int,
        session_id: str | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        body = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        response = await client.post(self.url, json=body, headers=headers)
        response.raise_for_status()
        next_sid = response.headers.get("Mcp-Session-Id") or session_id
        return next_sid, _parse_mcp_body(response.text)

    async def _initialize(self, client: httpx.AsyncClient) -> str | None:
        sid, _ = await self._rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "henu-assistant-langbot", "version": "2.1.1"},
            },
            req_id=1,
        )
        return sid

    async def fetch_course_bundle(
        self, match: CourseQueryMatch
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, bool]:
        """Return (matched_scopes, materials, scope_ok, materials_ok)."""
        return await asyncio.wait_for(
            self._fetch_course_bundle_inner(match),
            timeout=self.total_timeout,
        )

    async def _fetch_course_bundle_inner(
        self, match: CourseQueryMatch
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, bool]:
        spec = match.spec
        scope_list_hit, cached_scopes = self.cache.get(("scope_list",))
        mat_key = ("materials", spec.library_subject, spec.library_query)
        mat_hit, cached_mats = self.cache.get(mat_key)

        matched_list_items: list[dict[str, Any]] = []
        detailed_scopes: list[dict[str, Any]] = []
        materials: list[dict[str, Any]] = list(cached_mats) if mat_hit else []
        scope_ok = bool(scope_list_hit)
        materials_ok = bool(mat_hit)

        need_network = not scope_list_hit or not mat_hit
        if scope_list_hit:
            matched_list_items = filter_matching_scopes(cached_scopes, match)
            for item in matched_list_items:
                slug = str(item.get("slug") or "")
                if slug and not self.cache.get(("scope_get", slug))[0]:
                    need_network = True
                    break

        if not need_network:
            for item in matched_list_items:
                slug = str(item.get("slug") or "")
                hit, detail = self.cache.get(("scope_get", slug)) if slug else (False, None)
                detailed_scopes.append(detail if hit and isinstance(detail, dict) else item)
            return detailed_scopes, materials, True, True

        async with self._http_client() as client:
            sid: str | None = None
            try:
                sid = await self._initialize(client)
            except Exception:
                # If MCP init fails, return whatever was cached.
                if scope_list_hit:
                    for item in matched_list_items:
                        slug = str(item.get("slug") or "")
                        hit, detail = self.cache.get(("scope_get", slug)) if slug else (False, None)
                        detailed_scopes.append(detail if hit and isinstance(detail, dict) else item)
                return detailed_scopes, materials, scope_ok, materials_ok

            if not scope_list_hit:
                try:
                    sid, rpc = await self._rpc(
                        client,
                        "tools/call",
                        {"name": "exam_scope_list", "arguments": {"limit": 50}},
                        req_id=2,
                        session_id=sid,
                    )
                    payload = _extract_tool_payload(rpc)
                    all_items = payload.get("items") or []
                    if isinstance(all_items, list):
                        self.cache.put(("scope_list",), all_items)
                        cached_scopes = all_items
                        scope_ok = True
                except Exception:
                    cached_scopes = []
                    scope_ok = False

            matched_list_items = filter_matching_scopes(cached_scopes or [], match)

            async def _fetch_detail(index: int, item: dict[str, Any]) -> dict[str, Any]:
                slug = str(item.get("slug") or "")
                if not slug:
                    return item
                hit, detail = self.cache.get(("scope_get", slug))
                if hit and isinstance(detail, dict):
                    return detail
                try:
                    _, rpc = await self._rpc(
                        client,
                        "tools/call",
                        {"name": "exam_scope_get", "arguments": {"slug": slug}},
                        req_id=10 + index,
                        session_id=sid,
                    )
                    detail_payload = _extract_tool_payload(rpc)
                    if detail_payload and detail_payload.get("course_name"):
                        self.cache.put(("scope_get", slug), detail_payload)
                        return detail_payload
                except Exception:
                    pass
                return item

            async def _fetch_materials() -> tuple[list[dict[str, Any]], bool]:
                if mat_hit:
                    return list(cached_mats), True
                args: dict[str, Any] = {"limit": 12}
                if spec.library_subject:
                    args["subject"] = spec.library_subject
                elif spec.library_query:
                    args["query"] = spec.library_query
                else:
                    args["query"] = spec.display_name
                try:
                    _, rpc = await self._rpc(
                        client,
                        "tools/call",
                        {"name": "search_library_materials", "arguments": args},
                        req_id=50,
                        session_id=sid,
                    )
                    payload = _extract_tool_payload(rpc)
                    items = payload.get("materials") or []
                    if isinstance(items, list):
                        self.cache.put(mat_key, items)
                        return items, True
                except Exception:
                    pass
                return [], False

            detail_tasks = [
                _fetch_detail(idx, item)
                for idx, item in enumerate(matched_list_items[:6])
            ]
            results = await asyncio.gather(
                asyncio.gather(*detail_tasks) if detail_tasks else _empty_list(),
                _fetch_materials(),
                return_exceptions=True,
            )
            if not isinstance(results[0], Exception):
                detailed_scopes = list(results[0])
            else:
                detailed_scopes = list(matched_list_items[:6])
            if not isinstance(results[1], Exception):
                materials, materials_ok = results[1]
            else:
                materials, materials_ok = [], False

        return detailed_scopes, materials, scope_ok, materials_ok


async def _empty_list() -> list[Any]:
    return []


def filter_matching_scopes(
    all_scopes: list[dict[str, Any]], match: CourseQueryMatch
) -> list[dict[str, Any]]:
    """Match scopes strictly by course_name/slug so Java never leaks Web Programming."""
    spec = match.spec
    matched: list[dict[str, Any]] = []
    for item in all_scopes:
        if not isinstance(item, dict):
            continue
        cname = str(item.get("course_name") or "").lower()
        slug = str(item.get("slug") or "").lower()
        if any(kw.lower() in cname for kw in spec.scope_keywords):
            matched.append(item)
        elif match.preferred_slug and slug == match.preferred_slug:
            matched.append(item)

    if match.preferred_slug:
        exact = [it for it in matched if str(it.get("slug") or "") == match.preferred_slug]
        if exact:
            return exact

    # Deterministic order: group distinct colleges/variants cleanly (course_name asc).
    def sort_key(item: dict[str, Any]) -> tuple[int, str, str]:
        status = str(item.get("status") or "")
        rank = 0 if status == "verified" else 1
        return (rank, str(item.get("course_name") or ""), str(item.get("college") or ""))

    matched.sort(key=sort_key)
    return matched


def is_inferred_scope(item: dict[str, Any]) -> bool:
    status = str(item.get("status") or "").strip().lower()
    source_type = str(item.get("source_type") or "").strip().lower()
    if status == "inferred":
        return True
    if source_type in {"past_exam_inferred", "mixed_inferred"}:
        return True
    if str(item.get("inference_disclaimer") or "").strip():
        return True
    for qt in item.get("question_types") or []:
        if isinstance(qt, dict) and qt.get("inferred"):
            return True
    return False


def scope_badge(item: dict[str, Any]) -> str:
    if is_inferred_scope(item):
        return "往年真题推断·仅供参考"
    status = str(item.get("status") or "").strip().lower()
    source_type = str(item.get("source_type") or "").strip().lower()
    if status == "verified" or source_type in {"official_notice", "community_verified"}:
        return "社区已核实"
    if status == "needs_review":
        return "待复核"
    if status == "updating" or source_type == "collecting":
        return "范围征集中"
    return "参考范围"


def format_exam_countdown(
    item: dict[str, Any], *, now: datetime | None = None
) -> str:
    """Format exam date & countdown when present in scope payload."""
    raw_date = (
        item.get("exam_date")
        or item.get("exam_time")
        or item.get("exam_datetime")
        or item.get("exam_at")
    )
    explicit_days = item.get("countdown_days")
    if not raw_date and explicit_days is None:
        return ""

    current = now.astimezone(CHINA_TZ) if now is not None else datetime.now(CHINA_TZ)
    parsed_date: date | None = None
    display_date = ""
    if raw_date:
        text = str(raw_date).strip()
        m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
        if m:
            try:
                parsed_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                display_date = parsed_date.isoformat()
                time_m = re.search(r"(\d{1,2}:\d{2})", text)
                if time_m:
                    display_date += f" {time_m.group(1)}"
            except ValueError:
                display_date = text[:32]
        else:
            display_date = text[:32]

    days: int | None = None
    if isinstance(explicit_days, int):
        days = explicit_days
    elif parsed_date is not None:
        days = (parsed_date - current.date()).days

    if days is not None:
        if days > 1:
            suffix = f"（距今 {days} 天）"
        elif days == 1:
            suffix = "（明天开考）"
        elif days == 0:
            suffix = "（今日开考）"
        else:
            suffix = ""
    else:
        suffix = ""

    if display_date:
        return f"考试时间：{display_date}{suffix}"
    if days is not None and days >= 0:
        return f"考试倒计时：距今 {days} 天"
    return ""


def _summarize_question_types(item: dict[str, Any]) -> str:
    qtypes = item.get("question_types") or []
    parts: list[str] = []
    for qt in qtypes:
        if not isinstance(qt, dict):
            continue
        qtype = str(qt.get("type") or "").strip()
        points = qt.get("points")
        if qtype and isinstance(points, (int, float)) and points > 0:
            short = qtype.replace("单项选择题", "单选").replace("选择题", "选择").replace("填空题", "填空").replace("判断题", "判断").replace("计算题", "计算").replace("证明题", "证明").replace("应用题", "应用").replace("简答题", "简答").replace("综合应用", "综合")
            parts.append(f"{short}{int(points)}")
        elif qtype:
            parts.append(qtype)
    return " + ".join(parts)


def _clean_material_title(title: str, subject: str, mat_type: str, course_display: str) -> str:
    text = str(title or "").strip()
    text = re.sub(r"\.(?:pdf|docx?|pptx?|zip|rar|md|txt)$", "", text, flags=re.I)
    parts = [p.strip() for p in text.split("_") if p.strip()]
    if parts:
        # Drop leading subject token when redundant with course/subject.
        first_norm = _normalize_token(parts[0])
        subj_norm = _normalize_token(subject)
        course_norm = _normalize_token(course_display)
        if len(parts) >= 2 and (
            first_norm == subj_norm
            or first_norm == course_norm
            or (course_norm and course_norm in first_norm)
            or (subj_norm and subj_norm in first_norm)
        ):
            # Keep variant qualifier like "高等数学A（二）" if rest does not mention it.
            rest_joined = " ".join(parts[1:])
            if any(marker in parts[0] for marker in ("A（", "B（", "C", "一）", "二）")) and parts[0] not in rest_joined and "高数" not in rest_joined:
                keep_prefix = parts[0]
            else:
                keep_prefix = ""
            parts = parts[1:]
            if parts and parts[0] in _REDUNDANT_TYPE_TOKENS and len(parts) >= 2:
                parts = parts[1:]
            if keep_prefix:
                parts = [keep_prefix] + parts
        elif len(parts) >= 2 and parts[0] in _REDUNDANT_TYPE_TOKENS:
            parts = parts[1:]
        # Strip trailing version noise like v1 / V3 when other text exists.
        if len(parts) >= 2 and re.fullmatch(r"v\d+", parts[-1], flags=re.I):
            parts = parts[:-1]
        cleaned = " · ".join(parts)
    else:
        cleaned = text

    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ·-_")
    cleaned = re.sub(r"(?:_?v\d+)$", "", cleaned, flags=re.I).strip(" ·-_")
    if not cleaned:
        cleaned = text or subject or "复习资料"
    label = _MATERIAL_TYPE_LABELS.get(mat_type, "资料")
    return f"【{label}】{cleaned}"


def _dedupe_key(title: str) -> str:
    norm = re.sub(r"^【[^】]+】\s*", "", title)
    norm = re.sub(r"(?:v\d+|第\d+版|\(\d+\)|（\d+）)", "", norm, flags=re.I)
    norm = re.sub(r"[\s·\-_，。、（）()]+", "", norm).lower()
    return norm


def _material_matches_course(item: dict[str, Any], spec: CourseSpec) -> bool:
    if not spec.material_match_terms:
        return True
    haystack = " ".join(
        [
            str(item.get("subject") or ""),
            str(item.get("title") or ""),
            " ".join(str(t) for t in (item.get("tags") or [])),
        ]
    ).lower()
    return any(term.lower() in haystack for term in spec.material_match_terms)


def select_top_materials(
    materials: list[dict[str, Any]],
    spec: CourseSpec,
    *,
    colleges: list[str] | None = None,
    limit: int = 3,
) -> list[str]:
    """Select top 2-3 deduped clean-titled materials prioritizing handouts/exams/notes."""
    filtered = [m for m in materials if isinstance(m, dict) and _material_matches_course(m, spec)]

    def rank_key(item: dict[str, Any]) -> tuple[int, int, int, str]:
        mtype = str(item.get("type") or "").lower()
        prio = _MATERIAL_TYPE_PRIORITY.get(mtype, 9)
        title = str(item.get("title") or "")
        # Prefer newest academic years (2025-2026 / 2026 > 2024-2025 / 2025 > 2024).
        recency = 0 if "2026" in title else (1 if "2025" in title else (2 if "2024" in title else 3))
        downloads = -int(item.get("downloads") or 0)
        return (prio, recency, downloads, title)

    ranked = sorted(filtered, key=rank_key)

    # If multiple colleges are present (e.g. 软件学院 + 公共基础课), ensure at least
    # one college-specific item (like 软件学院试卷) appears in the top results when available.
    chosen: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def try_add(item: dict[str, Any]) -> bool:
        clean = _clean_material_title(
            str(item.get("title") or ""),
            str(item.get("subject") or ""),
            str(item.get("type") or "").lower(),
            spec.display_name,
        )
        dk = _dedupe_key(clean)
        if not dk or dk in seen_keys:
            return False
        seen_keys.add(dk)
        chosen.append({**item, "_clean_title": clean})
        return True

    if ranked:
        try_add(ranked[0])

    distinct_colleges = [c for c in (colleges or []) if c and c != "公共基础课"]
    for college in distinct_colleges:
        if len(chosen) >= limit:
            break
        for item in ranked:
            if college in str(item.get("title") or ""):
                if try_add(item):
                    break

    for item in ranked:
        if len(chosen) >= limit:
            break
        try_add(item)

    return [item["_clean_title"] for item in chosen[:limit]]


def _clean_exam_scope_url(scopes: list[dict[str, Any]]) -> str:
    if len(scopes) == 1:
        slug = str(scopes[0].get("slug") or "").strip()
        if _VALID_SLUG_RE.fullmatch(slug):
            return f"{EXAM_SCOPE_BASE_URL}?course={slug}"
    return EXAM_SCOPE_BASE_URL


def render_course_exam_overview_card(
    match: CourseQueryMatch,
    scopes: list[dict[str, Any]],
    materials: list[dict[str, Any]],
    *,
    scope_ok: bool = True,
    materials_ok: bool = True,
    now: datetime | None = None,
) -> list[str]:
    """Render a compact, QQ-safe multi-college final exam overview Card."""
    spec = match.spec
    title = f"{spec.display_name}期末总览"
    lines: list[str] = []
    any_inferred = any(is_inferred_scope(it) for it in scopes)
    colleges = [str(it.get("college") or "") for it in scopes if it.get("college")]

    top_materials = select_top_materials(materials, spec, colleges=colleges, limit=3)

    if not scope_ok and not scopes:
        status = "范围服务暂慢 · 可直达官网查看"
        lines.append(escape("HENU-Kit 期末范围服务暂时响应较慢，以下为直达入口，稍后也可重试发送课名。"))
    elif not scopes:
        status = "范围墙暂未收录 · 已检索资料库" if top_materials else "范围墙暂未收录 · 可直达官网查看"
        lines.append(escape(f"「{spec.display_name}」暂未收录到期末范围墙，可前往范围墙投稿或先看资料库/题库。"))
    else:
        if len(scopes) > 1:
            unique_colleges = list(dict.fromkeys(c for c in colleges if c))
            if len(unique_colleges) > 1:
                status = f"匹配 {len(scopes)} 个分学院版本 · 请核对所属学院"
            else:
                status = f"匹配 {len(scopes)} 个课程版本 · 请核对课号"
        else:
            only = scopes[0]
            col = str(only.get("college") or "课程范围")
            status = f"{col} · {scope_badge(only)}"

        compact_mode = len(scopes) >= 3
        for item in scopes:
            cname = str(item.get("course_name") or spec.display_name)
            col = str(item.get("college") or "未分学院")
            badge = scope_badge(item)
            sem = str(item.get("recommended_semester") or item.get("grade_label") or "").strip()
            sem_suffix = f"（{sem}）" if sem and not compact_mode else ""
            lines.append(f"**【{escape(col, 40)}】{escape(cname, 80)}{escape(sem_suffix, 30)}**")
            lines.append(f"状态：{escape(badge, 40)}")

            countdown = format_exam_countdown(item, now=now)
            if countdown:
                lines.append(escape(countdown, 120))

            qsummary = _summarize_question_types(item)
            if qsummary:
                lines.append(f"题型：{escape(qsummary, 180)}")

            chapters = [str(c).strip() for c in (item.get("key_chapters") or []) if str(c).strip()]
            if chapters:
                max_ch = 3 if compact_mode else 5
                shown = "；".join(chapters[:max_ch])
                if len(chapters) > max_ch:
                    shown += f" 等{len(chapters)}章"
                lines.append(f"重点：{escape(shown, 200 if compact_mode else 320)}")

            excluded = [str(e).strip() for e in (item.get("excluded_topics") or []) if str(e).strip()]
            if excluded:
                lines.append(f"不考：{escape('；'.join(excluded[:3]), 220)}")

            if not compact_mode and not qsummary and not chapters:
                summary = str(item.get("summary") or "").strip()
                if summary:
                    lines.append(f"说明：{escape(summary, 200)}")

    if top_materials:
        lines.append("**推荐资料（资料库）**")
        for mat_title in top_materials:
            lines.append(f"- {escape(mat_title, 120)}")
    elif not materials_ok and scope_ok:
        lines.append(escape("资料检索暂不可用，可直接打开资料库按课名筛选。"))

    # Clean, percent-encoding-free links (never emit raw %E9%AB%98... URLs).
    scope_url = _clean_exam_scope_url(scopes)
    lines.append("**直达入口**")
    lines.append(f"- 期末范围墙：{scope_url}")
    lines.append(f"- 课程资料库：{LIBRARY_BASE_URL}")
    lines.append(f"- 在线刷题库：{PRACTICE_BASE_URL}")

    if any_inferred:
        next_step = "标注「往年真题推断·仅供参考」的内容据往年真题归纳，请以教务系统与任课教师最新通知为准。"
    else:
        next_step = "如想查个人课表、成绩或补考政策，可直接说明具体需求（如“今天课表”）。"

    return Card(title, status, tuple(lines), next_step=next_step).pages()


def _client_for(plugin: Any) -> HenukitLibraryMCPClient:
    client = getattr(plugin, "_course_exam_mcp_client", None)
    if client is None:
        client = HenukitLibraryMCPClient()
        if plugin is not None:
            try:
                setattr(plugin, "_course_exam_mcp_client", client)
            except Exception:
                pass
    return client


async def handle_course_exam_overview(
    plugin: Any,
    ctx: Any,
    text: str,
    *,
    client: HenukitLibraryMCPClient | None = None,
    now: datetime | None = None,
) -> bool:
    """Intercept bare course names before LLM fallback and reply with an exam overview card."""
    match = match_course_query(text)
    if match is None:
        return False
    if getattr(ctx, "is_prevent_postorder", False):
        return True
    ctx.prevent_default()
    ctx.prevent_postorder()

    mcp_client = client or _client_for(plugin)
    try:
        scopes, materials, scope_ok, materials_ok = await mcp_client.fetch_course_bundle(match)
    except Exception:
        scopes, materials, scope_ok, materials_ok = [], [], False, False

    pages = render_course_exam_overview_card(
        match,
        scopes,
        materials,
        scope_ok=scope_ok,
        materials_ok=materials_ok,
        now=now,
    )
    if plugin is not None and callable(getattr(ctx, "get_bot_uuid", None)):
        try:
            owner = card_scope(str(await ctx.get_bot_uuid() or ""), ctx.event)
            if owner:
                cache(plugin).put(owner, pages)
        except Exception:
            pass
    await ctx.reply(card_chain(pages[0]))
    return True
