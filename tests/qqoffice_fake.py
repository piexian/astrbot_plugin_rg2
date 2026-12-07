"""原生消息事件和 QQ 扩展身份视图的测试夹具。"""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import ButtonInteraction, Plain
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    PlatformMetadata,
)

from astrbot_plugin_rg2.main import QQOFFICE_PLUGIN, RevolverGunPlugin


def native_event(
    bot,
    platform_id="A",
    group="G",
    *,
    platform="qq_official",
    member="U",
    scene="group",
    text="",
    button=None,
    appid=None,
):
    message = AstrBotMessage()
    message.type = (
        MessageType.GROUP_MESSAGE
        if scene in ("group", "guild")
        else MessageType.FRIEND_MESSAGE
    )
    message.group_id = group if message.type == MessageType.GROUP_MESSAGE else None
    message.sender = MessageMember(member, "测试员")
    message.message_id = "NATIVE"
    message.raw_message = NS(group_openid=group if scene == "group" else None)
    if button is None:
        message.message = [Plain(text)]
    else:
        message.raw_message.scene = scene
        message.raw_message.group_member_openid = member
        message.raw_message.application_id = appid
        message.message = [
            ButtonInteraction(
                action_id=button.id, data=button.action.data, interaction_id="CLICK"
            )
        ]
    event = AstrMessageEvent(
        text,
        message,
        PlatformMetadata(platform, "test", platform_id),
        message.group_id or member,
    )
    event.bot = bot
    event.send = AsyncMock(return_value=None)
    return event


class FakeRoute:
    def __init__(self, platform_id, appid):
        self.platform_id = platform_id
        self.appid = appid
        self.reload()

    def reload(self):
        self.client = NS(http=NS(is_sandbox=False))

    def rebind(self, appid):
        self.appid = appid
        self.reload()

    def get_client(self):
        return self.client


class FakeGroupAPI:
    def __init__(self, view):
        self.view = view

    async def send(self, openid, content):
        self.view.record("group.send", target=openid, content=content)

    async def mute_member(self, openid, member_openid, expire_at):
        self.view.record(
            "group.mute_member",
            target=openid,
            member_openid=member_openid,
            expire_at=expire_at,
        )


class FakeView:
    def __init__(self, service, route, *, client=None):
        self.service = service
        self.platform_id = route.platform_id
        self.appid = route.appid
        self.client = client
        self.group = FakeGroupAPI(self)

    @property
    def robot_key(self):
        route = self.service.routes[self.platform_id]
        if route.appid != self.appid or (
            self.client is not None and self.client is not route.client
        ):
            raise RuntimeError("机器人身份或事件来源已变更")
        return NS(appid=self.appid, environment="production")

    def prefix(self):
        return self.robot_key.appid + "@production"

    def record(self, kind, **fields):
        self.service.calls.append(
            {"kind": kind, "appid": self.robot_key.appid, **fields}
        )


class FakeProviderStar:
    def __init__(self, service):
        self.service = service

    def get_service(self, api_version=1):
        assert type(api_version) is int and api_version == 1
        return self.service


class FakeQQOfficeService:
    def __init__(self, platform_id="qq_official", appid="APP-1"):
        self.state = "ready"
        self.routes = {}
        self.calls = []
        self.add_route(platform_id, appid)

    def add_route(self, platform_id, appid):
        route = FakeRoute(platform_id, appid)
        self.routes[platform_id] = route
        return route

    def get_status(self):
        return {"state": self.state, "ready": self.state == "ready", "reason": None}

    def instance(self, platform_id):
        return FakeView(self, self.routes[platform_id])

    def for_event(self, event):
        route = self.routes[event.get_platform_id()]
        if event.bot is not route.client:
            raise RuntimeError("事件来源已过期")
        return FakeView(self, route, client=event.bot)


def make_context(service):
    meta = NS(
        name=QQOFFICE_PLUGIN,
        activated=True,
        star_cls=FakeProviderStar(service),
        version="0.3.0",
    )
    registry = {QQOFFICE_PLUGIN: meta} if service else {}
    return NS(
        get_registered_star=registry.get,
        registry=registry,
        add_llm_tools=lambda *_: None,
        get_platform_inst=(service.routes if service else {}).get,
    )


def make_plugin(tmp_path, monkeypatch, card_enabled=True, context=None):
    monkeypatch.setattr(
        "astrbot_plugin_rg2.main.StarTools.get_data_dir", lambda name: tmp_path
    )
    return RevolverGunPlugin(
        context or make_context(None), {"qq_card_enabled": card_enabled}
    )


def make_bound_plugin(
    tmp_path, monkeypatch, card_enabled=True, appid="APP-1", platform_id="A"
):
    service = FakeQQOfficeService(platform_id, appid)
    plugin = make_plugin(tmp_path, monkeypatch, card_enabled, make_context(service))
    assert plugin._try_bind_qqoffice()
    return plugin, service
