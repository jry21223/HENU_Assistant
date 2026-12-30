"""Read-only card snapshots and LangBot delivery, isolated by bot/chat/sender."""

from __future__ import annotations

import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from langbot_plugin.api.entities.builtin.platform import message
from langbot_plugin.api.proxies.query_based_api import QueryBasedAPIProxy

from henu_plugin.message_cards import READ_TOOLS, CampusCard, RenderedCard, build_card

CARD_QUERY_VAR = "_henu_cards_v1"
PAGE_COMMAND = re.compile(r"^card\s+page\s+([a-f0-9]{32})\s+([1-9][0-9]{0,2})$", re.I)


def private_only_request(tool: str, params: dict, scene: str) -> bool:
    if scene != "group":
        return False
    if tool == "henu_cli":
        from henu_plugin.cli import inspect_cli_command

        spec = inspect_cli_command(str(params.get("command") or ""))
        tool, params = spec.resolved_tool or "", spec.params
    if tool in {
        "system_status",
        "schedule_query",
        "grade_query",
        "fetch_schedule",
        "sync_schedule",
        "setup_account",
        "set_calibration_source",
        "smart_course_selection",
        "smart_course_select",
        "seminar_group",
        "library_reserve",
        "library_auto_signin",
        "library_cancel",
        "seminar_reserve",
        "seminar_signin",
        "seminar_cancel",
    } or tool.startswith(("yunfz_", "yuketang_", "course_")):
        return True
    if tool == "library_query":
        return (params.get("view") or "current") in {"current", "records"}
    if tool == "seminar_query":
        return (params.get("view") or "rooms") in {"records", "signin_tasks"}
    return False


@dataclass(frozen=True)
class CardScope:
    bot: str
    scene: str
    chat: str
    sender: str

    @classmethod
    def from_session(cls, bot: str, session) -> CardScope:
        scene = str(getattr(session.launcher_type, "value", session.launcher_type))
        return cls(str(bot), scene, str(session.launcher_id), str(session.sender_id))

    def valid(self) -> bool:
        return (
            self.scene in {"person", "group"}
            and all(
                v and v not in {"0", "None", "unknown"}
                for v in (self.bot, self.chat, self.sender)
            )
            and not (self.scene == "group" and self.sender == self.chat)
        )


