"""独立 QQ V2 的群事件来源和原生服务调用。"""

from dataclasses import dataclass, field
from functools import partial
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, ServiceUnavailableError

from .downed import MuteWindow, MuteWriter
from .qq_official import (
    GameGroup,
    check_unknown_mute,
    is_qq_group,
    is_qq_v2,
    v2_event_data,
)

PROVIDER_ID = "astrhub/astrbot_plugin_qq_official_v2adapter"
UNAVAILABLE_HINT = (
    "QQ V2 的 qq-native 服务不可用，请安装或启用 1.x 版本的独立 QQ 官方 V2 适配器。"
)
INVALID_SOURCE_HINT = "无法确认 QQ V2 群消息的机器人来源，请重新发送指令。"


class InvalidSource(ValueError):
    """群事件与原始来源或当前平台实例不符。"""


@dataclass(frozen=True)
class V2Source:
    group: GameGroup
    member: str
    role: str
    ref: dict[str, str] = field(repr=False)


def event_source(context: Context, event: AstrMessageEvent) -> V2Source:
    """从宿主群事件复制来源，用平台配置核对路由的机器人。"""
    if not is_qq_v2(event) or not is_qq_group(event):
        raise InvalidSource(INVALID_SOURCE_HINT)
    ref = event.get_extra("qq_v2_ref")
    platform_id = event.get_platform_id()
    if (
        type(ref) is not dict
        or ref.keys() != {"platform_id", "generation", "source"}
        or not all(isinstance(value, str) and value.strip() for value in ref.values())
        or ref["platform_id"] != platform_id
    ):
        raise InvalidSource(INVALID_SOURCE_HINT)
    platform = context.get_platform_inst(platform_id)
    if platform is None:
        raise InvalidSource(INVALID_SOURCE_HINT)
    meta = platform.meta()
    appid = platform.config.get("appid")
    environment = platform.config.get("environment")
    robot = getattr(event.route, "robot", None)
    data = v2_event_data(event)
    if (
        meta.id != platform_id
        or meta.name != event.get_platform_name()
        or not isinstance(appid, str)
        or not appid
        or environment not in ("production", "sandbox")
        or getattr(robot, "appid", None) != appid
        or getattr(robot, "environment", None) != environment
        or data.get("application_id", appid) != appid
    ):
        raise InvalidSource(INVALID_SOURCE_HINT)
    group = GameGroup(
        event.get_group_id(), platform_id, appid, environment == "sandbox"
    )
    role = ""
    if event.get_button_interaction() is None:
        role = str(data["author"].get("member_role") or "").lower()
    return V2Source(group, event.get_sender_id(), role, ref.copy())


async def checked_event_source(
    context: Context, event: AstrMessageEvent, expected: V2Source | None = None
) -> tuple[Any, V2Source]:
    """仅使用本次事件的引用，并在服务核验完成后确认事件未被替换。"""
    native = await context.service.require(PROVIDER_ID, "qq-native", timeout=0)
    current = event_source(context, event)
    if expected is not None and current != expected:
        raise InvalidSource(INVALID_SOURCE_HINT)
    source = expected or current
    try:
        status = await native.get_status(source.ref)
    except ServiceUnavailableError:
        raise
    except Exception:
        raise InvalidSource(INVALID_SOURCE_HINT) from None
    if (
        not isinstance(status, dict)
        or status.get("platform_id") != source.group.platform_id
        or status.get("generation") != source.ref["generation"]
        or event_source(context, event) != source
    ):
        raise InvalidSource(INVALID_SOURCE_HINT)
    return native, source


async def prepare_mute(
    context: Context,
    event: AstrMessageEvent,
    group: GameGroup,
    member: str,
    expected: V2Source | None,
) -> MuteWriter | str:
    try:
        native, source = await checked_event_source(context, event, expected)
    except ServiceUnavailableError:
        return "v2_svc_missing"
    except InvalidSource:
        return "no_source"
    if member != source.member or group != source.group:
        return "no_source"
    return partial(_mute_member, native, source)


async def _mute_member(native, source: V2Source, window: MuteWindow) -> str | None:
    members = [
        {
            "op": "add",
            "member_openid": source.member,
            "mute_expire_at": window.expires_at.isoformat(),
        }
    ]
    try:
        result = await native.set_group_restrict_chat_setting(
            source.ref, source.group.group_id, members
        )
    except ServiceUnavailableError:
        return "v2_svc_missing"
    except PermissionError:
        return "bot_admin"
    except Exception as exc:
        code = getattr(exc, "code", None)
        phase = getattr(exc, "phase", None)
        if phase not in ("result_unknown", "partial"):
            if code in (
                "invalid_ref",
                "stale_source",
                "stale_generation",
                "stale_owner",
                "identity_mismatch",
            ):
                return "no_source"
            if code == "management_disabled":
                return "management_disabled"
            if phase in ("rejected", "not_sent"):
                message = str(exc)
                if "机器人不是群管理员" in message or (
                    "机器人" in message and "权限" in message
                ):
                    return "bot_admin"
                if any(word in message for word in ("群主", "管理员", "普通成员")):
                    return "target_immune"
                return "mute_failed"
        operation_id = getattr(exc, "operation_id", None)
        if operation_id:
            try:
                receipt = await native.extension_status(source.ref, operation_id)
            except Exception as error:
                logger.warning(f"无法查询 QQ V2 原禁言记录：{type(error).__name__}")
            else:
                if (
                    isinstance(receipt, dict)
                    and receipt.get("op_id") == operation_id
                    and receipt.get("kind") == "group_restrict_chat"
                ):
                    if receipt.get("state") == "succeeded":
                        return None
                    if receipt.get("state") in ("rejected", "not_sent"):
                        return "mute_failed"
    else:
        if result is None or isinstance(result, dict):
            return None
    return await check_unknown_mute(
        lambda: native.get_group_restrict_chat_setting(
            source.ref, source.group.group_id
        ),
        source.member,
        window.expires_at,
    )


async def send_group_notice(context: Context, source: V2Source, text: str) -> None:
    """按原事件的签名引用发送，实例换代后不改用新的机器人。"""
    try:
        native = await context.service.require(PROVIDER_ID, "qq-native", timeout=0)
        await native.send(
            source.ref, "group", source.group.group_id, text, markdown=False
        )
    except ServiceUnavailableError:
        logger.warning(UNAVAILABLE_HINT)
    except Exception as exc:
        logger.warning(f"QQ V2 群通知发送失败，不再补发: {type(exc).__name__}")
