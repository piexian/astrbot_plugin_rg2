"""游戏会话来源与 QQ 官机原生按钮。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import ActionRow, Button
from astrbot.api.platform import MessageType
from astrbot.api.star import Context
from botpy.errors import ForbiddenError, ServerError

# botpy 只保留错误文案，V2 则保留 QQ 的业务错误码。
_PANEL_REJECTIONS = {
    304036: "没有 markdown 模板的权限",
    304037: "没有发消息按钮组件的权限",
    304038: "消息按钮组件不存在",
    304039: "消息按钮组件解析错误",
    304040: "消息按钮组件消息内容错误",
    305007: "键盘样式参数错误",
    40034011: "无效的markdown内容",
    40034029: "内联键盘行/列超限",
    40034124: "markdown消息参数错误",
    40034127: "无markdown模板权限",
}


@dataclass(frozen=True)
class GameGroup:
    group_id: str
    platform_id: str = ""
    appid: str = ""
    sandbox: bool = False

    def panel_data(self, round_id: str) -> dict:
        return {
            "group_id": self.group_id,
            "platform_id": self.platform_id,
            "appid": self.appid,
            "sandbox": self.sandbox,
            "round_id": round_id,
        }


async def check_unknown_mute(
    read_settings: Callable[[], Awaitable[dict]], member: str, expires_at: datetime
) -> str:
    """只核对本次请求的成员和期限，名单不能证明写请求成功。"""
    try:
        # 可选复核不应拖延游戏回复。
        async with asyncio.timeout(1.0):
            settings = await read_settings()
    except Exception as exc:
        logger.warning(f"无法核对 QQ 群成员禁言，不再查询：{type(exc).__name__}")
        return "mute_unknown"
    members = settings.get("members") if isinstance(settings, dict) else None
    if isinstance(members, list):
        for row in members:
            if not isinstance(row, dict) or row.get("member_openid") != member:
                continue
            try:
                observed = datetime.fromisoformat(row["mute_expire_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if observed == expires_at and observed > datetime.now(UTC):
                return "mute_observed"
    return "mute_unknown"


def uses_qqoffice(event: AstrMessageEvent) -> bool:
    return event.get_platform_name() in ("qq_official", "qq_official_webhook")


def is_qq_v2(event: AstrMessageEvent) -> bool:
    return event.get_platform_name() in ("qq_official_v2", "qq_official_v2_webhook")


def supports_game_buttons(event: AstrMessageEvent, context: Context) -> bool:
    if event.get_platform_name() == "qq_official_v2":
        platform = context.get_platform_inst(event.get_platform_id())
        return (
            platform is not None and platform.config.get("intent_interaction") is True
        )
    return _builtin_game_buttons(event)


def _builtin_game_buttons(event: AstrMessageEvent) -> bool:
    if event.get_platform_name() != "qq_official":
        return False
    intents = getattr(getattr(event, "bot", None), "intents", None)
    return type(intents) is not int or bool(intents & (1 << 26))


class GameButtonFilter(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        # V2 的互动意图和事件来源由持有 Context 的处理器核对。
        return event.get_platform_name() == "qq_official_v2" or _builtin_game_buttons(
            event
        )


def v2_event_data(event: AstrMessageEvent) -> dict:
    raw = event.message_obj.raw_message
    data = raw.get("d") if isinstance(raw, dict) else None
    return data if isinstance(data, dict) else {}


def is_qq_group(event: AstrMessageEvent) -> bool:
    group_id = event.get_group_id()
    if not group_id or event.get_message_type() != MessageType.GROUP_MESSAGE:
        return False
    raw = event.message_obj.raw_message
    if is_qq_v2(event):
        route = getattr(event, "route", None)
        data = v2_event_data(event)
        if (
            not isinstance(raw, dict)
            or raw.get("op") != 0
            or getattr(route, "scene", None) != "group"
            or route.target != group_id
            or not isinstance(group_id, str)
            or data.get("group_openid") != group_id
        ):
            return False
        kind = raw.get("t")
        if event.get_button_interaction() is not None:
            if (
                kind != "INTERACTION_CREATE"
                or data.get("scene") != "group"
                or data.get("type") != 11
            ):
                return False
            member = data.get("group_member_openid")
        elif kind in (
            "GROUP_AT_MESSAGE_CREATE",
            "GROUP_MESSAGE_CREATE",
        ) and not raw.get("derived_from_interaction"):
            author = data.get("author")
            member = author.get("member_openid") if isinstance(author, dict) else None
        else:
            return False
        return bool(
            isinstance(member, str)
            and member
            and member == event.get_sender_id()
            and getattr(route, "user", None) in (None, member)
        )
    return (
        uses_qqoffice(event)
        and group_id == getattr(raw, "group_openid", None)
        and getattr(raw, "scene", "group") == "group"
    )


def panel_rejected(event: AstrMessageEvent, exc: Exception) -> bool:
    """只有适配器明确未发送按钮或 QQ 明确拒绝时才改发文本。"""
    if is_qq_v2(event):
        phase = getattr(exc, "phase", None)
        if phase not in ("not_sent", "rejected"):
            return False
        http_status = getattr(exc, "http_status", None)
        if http_status is not None and (http_status == 408 or http_status >= 500):
            return False
        code = getattr(exc, "code", None)
        if phase == "not_sent":
            return code in ("unsupported", "invalid_message")
        return code == "qq_api_error" and (
            http_status == 403
            or getattr(exc, "business_code", None) in _PANEL_REJECTIONS
        )
    if isinstance(exc, ForbiddenError):
        return True
    if isinstance(exc, ValueError):
        return str(exc).startswith(
            ("QQ inline keyboard", "Unsupported QQ inline keyboard button action.")
        )
    if isinstance(exc, ServerError):
        message = str(exc).strip().lower()
        return (
            message == "不允许发送原生 markdown"
            or message in _PANEL_REJECTIONS.values()
        )
    return False


def build_panel_row(data: dict, turn: int | None, timeout: float) -> ActionRow:
    if turn is None:
        buttons = [
            Button(
                id="rg2:load", label="开始游戏", action=Button.CallbackAction(data=data)
            )
        ]
    else:
        buttons = [
            Button(
                id="rg2:shoot",
                label="开枪",
                action=Button.CallbackAction(data={**data, "turn": turn}),
            ),
            Button(
                id="rg2:status", label="状态", action=Button.CallbackAction(data=data)
            ),
        ]
    return ActionRow(buttons=buttons, action_timeout=timeout)