class CardStore:
    """Bounded, ephemeral display state. Repeated pages never call campus APIs."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.entries: OrderedDict[str, tuple[float, CardScope, CampusCard]] = (
            OrderedDict()
        )

    def put(self, scope: CardScope, card: CampusCard) -> str:
        if not scope.valid():
            raise ValueError("卡片缺少有效调用人或会话")
        now = self.clock()
        for key, (expires, _, _) in list(self.entries.items()):
            if expires <= now:
                del self.entries[key]
        token = uuid.uuid4().hex
        self.entries[token] = (now + 120, scope, card)
        while len(self.entries) > 128:
            self.entries.popitem(last=False)
        return token

    def page(self, scope: CardScope, token: str, page: int) -> RenderedCard | None:
        entry = self.entries.get(token)
        if entry is None:
            return None
        expires, owner, card = entry
        if expires <= self.clock():
            self.entries.pop(token, None)
            return None
        if scope != owner or not scope.valid():
            return None
        try:
            return card.render(page, token)
        except ValueError:
            return None


def native_keyboard(card: RenderedCard, sender: str, enabled: bool = False):
    """Official command buttons; permission is an explicit deployment prerequisite.

    Uses the common documented styles 0/1 and fills the input only. Commands are
    rechecked here so a future card cannot turn a write/confirmation into a button.
    """
    if not enabled or not sender or sender in {"0", "None", "unknown"}:
        return None
    from henu_plugin.cli import inspect_cli_command

    buttons = []
    seen = set()
    has_help = False
    for label, command in (*card.actions, ("查看用法", "help")):
        if (
            not isinstance(command, str)
            or not 0 < len(command) <= 180
            or any(ord(char) < 32 for char in command)
            or "<" in command
            or ">" in command
            or command in seen
        ):
            continue
        paging = bool(PAGE_COMMAND.fullmatch(command))
        spec = inspect_cli_command(command) if not paging else None
        if not paging and (
            spec.error or not (spec.resolved_tool in READ_TOOLS or spec.is_help)
        ):
            continue
        if command == "help" and has_help:
            continue
        if not isinstance(label, str) or not 0 < len(label) <= 10:
            continue
        seen.add(command)
        has_help = has_help or bool(spec and spec.is_help)
        buttons.append(
            {
                "id": str(len(buttons)),
                "render_data": {
                    "label": label,
                    "visited_label": label,
                    "style": 0 if paging or spec.is_help else 1,
                },
                "action": {
                    "type": 2,
                    "data": command,
                    "enter": False,
                    "reply": True,
                    "permission": {"type": 0, "specify_user_ids": [sender]},
                    "unsupport_tips": "请发送消息中的文字命令",
                },
            }
        )
        if len(buttons) == 3:
            break
    return {"content": {"rows": [{"buttons": buttons}]}} if buttons else None


def message_chain(card: RenderedCard, config: dict, sender: str, bot: str = ""):
    component = getattr(message, "HenuMarkdown", None)
    if (
        config.get("qq_cards_native", False)
        and component is not None
        and bot in config.get("qq_cards_native_bots", [])
    ):
        keyboard = native_keyboard(card, sender, config.get("qq_cards_buttons", False))
        return message.MessageChain(
            [component(markdown=card.markdown, text=card.plain, keyboard=keyboard)]
        )
    return message.MessageChain([message.Plain(text=card.plain)])


class CardDelivery:
    def __init__(self, plugin):
        self.plugin = plugin
        self.store = CardStore()
        self.page_queries: OrderedDict[tuple[str, int], float] = OrderedDict()

    def config(self) -> dict:
        return getattr(self.plugin, "config", {}) or {}

    async def clear(self, query_id: int) -> None:
        proxy = QueryBasedAPIProxy(
            query_id=query_id, plugin_runtime_handler=self.plugin.plugin_runtime_handler
        )
        await proxy.set_query_var(CARD_QUERY_VAR, None)

    async def reply_result(self, ctx, result: dict) -> bool:
        tool = (result.get("cli") or {}).get("resolved_tool", "")
        card = build_card(tool, result, {})
        if card is None or not self.config().get("qq_cards_enabled", True):
            return False
        await ctx.reply(
            message_chain(
                card.render(1),
                self.config(),
                str(ctx.event.sender_id),
                await ctx.get_bot_uuid(),
            )
        )
        return True

    async def publish(
        self, query_id: int, session, tool: str, result: dict, params: dict
    ) -> None:
        if not self.config().get("qq_cards_enabled", True):
            return
        proxy = QueryBasedAPIProxy(
            query_id=query_id, plugin_runtime_handler=self.plugin.plugin_runtime_handler
        )
        # Clear first so a later write/error cannot leave an old query as the final reply.
        await proxy.set_query_var(CARD_QUERY_VAR, None)
        card = build_card(tool, result, params)
        if card is None:
            return
        bot = await proxy.get_bot_uuid()
        scope = CardScope.from_session(bot, session)
        if not scope.valid():
            return
        token = self.store.put(scope, card)
        await proxy.set_query_var(CARD_QUERY_VAR, {"token": token})

    async def respond(self, ctx) -> bool:
        if not self.config().get("qq_cards_enabled", True):
            return False
        if getattr(ctx.event, "finish_reason", "") in {"tool_calls", "function_call"}:
            return False
        try:
            stored = await ctx.get_query_var(CARD_QUERY_VAR)
            if not isinstance(stored, dict) or not stored.get("token"):
                return False
            scope = CardScope.from_session(await ctx.get_bot_uuid(), ctx.event.session)
            card = self.store.page(scope, stored["token"], 1)
            if card is None:
                return False
            # Consume query delivery state; duplicate response hooks cannot resend.
            await ctx.set_query_var(CARD_QUERY_VAR, None)
            ctx.prevent_default()
            await ctx.reply(message_chain(card, self.config(), scope.sender, scope.bot))
            return True
        except Exception:
            # SDK/RPC errors preserve the existing text response path.
            return False

    async def handle_page(self, ctx) -> bool:
        raw = str(getattr(ctx.event, "text_message", "") or "").strip()
        if not raw:
            chain = getattr(ctx.event, "message_chain", ())
            # Raw QQ group events also contain Source/At; only user's Plain text
            # is the command. Never interpret quote/image/component labels.
            raw = "".join(
                part.text for part in chain if type(part) is message.Plain
            ).strip()
        match = PAGE_COMMAND.fullmatch(raw)
        if match is None or not self.config().get("qq_cards_enabled", True):
            return False
        from langbot_plugin.api.entities.builtin.provider.session import (
            LauncherTypes,
            Session,
        )

        ctx.prevent_default()
        ctx.prevent_postorder()
        try:
            bot = str(await ctx.get_bot_uuid())
        except Exception:
            await ctx.reply(
                message.MessageChain(
                    [message.Plain(text="暂时无法核实卡片身份，请稍后重新查询。")]
                )
            )
            return True
        key = (bot, ctx.query_id)
        if self.page_queries.get(key, 0) > time.monotonic():
            return True
        self.page_queries[key] = time.monotonic() + 120
        while len(self.page_queries) > 512:
            self.page_queries.popitem(last=False)
        try:
            event = ctx.event
            session = Session(
                launcher_type=LauncherTypes(event.launcher_type),
                launcher_id=str(event.launcher_id),
                sender_id=str(event.sender_id),
            )
            scope = CardScope.from_session(bot, session)
            card = self.store.page(scope, match[1].lower(), int(match[2]))
        except Exception:
            card = None
        if card is None:
            await ctx.reply(
                message.MessageChain(
                    [
                        message.Plain(
                            text="卡片已过期、页码无效或不属于当前调用人，请重新查询。"
                        )
                    ]
                )
            )
        else:
            await ctx.reply(message_chain(card, self.config(), scope.sender, scope.bot))
        return True
