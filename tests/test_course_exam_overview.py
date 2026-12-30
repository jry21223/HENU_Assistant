from __future__ import annotations

import asyncio
from datetime import datetime
import json
import re
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from langbot_plugin.api.entities import context, events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

from henu_plugin.course_exam_overview import (
    HenukitLibraryMCPClient,
    format_exam_countdown,
    handle_course_exam_overview,
    is_inferred_scope,
    match_course_query,
    render_course_exam_overview_card,
    select_top_materials,
)
from henu_plugin.qq_cards import PREFIX
from henu_plugin.qq_navigation import handle_navigation

CHINA_TZ = ZoneInfo("Asia/Shanghai")


def _sample_scopes() -> list[dict]:
    return [
        {
            "slug": "probability-statistics-a",
            "course_name": "概率论与数理统计 A",
            "college": "公共基础课",
            "recommended_semester": "大二上 / 大二下",
            "status": "needs_review",
            "source_type": "mixed_inferred",
            "inference_disclaimer": "题型分值结构根据往年真题分析推断 · 仅供参考",
            "question_types": [
                {"type": "单项选择题", "points": 30, "inferred": True},
                {"type": "填空题", "points": 15, "inferred": True},
                {"type": "计算题", "points": 44, "inferred": True},
                {"type": "证明题", "points": 11, "inferred": True},
            ],
            "key_chapters": ["第 1 章 随机事件与概率", "第 2–3 章 随机变量及其分布"],
            "excluded_topics": [],
            "library_url": "/library?q=%E6%A6%82%E7%8E%87%E8%AE%BA",
            "practice_url": "/practice?bank=probability_statistics_a",
        },
        {
            "slug": "probability-statistics-software",
            "course_name": "概率论与数理统计（软件学院）",
            "college": "软件学院",
            "recommended_semester": "大二上",
            "status": "inferred",
            "source_type": "past_exam_inferred",
            "inference_disclaimer": "根据往年真题分析推断 · 仅供参考",
            "question_types": [
                {"type": "选择题", "points": 10, "inferred": True},
                {"type": "填空题", "points": 10, "inferred": True},
                {"type": "计算题", "points": 40, "inferred": True},
                {"type": "应用题", "points": 40, "inferred": True},
            ],
            "key_chapters": ["第 1 章 随机事件与全概率/贝叶斯公式", "第 6–7 章 参数估计与置信区间"],
            "excluded_topics": [],
            "library_url": "/library?q=%E6%A6%82%E7%8E%87%E8%AE%BA",
            "practice_url": "/practice?bank=probability_statistics_a",
        },
        {
            "slug": "data-structures",
            "course_name": "数据结构",
            "college": "软件学院",
            "recommended_semester": "大二上",
            "status": "verified",
            "source_type": "community_verified",
            "exam_date": "2027-01-12 09:00",
            "question_types": [
                {"type": "单选", "points": 20},
                {"type": "填空", "points": 10},
                {"type": "判断", "points": 10},
                {"type": "算法题", "points": 10},
                {"type": "综合应用", "points": 50},
            ],
            "key_chapters": ["第六章 树与二叉树", "第七章 图", "第九章 查找", "第十章 排序"],
            "excluded_topics": [
                "Floyd 多源最短路径（已确认不纳入本次期末考查）",
                "B-树与 B+树（课堂有讲授，已确认不纳入本次期末考查）",
            ],
            "library_url": "/library?q=%E6%95%B0%E6%8D%AE%E7%BB%93%E6%9E%84",
            "practice_url": "/practice?bank=data_structures",
        },
        {
            "slug": "web-programming-basics",
            "course_name": "Web 编程基础",
            "college": "软件学院",
            "status": "inferred",
            "source_type": "past_exam_inferred",
            "summary": "覆盖 HTML/CSS/JavaScript",
            "question_types": [],
            "key_chapters": ["HTML", "CSS", "JavaScript"],
            "excluded_topics": [],
        },
        {
            "slug": "oop-java",
            "course_name": "面向对象程序设计（Java）",
            "college": "软件学院",
            "status": "inferred",
            "source_type": "past_exam_inferred",
            "question_types": [],
            "key_chapters": ["类与对象", "继承与多态", "集合框架"],
            "excluded_topics": [],
        },
    ]


