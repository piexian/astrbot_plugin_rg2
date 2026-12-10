"""原生 QQ 群事件、已签发的引用和异步服务夹具。"""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import ButtonInteraction, Plain
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    PlatformMetadata,
)
from astrbot.api.star import ServiceUnavailableError

from astrbot_plugin_rg2.main import RevolverGunPlugin

QQOFFICE_ID = "piexian/astrbot_plugin_qqoffice_expand"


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
    source=None,
    role="member",
):
    message = AstrBotMessage()
    if platform == "aiocqhttp":
        message.self_id = "4321"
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
        message.raw_message.author = NS(member_openid=member)
        message.raw_message.raw_data = {
            "author": {"member_openid": member, "member_role": role}
        }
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
    if source is not None:
        event.set_extra("qqoffice_source", source)
    event.send = AsyncMock(return_value=None)
    return event


class FakeRoute:
    def __init__(self, platform_id, appid, platform, sandbox):
        self.platform_id = platform_id
        self.appid = appid
        self.platform = platform
        self.sandbox = sandbox
        self.generation = 0
        self.reload()

    def meta(self):
        return PlatformMetadata(self.platform, "test", self.platform_id)

    def get_client(self):
        return self.client

    def reload(self):
        self.generation += 1
        self.client = NS(http=NS(is_sandbox=self.sandbox))
        self.issued = {}

    def rebind(self, appid):
        self.appid = appid
        self.reload()

    def instance_binding(self):
        return {
            "kind": "instance",
            "platform_id": self.platform_id,
            "appid": self.appid,
            "environment": "sandbox" if self.sandbox else "production",
        }

    def event(self, *, group="G", platform=None, **kwargs):
        binding = {
            **self.instance_binding(),
            "kind": "event",
            "generation": self.generation,
            "source_id": uuid4().hex,
        }
        self.issued[binding["source_id"]] = binding.copy()
        return native_event(
            self.client,
            self.platform_id,
            group,
            platform=platform or self.platform,
            appid=self.appid,
            source=binding,
            **kwargs,
        )

    def check_event(self, binding):
        issued = self.issued.get(binding.get("source_id"))
        if (
            type(binding.get("generation")) is not int
            or issued is None
            or binding != issued
        ):
            raise ValueError("事件引用未签发、已过期或被改动")


class FakeGroupAPI:
    def __init__(self, office):
        self.office = office

    async def send(
        self,
        binding,
        openid,
        content,
        *,
        msg_id=None,
        event_id=None,
        msg_seq=None,
        extra=None,
    ):
        route = self.office.routes[binding["platform_id"]]
        if binding != route.instance_binding():
            raise ValueError("实例身份已变更")
        self.office.calls.append(
            {
                "kind": "group.send",
                "binding": binding.copy(),
                "appid": route.appid,
                "target": openid,
                "content": content,
            }
        )
        return {}

    async def get_mute(self, binding, openid):
        self.office.routes[binding["platform_id"]].check_event(binding)
        self.office.calls.append(
            {"kind": "group.get_mute", "target": openid, "binding": binding.copy()}
        )
        return {"members": []}

    async def mute_member(self, binding, openid, member_openid, expire_at):
        route = self.office.routes[binding["platform_id"]]
        route.check_event(binding)
        self.office.calls.append(
            {
                "kind": "group.mute_member",
                "binding": binding.copy(),
                "appid": route.appid,
                "target": openid,
                "member_openid": member_openid,
                "expire_at": expire_at,
            }
        )
        return {}


class QQOfficeFixture:
    def __init__(
        self,
        platform_id="qq_official",
        appid="APP-1",
        *,
        platform="qq_official",
        sandbox=False,
    ):
        self.routes = {}
        self.calls = []
        self.group = FakeGroupAPI(self)
        self.add_route(platform_id, appid, platform=platform, sandbox=sandbox)

    def add_route(self, platform_id, appid, *, platform="qq_official", sandbox=False):
        route = FakeRoute(platform_id, appid, platform, sandbox)
        self.routes[platform_id] = route
        return route

    async def ref_from_event(self, binding):
        self.routes[binding["platform_id"]].check_event(binding)
        return None

    async def bind_instance(self, platform_id):
        return self.routes[platform_id].instance_binding()


def make_context(office=None):
    handles = {"qq-office": office, "qq-group": office.group} if office else {}
    metadata = [NS(plugin_id=QQOFFICE_ID, activated=True)] if office else []

    def probe(plugin_id, service_id):
        assert plugin_id == QQOFFICE_ID
        return service_id in handles

    async def require(plugin_id, service_id, *, timeout):
        assert timeout == 0
        if not probe(plugin_id, service_id):
            raise ServiceUnavailableError(service_id)
        return handles[service_id]

    return NS(
        service=NS(
            probe=Mock(side_effect=probe), require=AsyncMock(side_effect=require)
        ),
        handles=handles,
        metadata=metadata,
        get_all_stars=lambda: metadata,
        add_llm_tools=lambda *_: None,
        get_platform_inst=(office.routes if office else {}).get,
    )


def make_plugin(tmp_path, monkeypatch, context=None):
    monkeypatch.setattr(
        "astrbot_plugin_rg2.main.StarTools.get_data_dir", lambda name: tmp_path
    )
    return RevolverGunPlugin(context or make_context(), {})


def make_native_plugin(tmp_path, monkeypatch, **route):
    office = QQOfficeFixture(**route)
    return make_plugin(tmp_path, monkeypatch, make_context(office)), office
