"""内置 QQ 官机的原生服务与来源核验。"""

from functools import partial

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, ServiceUnavailableError

from .downed import MuteWindow, MuteWriter
from .qq_official import GameGroup, check_unknown_mute, is_qq_group

QQOFFICE_ID = "piexian/astrbot_plugin_qqoffice_expand"
INSTALL_HINT = (
    "当前未发现已加载的 astrbot_plugin_qqoffice_expand，请检查安装与加载状态。\n"
    "插件地址：https://github.com/piexian/astrbot_plugin_qqoffice_expand"
)


def qqoffice_available(context: Context) -> bool:
    return context.service.probe(QQOFFICE_ID, "qq-office") and context.service.probe(
        QQOFFICE_ID, "qq-group"
    )


def unavailable_hint(context: Context) -> str:
    meta = next(
        (m for m in context.get_all_stars() if m.plugin_id == QQOFFICE_ID), None
    )
    if meta is None:
        return INSTALL_HINT
    if not meta.activated:
        return "qqoffice_expand 已被禁用，请启用后再试。"
    return (
        "qqoffice_expand 尚未同时提供 qq-office 和 qq-group，请检查插件版本和加载状态。"
    )


def native_group(context: Context, event: AstrMessageEvent) -> GameGroup | None:
    """按宿主当前的客户端、原始群和成员确认本条消息的身份。"""
    platform_id = event.get_platform_id()
    adapter = context.get_platform_inst(platform_id)
    bot = getattr(event, "bot", None)
    if not platform_id or adapter is None or bot is None or not is_qq_group(event):
        return None
    meta = adapter.meta()
    if (
        meta.id != platform_id
        or meta.name != event.get_platform_name()
        or adapter.get_client() is not bot
    ):
        return None
    raw = event.message_obj.raw_message
    if event.get_button_interaction() is not None:
        if getattr(raw, "scene", None) != "group":
            return None
        member = getattr(raw, "group_member_openid", None)
    else:
        member = getattr(getattr(raw, "author", None), "member_openid", None)
    appid = str(adapter.appid or "")
    sandbox = getattr(getattr(bot, "http", None), "is_sandbox", None)
    if (
        not member
        or member != event.get_sender_id()
        or not appid
        or type(sandbox) is not bool
    ):
        return None
    raw_appid = getattr(raw, "application_id", None)
    if raw_appid is not None and str(raw_appid) != appid:
        return None
    return GameGroup(event.get_group_id(), platform_id, appid, sandbox)


def _matches_binding(group: GameGroup, binding: object, kind: str) -> bool:
    return (
        type(binding) is dict
        and binding.get("kind") == kind
        and binding.get("platform_id") == group.platform_id
        and binding.get("appid") == group.appid
        and binding.get("environment") == ("sandbox" if group.sandbox else "production")
    )


async def checked_event_source(
    context: Context, event: AstrMessageEvent
) -> tuple[GameGroup, dict]:
    if not context.service.probe(QQOFFICE_ID, "qq-group"):
        raise ServiceUnavailableError("qq-group 尚未注册")
    root = await context.service.require(QQOFFICE_ID, "qq-office", timeout=0)
    group = native_group(context, event)
    source = event.get_extra("qqoffice_source")
    if group is None or not _matches_binding(group, source, "event"):
        raise ValueError("QQ 事件来源与当前群或机器人不符")
    binding = source.copy()
    member = event.get_sender_id()
    await root.ref_from_event(binding)
    if (
        native_group(context, event) != group
        or event.get_sender_id() != member
        or event.get_extra("qqoffice_source") != binding
    ):
        raise ValueError("核验期间 QQ 事件来源已变更")
    return group, binding


async def prepare_mute(
    context: Context, event: AstrMessageEvent, group: GameGroup, member: str
) -> MuteWriter | str:
    try:
        api = await context.service.require(QQOFFICE_ID, "qq-group", timeout=0)
        current, binding = await checked_event_source(context, event)
    except ServiceUnavailableError:
        return "svc_missing"
    except Exception as exc:
        logger.warning(f"核对 QQ 禁言来源失败：{exc}")
        return "no_source"
    if group != current or event.get_sender_id() != member:
        return "no_source"
    return partial(_mute_member, api, binding, group.group_id, member)


async def _mute_member(
    api, binding: dict, group_id: str, member: str, window: MuteWindow
) -> str | None:
    try:
        response = await api.mute_member(
            binding, group_id, member, window.expires_at.isoformat()
        )
    except ServiceUnavailableError:
        return "svc_missing"
    except Exception as exc:
        reason = _mute_error(exc)
        logger.warning(f"QQ 群禁言未完成：{exc}")
        if reason != "mute_unknown":
            return reason
    else:
        if isinstance(response, dict):
            return None
    return await check_unknown_mute(
        lambda: api.get_mute(binding, group_id), member, window.expires_at
    )


def _mute_error(exc: Exception) -> str:
    # 扩展的路由异常在请求写出之前抛出，扩展不是本插件的导入依赖。
    if any(cls.__name__ == "QQOfficeRoutingError" for cls in type(exc).__mro__):
        return "no_source"
    status = getattr(exc, "status", None)
    code = getattr(exc, "code", None)
    phase = getattr(exc, "phase", None)
    if (
        isinstance(exc, TimeoutError)
        or phase == "result_unknown"
        or (isinstance(status, int) and (status == 408 or not 400 <= status < 500))
    ):
        return "mute_unknown"
    message = str(exc)
    if (
        isinstance(exc, PermissionError)
        or code in (401, 403)
        or status in (401, 403)
        or (
            "机器人不是群管理员" in message
            or ("机器人" in message and "权限" in message)
        )
    ):
        return "bot_admin"
    if any(word in message for word in ("群主", "管理员", "普通成员")):
        return "target_immune"
    if (
        phase in ("not_sent", "rejected")
        or isinstance(status, int)
        or (
            isinstance(code, int)
            and code != 408
            and (400 <= code < 500 or code >= 1000)
        )
    ):
        return "mute_failed"
    return "mute_unknown"


async def send_group_notice(context: Context, group: GameGroup, text: str) -> None:
    root = await context.service.require(QQOFFICE_ID, "qq-office", timeout=0)
    binding = await root.bind_instance(group.platform_id)
    if not _matches_binding(group, binding, "instance"):
        raise ValueError("群通知所属的机器人已变更")
    api = await context.service.require(QQOFFICE_ID, "qq-group", timeout=0)
    await api.send(binding, group.group_id, text)