def _sample_materials() -> dict[str, list[dict]]:
    return {
        "概率论与数理统计": [
            {
                "type": "exam",
                "subject": "概率论与数理统计",
                "title": "概率论与数理统计_真题_2025-2026学年第1学期B卷",
                "downloads": 12,
            },
            {
                "type": "exam",
                "subject": "概率论与数理统计",
                "title": "概率论与数理统计_真题_2025-2026学年第1学期B卷_v1",
                "downloads": 2,
            },
            {
                "type": "exam",
                "subject": "概率论与数理统计",
                "title": "概率论与数理统计_真题_软件学院期末试卷（一）",
                "downloads": 4,
            },
            {
                "type": "note",
                "subject": "概率论与数理统计",
                "title": "概率论与数理统计_笔记_复习笔记",
                "downloads": 36,
            },
        ],
        "数据结构": [
            {
                "type": "note",
                "subject": "数据结构",
                "title": "数据结构_笔记_期末复习总结_2026",
                "downloads": 164,
            },
            {
                "type": "exercise",
                "subject": "数据结构",
                "title": "数据结构_题库_过程性测试4",
                "downloads": 6,
            },
        ],
    }


def _mock_mcp_transport(
    scopes: list[dict],
    materials_by_subject: dict[str, list[dict]],
    *,
    counter: list[str] | None = None,
    fail_mode: str | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        if counter is not None:
            tool = (body.get("params") or {}).get("name")
            counter.append(f"{method}:{tool}" if tool else str(method))
        if fail_mode == "timeout":
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if fail_mode == "http500":
            return httpx.Response(500, text="internal error")
        if method == "initialize":
            payload = {"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "2024-11-05"}}
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "test-session", "Content-Type": "text/event-stream"},
                text=f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n",
            )
        if method == "tools/call":
            name = body["params"]["name"]
            args = body["params"].get("arguments") or {}
            if name == "exam_scope_list":
                structured = {"items": scopes, "total": len(scopes)}
            elif name == "exam_scope_get":
                slug = args.get("slug")
                found = next((s for s in scopes if s["slug"] == slug), {})
                structured = found
            elif name == "search_library_materials":
                if fail_mode == "materials_fail":
                    return httpx.Response(502, text="bad gateway")
                subj = args.get("subject") or args.get("query") or ""
                structured = {"materials": materials_by_subject.get(subj, [])}
            else:
                structured = {}
            payload = {"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": structured}}
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "test-session", "Content-Type": "text/event-stream"},
                text=f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n",
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("raw", "expected_key"),
    [
        ("概率论", "probability"),
        ("《概率论》？", "probability"),
        ("概率论期末", "probability"),
        ("高数", "advanced-math"),
        ("高数考试范围", "advanced-math"),
        ("高数A1", "advanced-math"),
        ("数据结构", "data-structures"),
        ("计网", "computer-networks"),
        ("毛概", "mao-overview"),
        ("近代史", "modern-history"),
        ("马原", "marxism"),
        ("习概", "xi-thought"),
        ("线代", "linear-algebra"),
        ("离散", "discrete-math"),
        ("大物", "college-physics"),
        ("C++", "cpp"),
        ("Web", "web"),
        ("Java", "java"),
    ],
)
def test_match_bare_course_names(raw: str, expected_key: str) -> None:
    matched = match_course_query(raw)
    assert matched is not None
    assert matched.spec.canonical_key == expected_key


