"""Campus results to bounded Markdown/text; no business operations in this module."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

READ_TOOLS = {"empty_classroom_query", "library_query", "seminar_query"}
OPERATION_TOOLS = {
    "library_reserve",
    "library_auto_signin",
    "library_cancel",
    "seminar_reserve",
    "seminar_signin",
    "seminar_cancel",
}


def text(value: Any, limit: int = 100) -> str:
    if value is None or isinstance(value, (dict, list)):
        return ""
    value = re.sub(r"[\x00-\x1f\x7f]", " ", str(value)).strip()
    return value[:limit] + ("…" if len(value) > limit else "")


def escape(value: Any, limit: int = 100) -> str:
    value = text(value, limit)
    # Prevent upstream fields becoming links, mentions, HTML or Markdown syntax.
    value = (
        value.replace("&", "＆")
        .replace("<", "＜")
        .replace(">", "＞")
        .replace("@", "＠")
    )
    value = value.replace("://", "：／／")
    return re.sub(r"([\\`*_{}\[\]()#+.!|~-])", r"\\\1", value)


def first(item: dict, *keys: str) -> str:
    return next(
        (
            text(item[key])
            for key in keys
            if item.get(key) is not None and text(item[key])
        ),
        "",
    )


@dataclass(frozen=True)
class RenderedCard:
    markdown: str
    plain: str
    actions: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CampusCard:
    title: str
    conditions: tuple[str, ...]
    summary: str
    rows: tuple[str, ...]
    freshness: tuple[str, ...]
    notices: tuple[str, ...]
    actions: tuple[tuple[str, str], ...]

    def pages(self) -> tuple[tuple[str, ...], ...]:
        pages: list[tuple[str, ...]] = []
        current: list[str] = []
        size = 0
        for row in self.rows:
            row_size = len(row.encode("utf-8")) + 3
            if current and (len(current) >= 6 or size + row_size > 1000):
                pages.append(tuple(current))
                current, size = [], 0
            current.append(row)
            size += row_size
        pages.append(tuple(current))
        return tuple(pages)

    def render(self, page: int, token: str = "") -> RenderedCard:
        pages = self.pages()
        if not 1 <= page <= len(pages):
            raise ValueError("页码超出范围")
        actions = list(self.actions)
        if token:
            if page > 1:
                actions.insert(0, ("上一页", f"card page {token} {page - 1}"))
            if page < len(pages):
                actions.insert(0, ("下一页", f"card page {token} {page + 1}"))
        parts = [f"## {self.title}"]
        if self.conditions:
            parts.append("**查询条件**\n" + " · ".join(self.conditions))
        parts.append("**结果**\n" + self.summary)
        if pages[page - 1]:
            parts.append("\n".join("- " + row for row in pages[page - 1]))
        if len(pages) > 1:
            parts.append(f"第 {page}/{len(pages)} 页 · 当前快照")
        parts.append("**数据时间**\n" + "\n".join(self.freshness))
        if self.notices:
            parts.append("\n".join("> " + notice for notice in self.notices))
        if actions:
            parts.append(
                "**下一步**\n"
                + "\n".join(
                    f"{label}：{escape(command, 200)}" for label, command in actions[:3]
                )
            )
        parts.append("返回主入口：help")
        markdown = "\n\n".join(parts)
        plain = re.sub(r"\\([\\`*_{}\[\]()#+.!|~-])", r"\1", markdown)
        plain = plain.replace("## ", "").replace("**", "").replace("> ", "")
        return RenderedCard(markdown=markdown, plain=plain, actions=tuple(actions[:3]))


def _read_actions(tool: str, result: dict) -> tuple[tuple[str, str], ...]:
    from henu_plugin.cli import inspect_cli_command

    cli = result.get("cli") or {}
    candidates = [cli.get("command", "")] + list(result.get("next_commands") or [])
    actions = []
    for command in candidates:
        if not isinstance(command, str) or len(command) > 180:
            continue
        if "<" in command or ">" in command:
            continue  # Template placeholders are guidance, never executable actions.
        command = text(command, 180)
        spec = inspect_cli_command(command)
        if (
            command
            and not spec.error
            and (spec.resolved_tool in READ_TOOLS or spec.is_help)
        ):
            if command not in [action[1] for action in actions]:
                actions.append(("重新查询" if not actions else "继续查询", command))
    if not actions:
        topic = (
            "empty classroom"
            if tool == "empty_classroom_query"
            else "library"
            if tool == "library_query"
            else "seminar"
        )
        actions.append(("查看用法", "help " + topic))
    return tuple(actions[:2])


def _conditions(tool: str, result: dict, params: dict) -> tuple[str, ...]:
    query = (
        result.get("query")
        or result.get("resolved_query")
        or (result.get("data") if isinstance(result.get("data"), dict) else {})
        or {}
    )
    pairs = (
        ("学期", first(query, "termCode") or text(params.get("term_code"))),
        ("教学周", first(query, "week") or text(params.get("week"))),
        (
            "星期",
            first(query, "dayName", "dayOfWeek") or text(params.get("day_of_week")),
        ),
        ("节次", first(query, "periodName", "period") or text(params.get("period"))),
        (
            "校区",
            first(query, "campusName", "campusCode")
            or first(params, "campus_text", "campus_code"),
        ),
        (
            "楼房",
            first(query, "buildingName", "buildingCode")
            or first(params, "building_text", "building_code"),
        ),
        (
            "日期",
            first(query, "target_date", "date")
            or first(result, "target_date", "date")
            or text(params.get("target_date")),
        ),
        (
            "区域",
            first(result.get("area") or {}, "name", "id")
            or first(params, "location", "area_id", "room"),
        ),
        (
            "时段",
            first(result, "time_window")
            or "—".join(
                v
                for v in (
                    first(query, "start_time", "preferred_time")
                    or first(params, "start_time", "preferred_time"),
                    first(query, "end_time", "preferred_end_time")
                    or first(params, "end_time", "preferred_end_time"),
                )
                if v
            ),
        ),
        ("人数", text(query.get("members")) or text(params.get("members"))),
        ("教室", text(params.get("classroom_text"))),
    )
    if tool == "empty_classroom_query":
        order = {
            name: index
            for index, name in enumerate(
                ("日期", "教学周", "星期", "节次", "校区", "楼房", "学期", "教室")
            )
        }
        pairs = sorted(pairs, key=lambda pair: order.get(pair[0], 99))
    return tuple(
        escape(value, 30)
        if name == "星期" and value.startswith("星期")
        else f"{name} {escape(value, 30)}"
        for name, value in pairs
        if value and value != "0"
    )[:6]


def _freshness(result: dict) -> tuple[tuple[str, ...], bool, bool]:
    data = result.get("data")
    info = (
        result.get("freshness")
        or (data.get("freshness") if isinstance(data, dict) else {})
        or {}
    )
    stamp = first(info, "fetchedAt", "fetched_at", "updated_at") or first(
        result, "data_updated_at", "updated_at"
    )
    stale = bool(info.get("stale") or info.get("needs_refresh") or result.get("stale"))
    age = info.get("ageSeconds", info.get("age_seconds"))
    ttl = info.get("ttlSeconds", info.get("ttl_seconds"))
    if isinstance(age, (int, float)) and isinstance(ttl, (int, float)):
        stale = stale or age > ttl
    partial = bool(
        result.get("partial")
        or result.get("errors")
        or info.get("partial")
        or info.get("refreshErrors")
    )
    source = first(info, "source") or first(result, "source")
    time_lines = [
        "更新时间："
        + (escape(stamp, 60) if stamp else "上游未提供（可能包含短时缓存）")
    ]
    calendar = result.get("teaching_week") or {}
    query = result.get("query") or (data if isinstance(data, dict) else {})
    query_week = query.get("week")
    if calendar.get("available") and (
        not query_week or str(query_week) == str(calendar.get("week"))
    ):
        time_lines.append(
            f"系统计算：第 {int(calendar['week'])} 教学周（{escape(calendar.get('date'), 12)}） · 校历起点 {escape(calendar.get('semester_start'), 12)} · 上海时区"
        )
    if source:
        time_lines.append("来源：" + escape(source, 40))
    if stale:
        time_lines.append("查询已过时，请重新查询后使用。")
    return tuple(time_lines), stale, partial


def _row(item: dict, kind: str) -> str:
    if kind == "seats":
        return (
            "座位 "
            + escape(first(item, "no", "seat_no", "seatNo", "name", "id"))
            + " · 状态 "
            + escape(first(item, "status_name", "status_text", "status") or "未提供")
        )
    if kind == "locations":
        return (
            escape(first(item, "location", "name", "areaName"))
            + " · 区域 ID "
            + escape(first(item, "area_id", "areaId", "id"))
        )
    if kind in {"records", "appointments"}:
        return " · ".join(
            escape(v, 60)
            for v in (
                first(
                    item, "room_name", "nameMerge", "seat_no", "no", "name", "roomName"
                ),
                first(item, "status_name", "statusName", "status_text", "status"),
                first(item, "show_time", "showTime", "begin_time", "beginTime"),
                "记录 ID " + first(item, "id", "record_id"),
            )
            if v
        )
    label = (
        first(
            item,
            "roomName",
            "nameMerge",
            "room_name",
            "campusName",
            "buildingName",
            "typeName",
            "termName",
            "name",
            "roomId",
            "id",
        )
        or "未命名项目"
    )
    capacity = first(item, "capacity", "seatCount", "num")
    status = first(item, "status_name", "statusName", "status_text", "status")
    row = " · ".join(
        v
        for v in (
            escape(label, 80),
            "容量 " + escape(capacity) if capacity else "",
            "状态 " + escape(status) if status else "",
        )
        if v
    )
    if kind == "rooms" and ("available_slots" in item or "occupied_slots" in item):
        room_id = first(item, "id", "area_id")
        if room_id:
            row += " · 房间 ID " + escape(room_id, 40)
        for field, label in (
            ("available_slots", "可用时段"),
            ("occupied_slots", "已占用"),
        ):
            slots = item.get(field)
            if not isinstance(slots, list):
                continue
            labels = []
            for slot in slots[:3]:
                if not isinstance(slot, dict):
                    continue
                stamp = first(slot, "date")
                interval = first(slot, "label") or "—".join(
                    v for v in (first(slot, "start_time"), first(slot, "end_time")) if v
                )
                if interval:
                    labels.append(" ".join(v for v in (stamp, interval) if v))
            row += (
                " · "
                + label
                + " "
                + (escape("、".join(labels), 100) if labels else "未返回")
            )
            if len(slots) > 3:
                row += "（仅前 3 段，请查详情）"
    return row


def build_card(
    tool: str, result: dict[str, Any], params: dict[str, Any]
) -> CampusCard | None:
    if result.get("confirmation_required") and tool == "campus_operation_confirmation":
        raw = str(result.get("reply_text") or "")
        if len(raw) > 12000:
            return None  # Preserve original confirmation when a bounded card cannot show it all.
        return CampusCard(
            "待用户确认",
            (),
            "本次尚未提交。请核对操作后，在下一条消息回复“确认”。",
            tuple(
                escape(raw[offset : offset + 160], 160)
                for offset in range(0, len(raw), 160)
            ),
            ("确认有效期：5 分钟，以原有确认记录为准。",),
            ("重复确认、过期确认按现有服务校验；本卡片不执行预约。",),
            (),
        )
    if tool in OPERATION_TOOLS:
        # The confirmed-operation flow formats its receipt after the campus call.
        # Preserve that authoritative text, including verified seats, actual
        # intervals and sign-in deadlines. A query snapshot cannot replace it.
        return None
    if tool not in READ_TOOLS:
        return None
    view = text(params.get("view"))
    supported_views = {
        "empty_classroom_query": {
            "",
            "free",
            "day_matrix",
            "occupancy",
            "classrooms",
            "campuses",
            "buildings",
            "types",
            "terms",
        },
        "library_query": {"", "locations", "seats", "records", "current"},
        "seminar_query": {"", "rooms", "records", "signin_tasks"},
    }
    if view not in supported_views[tool]:
        return None
    title = (
        "空教室查询"
        if tool == "empty_classroom_query"
        else "图书馆查询"
        if tool == "library_query"
        else "研讨室查询"
    )
    conditions = _conditions(tool, result, params)
    freshness, stale, partial = _freshness(result)
    notices: list[str] = []
    failed = result.get("success") is not True or result.get("source") == "live_empty"
    auth = result.get("auth") or {}
    error = (first(result, "error_code") + " " + first(auth, "error_code")).lower()
    message = first(result, "msg")
    login_expired = any(
        s in error for s in ("login", "auth", "session_expired")
    ) or any(s in message for s in ("登录失效", "登录过期", "未登录", "登录失败"))
    if failed:
        if result.get("error_code") == "calendar_unavailable":
            summary = "该日期的教学日历尚未核实或已在假期范围；请管理员维护校历，用户无需提供当前周次。"
        elif result.get("error_code") == "calendar_term_unavailable":
            summary = "已核实校历无法与学校返回的学期唯一匹配；请管理员检查学期数据，用户无需提供当前周次。"
        elif login_expired:
            summary = "登录状态不可用，请在私聊恢复登录后重新查询。"
        elif result.get("source") == "live_empty":
            summary = "实时区域接口返回空列表，无法确认区域或开放状态。"
        else:
            summary = "查询失败；当前结果不能用于选择或预约。"
        return CampusCard(
            title,
            conditions,
            summary,
            (),
            freshness,
            (),
            _read_actions(tool, result),
        )
    if stale:
        notices.append("以下仅为旧快照，不能据此确认当前空闲或可预约。")
    if partial:
        notices.append("部分查询失败，仅展示已取得的结果，不能据此判断全部资源。")
    if result.get("source") == "static_fallback":
        notices.append("内置区域列表仅用于名称参考，不代表实时开放或可预约。")
    rows: list[str] = []
    data = result.get("data")
    matrix = data.get("periods") if isinstance(data, dict) else None
    if isinstance(matrix, list):
        for period in matrix:
            if not isinstance(period, dict):
                continue
            label = escape(first(period, "periodName", "period"))
            pf = period.get("freshness") or {}
            suffix = " · 过时" if pf.get("stale") else ""
            if period.get("success") is False:
                rows.append(label + " · 查询失败")
            else:
                names = "、".join(
                    first(r, "roomName", "roomId")
                    for r in (period.get("rooms") or [])[:4]
                    if isinstance(r, dict)
                )
                stamp = first(pf, "fetchedAt", "fetched_at")
                if pf.get("partial") or pf.get("refreshErrors"):
                    suffix += " · 部分失败"
                rows.append(
                    f"{label} · 返回 {escape(period.get('total', 0))} 间{suffix}"
                    + ("：" + escape(names, 100) if names else "")
                    + (" · 更新 " + escape(stamp, 50) if stamp else "")
                )
        summary = "各大节结果如下；仅反映学校系统登记的课程与占用。"
    elif isinstance(data, dict) and data.get("status") in {"free", "occupied"}:
        summary = (
            "该时段有登记课程占用。"
            if data["status"] == "occupied"
            else "该时段未发现登记课程占用。"
        )
        rows = [escape(first(data, "roomName", "roomId"))]
        rows.extend(
            escape(first(c, "courseName", "sectionText"))
            for c in data.get("courses", [])
            if isinstance(c, dict)
        )
        notices.append("仅反映学校系统登记的课程与占用，现场使用请遵守教室安排。")
    else:
        kind = next(
            (
                k
                for k in (
                    "seats",
                    "locations",
                    "records",
                    "appointments",
                    "rooms",
                    "classrooms",
                    "campuses",
                    "buildings",
                    "types",
                    "terms",
                    "tasks",
                    "data",
                )
                if isinstance(result.get(k), list)
            ),
            "",
        )
        if not kind:
            return None
        items = [i for i in (result.get(kind) or []) if isinstance(i, dict)]
        rows = [_row(item, kind) for item in items[:500]]
        if kind == "seats":
            available, total = result.get("available_count"), result.get("total_count")
            summary = (
                f"上游报告可用 {escape(available)}/{escape(total)} 个；尚未预约。"
                if isinstance(available, int) and isinstance(total, int)
                else f"返回 {len(items)} 个座位；尚未预约。"
            )
        else:
            total = result.get("total", len(items))
            summary = (
                f"本次取得 {len(items)} 项，接口报告总数 {escape(total)}。"
                if kind
                else "查询已返回，请使用文字结果查看详情。"
            )
        if not items and kind:
            summary = (
                "查询未完整返回，无法确认是否有符合条件的结果。"
                if partial
                else "当前条件下没有返回结果。"
                + ("没有满足条件的可用座位；尚未预约。" if kind == "seats" else "")
            )
        if len(items) > 500:
            notices.append("结果过多，仅展示前 500 项，请收窄条件重新查询。")
        if tool == "empty_classroom_query":
            if kind in {"rooms", "classrooms"} and view in {"", "free"}:
                if stale:
                    title = "这条结果已过期"
                elif not items and not partial:
                    title = "没有符合条件的空教室"
                else:
                    title = "空教室查询结果"
                if stale:
                    summary = "这是此前取得的快照，当前状态需重新查询。"
                elif items:
                    summary = f"本次返回 {len(items)} 间符合条件的教室。"
                    if total != len(items):
                        summary += f"查询返回总数 {escape(total)} 间。"
                elif not partial:
                    summary = "本次查询没有返回符合条件的教室，不推测具体原因。"
            notices.append(
                "仅反映学校系统登记的课程与占用，不代表现场无人或可预约；现场使用请遵守学校安排。"
            )
        elif kind not in {"records", "appointments"}:
            notices.append("查询结果不代表预约成功；实际预约仍须用户核对并确认。")
    actions = _read_actions(tool, result)
    # Backend record pagination uses the existing CLI dialect, never invented seat paging.
    if isinstance(result.get("records"), list):
        page, limit, total = (
            result.get("page"),
            result.get("limit"),
            result.get("total"),
        )
        cli = (result.get("cli") or {}).get("command", "")
        if (
            isinstance(page, int)
            and isinstance(limit, int)
            and isinstance(total, int)
            and page * limit < total
            and cli
        ):
            command = (
                re.sub(r"\s+--page(?:=|\s+)\d+", "", text(cli, 170))
                + f" --page {page + 1}"
            )
            candidate = _read_actions(tool, {"cli": {"command": command}})[0]
            actions = (("查询下一批", candidate[1]),) + actions[:1]
    return CampusCard(
        title,
        conditions,
        summary,
        tuple(rows),
        freshness,
        tuple(notices),
        actions,
    )
