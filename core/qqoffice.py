"""内置 QQ 官机的原生服务与来源核验。"""

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, ServiceUnavailableError

from .qq_official import GameGroup, is_qq_group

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
    await root.ref_from_event(binding)
    return group, binding


async def send_group_notice(context: Context, group: GameGroup, text: str) -> None:
    root = await context.service.require(QQOFFICE_ID, "qq-office", timeout=0)
    binding = await root.bind_instance(group.platform_id)
    if not _matches_binding(group, binding, "instance"):
        raise ValueError("群通知所属的机器人已变更")
    api = await context.service.require(QQOFFICE_ID, "qq-group", timeout=0)
    await api.send(binding, group.group_id, text)