@pytest.mark.parametrize(
    "text",
    [
        "今天课表",
        "图书馆座位",
        "我今天有概率论课吗",
        "概率论什么时候上课",
        "概率论挂科能补考吗",
        "概率论成绩",
        "雨课堂 概率论",
        "Java怎么安装",
        "Web服务器报错了",
        "确认",
        "绑定账号",
        "下一页",
        "概率论\n高数",
        "帮我讲一道概率论的全概率公式题目",
    ],
)
def test_non_course_sentences_do_not_match(text: str) -> None:
    assert match_course_query(text) is None


def test_multi_college_probability_card_and_ttl_cache() -> None:
    clock_now = [100.0]
    calls: list[str] = []
    client = HenukitLibraryMCPClient(
        transport=_mock_mcp_transport(_sample_scopes(), _sample_materials(), counter=calls),
        clock=lambda: clock_now[0],
        cache_ttl=300.0,
    )
    match = match_course_query("概率论")
    assert match is not None

    async def scenario():
        scopes1, mats1, s_ok1, m_ok1 = await client.fetch_course_bundle(match)
        calls_after_first = len(calls)
        scopes2, mats2, s_ok2, m_ok2 = await client.fetch_course_bundle(match)
        assert len(calls) == calls_after_first  # 100% cache hit
        clock_now[0] += 301.0
        await client.fetch_course_bundle(match)
        assert len(calls) > calls_after_first  # refreshed after TTL
        return scopes1, mats1, s_ok1, m_ok1

    scopes, mats, s_ok, m_ok = asyncio.run(scenario())
    assert s_ok and m_ok
    assert len(scopes) == 2
    assert all(is_inferred_scope(s) for s in scopes)

    pages = render_course_exam_overview_card(match, scopes, mats, scope_ok=s_ok, materials_ok=m_ok)
    assert len(pages) == 1
    card = pages[0]
    assert card.startswith(PREFIX)
    assert len(card.encode("utf-8")) <= 3600
    assert "【公共基础课】概率论与数理统计 A" in card
    assert "【软件学院】概率论与数理统计（软件学院）" in card
    assert "往年真题推断·仅供参考" in card
    assert "单选30 + 填空15 + 计算44 + 证明11" in card
    assert "选择10 + 填空10 + 计算40 + 应用40" in card
    # Deduped _v1 and preserved software college exam.
    assert card.count("2025-2026学年第1学期B卷") == 1
    assert "软件学院期末试卷（一）" in card
    assert "https://henukit.cn/exam-scope" in card
    assert "https://henukit.cn/library" in card
    assert "https://henukit.cn/practice" in card
    assert not re.search(r"%[0-9A-Fa-f]{2}", card)


def test_verified_data_structures_with_countdown_and_excluded_topics() -> None:
    match = match_course_query("数据结构")
    assert match is not None
    scopes = [s for s in _sample_scopes() if s["slug"] == "data-structures"]
    mats = _sample_materials()["数据结构"]
    now = datetime(2026, 12, 30, 15, 0, tzinfo=CHINA_TZ)

    countdown = format_exam_countdown(scopes[0], now=now)
    assert "2027-01-12 09:00" in countdown
    assert "距今 13 天" in countdown

    pages = render_course_exam_overview_card(match, scopes, mats, now=now)
    card = pages[0]
    assert "社区已核实" in card
    assert "往年真题推断·仅供参考" not in card
    assert "Floyd 多源最短路径" in card
    assert "B-树与 B+树" in card
    assert "2027-01-12 09:00（距今 13 天）" in card
    assert "https://henukit.cn/exam-scope?course=data-structures" in card
    assert not re.search(r"%[0-9A-Fa-f]{2}", card)


def test_java_does_not_leak_web_programming_and_mao_filters_unrelated_materials() -> None:
    client = HenukitLibraryMCPClient(
        transport=_mock_mcp_transport(_sample_scopes(), {}),
    )
    java_match = match_course_query("Java")
    assert java_match is not None
    scopes, _, _, _ = asyncio.run(client.fetch_course_bundle(java_match))
    assert [s["slug"] for s in scopes] == ["oop-java"]

    mao_match = match_course_query("毛概")
    assert mao_match is not None
    unrelated = [
        {
            "type": "handout",
            "subject": "习近平新时代中国特色社会主义思想概论",
            "title": "习近平新时代中国特色社会主义思想概论_复习讲义",
            "downloads": 20,
        }
    ]
    assert select_top_materials(unrelated, mao_match.spec) == []


