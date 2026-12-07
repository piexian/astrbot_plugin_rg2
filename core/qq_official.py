"""游戏会话来源与 QQ 官机原生按钮。"""

from dataclasses import dataclass

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import ActionRow, Button
from astrbot.api.platform import MessageType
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


def uses_qqoffice(event: AstrMessageEvent) -> bool:
    return event.get_platform_name() in ("qq_official", "qq_official_webhook")


def is_qq_v2(event: AstrMessageEvent) -> bool:
    return event.get_platform_name() in ("qq_official_v2", "qq_official_v2_webhook")


def supports_game_buttons(event: AstrMessageEvent) -> bool:
    platform = event.get_platform_name()
    if platform not in ("qq_official", "qq_official_v2"):
        return False
    client = getattr(event, "bot", None)
    source = (
        getattr(client, "identity", None) if platform == "qq_official_v2" else client
    )
    intents = getattr(source, "intents", None)
    return type(intents) is not int or bool(intents & (1 << 26))


class GameButtonFilter(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        return supports_game_buttons(event)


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
            getattr(route, "scene", None) != "group"
            or route.target != group_id
            or data.get("group_openid") != group_id
        ):
            return False
        kind = raw.get("t")
        if kind == "INTERACTION_CREATE" and data.get("scene") == "group":
            member = data.get("group_member_openid")
        elif kind in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            author = data.get("author")
            member = author.get("member_openid") if isinstance(author, dict) else None
        else:
            return False
        return bool(
            member
            and member == event.get_sender_id()
            and getattr(route, "user", None) in (None, member)
        )
    return (
        uses_qqoffice(event)
        and group_id == getattr(raw, "group_openid", None)
        and getattr(raw, "scene", "group") == "group"
    )


def bound_v2_group(event: AstrMessageEvent, adapter) -> GameGroup | None:
    """核对事件客户端与当前平台实例的代次，再取原群和机器人身份。"""
    if adapter is None or not is_qq_group(event):
        return None
    try:
        event.bot.check()
        identity = event.bot.identity
        robot = identity.robot
        if (
            adapter.meta().name != event.get_platform_name()
            or identity.platform_id != event.get_platform_id()
            or not identity.generation
            or event.qq is not event.bot.qq
            or identity != adapter.get_client().identity
            or robot != event.route.robot
            or v2_event_data(event).get("application_id", robot.appid) != robot.appid
        ):
            return None
        return GameGroup(
            event.route.target,
            identity.platform_id,
            robot.appid,
            robot.environment == "sandbox",
        )
    except (RuntimeError, AttributeError) as exc:
        logger.warning(f"无法绑定 QQ V2 群事件: {exc}")
        return None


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