def test_graceful_fallback_on_timeout_and_partial_material_error() -> None:
    match = match_course_query("高数")
    assert match is not None

    timeout_client = HenukitLibraryMCPClient(
        transport=_mock_mcp_transport([], {}, fail_mode="timeout"),
        request_timeout=0.5,
        total_timeout=1.0,
    )
    scopes, mats, s_ok, m_ok = asyncio.run(timeout_client.fetch_course_bundle(match))
    assert scopes == [] and mats == [] and not s_ok and not m_ok
    fallback = render_course_exam_overview_card(match, scopes, mats, scope_ok=s_ok, materials_ok=m_ok)[0]
    assert "范围服务暂慢" in fallback
    assert "https://henukit.cn/exam-scope" in fallback
    assert "https://henukit.cn/library" in fallback
    assert "https://henukit.cn/practice" in fallback

    partial_client = HenukitLibraryMCPClient(
        transport=_mock_mcp_transport(_sample_scopes(), {}, fail_mode="materials_fail"),
    )
    ds_match = match_course_query("数据结构")
    assert ds_match is not None
    scopes2, mats2, s_ok2, m_ok2 = asyncio.run(partial_client.fetch_course_bundle(ds_match))
    assert len(scopes2) == 1 and s_ok2 and not m_ok2
    partial_card = render_course_exam_overview_card(ds_match, scopes2, mats2, scope_ok=s_ok2, materials_ok=m_ok2)[0]
    assert "数据结构" in partial_card
    assert "资料检索暂不可用" in partial_card


def test_navigation_intercepts_group_at_bare_course_and_skips_attachments(monkeypatch) -> None:
    replies: list[str] = []

    async def fake_reply(self, chain, quote_origin=False):
        replies.append(str(chain))

    async def fake_bot_uuid(self):
        return "bot-test-uuid"

    monkeypatch.setattr(context.EventContext, "reply", fake_reply)
    monkeypatch.setattr(context.EventContext, "get_bot_uuid", fake_bot_uuid)

    plugin = SimpleNamespace(
        _course_exam_mcp_client=HenukitLibraryMCPClient(
            transport=_mock_mcp_transport(_sample_scopes(), _sample_materials())
        )
    )

    group_event = events.GroupMessageReceived.model_construct(
        launcher_type="group",
        launcher_id="group-1",
        sender_id="user-1",
        message_event=SimpleNamespace(),
        message_chain=platform_message.MessageChain(
            [
                platform_message.Source(id="src-1", time=0),
                platform_message.At(target="justbot", display=""),
                platform_message.Plain(text=" 概率论"),
            ]
        ),
    )
    ctx = context.EventContext(query_id=1, event_name="GroupMessageReceived", event=group_event)

    handled = asyncio.run(handle_navigation(plugin, ctx))
    assert handled is True
    assert ctx.is_prevent_default is True
    assert ctx.is_prevent_postorder is True
    assert len(replies) == 1
    assert "【公共基础课】概率论与数理统计 A" in replies[0]
    assert "【软件学院】概率论与数理统计（软件学院）" in replies[0]

    # Image attachment carrying bare course text must NOT be intercepted.
    image_event = events.PersonMessageReceived.model_construct(
        launcher_type="person",
        launcher_id="user-1",
        sender_id="user-1",
        message_event=SimpleNamespace(),
        message_chain=platform_message.MessageChain(
            [
                platform_message.Image(url="https://example.com/q.png"),
                platform_message.Plain(text="概率论"),
            ]
        ),
    )
    img_ctx = context.EventContext(query_id=2, event_name="PersonMessageReceived", event=image_event)
    assert asyncio.run(handle_navigation(plugin, img_ctx)) is False
