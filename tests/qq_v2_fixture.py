"""用发布版 V2 签发群事件，并通过 AstrBot 服务注册表调用 qq-native。"""

import os
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

V2_NAME = "astrbot_plugin_qq_official_v2adapter"
V2_ID = f"astrhub/{V2_NAME}"


def v2_source_path():
    configured = os.environ.get("QQ_V2_SOURCE")
    source = (
        Path(configured)
        if configured is not None
        else Path(__file__).resolve().parents[2] / V2_NAME
    )
    in_ci = any(
        os.getenv(flag, "").lower() in ("true", "1")
        for flag in ("CI", "GITHUB_ACTIONS")
    )
    if configured is None and not in_ci and not source.exists():
        pytest.skip(f"请设置 QQ_V2_SOURCE 或将 {V2_NAME} 检出到插件同级目录")
    required = (
        "main.py",
        "v2/adapter.py",
        "v2/services/native.py",
        "contract/qq-native/__init__.pyi",
    )
    if configured == "" or not all((source / name).is_file() for name in required):
        pytest.fail(
            f"需要带 qq-native 服务的独立 QQ V2 适配器源码：{source}", pytrace=False
        )
    return source.resolve()


@pytest.fixture
async def v2_game(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(v2_source_path()))
    from astrbot.core.star.plugin_service import PluginServiceRegistry
    from astrbot.core.star.star import StarMetadata
    from astrbot.core.utils.plugin_scope import plugin_scope
    from v2.adapter import V2Adapter
    from v2.client import V2Client
    from v2.connection_config import normalize_connection
    from v2.errors import V2Error
    from v2.extensions.callbacks import PortableButtonEvent
    from v2.extensions.events import ExtensionEvent
    from v2.extensions.interactions import PortableClick
    from v2.extensions.management import Management
    from v2.extensions.state import ExtensionStore
    from v2.messaging.convert import convert_chat
    from v2.messaging.store import MessageStore
    from v2.models import InstanceKey
    from v2.protocol import RawEnvelope
    from v2.services.native import NativeService, QQNative
    from v2.services.runtime import Runtime
    from v2.transport.http import HTTPTransport

    from tests.qqoffice_fake import make_plugin

    class Platform(SimpleNamespace):
        meta = V2Adapter.meta
        get_client = V2Adapter.get_client
        create_event = V2Adapter.create_event

    registry = PluginServiceRegistry()
    provider = StarMetadata(name=V2_NAME, author="Astrhub")
    platforms = {}
    context = SimpleNamespace(
        service=registry,
        get_platform_inst=platforms.get,
        get_all_stars=lambda: [provider],
        add_llm_tools=lambda *_: None,
    )
    messages = MessageStore(tmp_path / "messaging.sqlite3")
    ledger = ExtensionStore(messages)
    owner = SimpleNamespace(
        stopping=False, instances=platforms.values(), messages=messages
    )
    runtime = Runtime(owner)
    owner.plugin_services = SimpleNamespace(runtime=runtime)
    native = NativeService(runtime)
    native.set_group_restrict_chat_setting = AsyncMock(
        wraps=native.set_group_restrict_chat_setting
    )
    native.extension_status = AsyncMock(wraps=native.extension_status)
    with plugin_scope(provider.plugin_id), registry._lifecycle(provider):
        registry.provide((QQNative, native))

    monkeypatch.setattr(
        "astrbot.core.platform.astr_message_event.Metric.upload", AsyncMock()
    )
    monkeypatch.setattr(registry, "require", AsyncMock(wraps=registry.require))
    plugin = make_plugin(tmp_path, monkeypatch, context=context)
    plugin.chamber_count = plugin.fixed_bullet_count = 1
    plugin.min_ban = plugin.max_ban = 30
    sequence = count(1)
    send = AsyncMock(return_value={"message_id": "sent"})
    exchange = AsyncMock(return_value=(204, b"", {}))

    def source(
        transport="websocket",
        intents=1 << 26,
        *,
        management_writes=True,
        platform_id="自定义实例",
        appid="APP-V2",
    ):
        config = normalize_connection(
            {
                "id": platform_id,
                "appid": appid,
                "transport": transport,
                "intents": intents,
            }
        )
        identity = InstanceKey.from_config(config)
        client = V2Client(identity)
        http = HTTPTransport(
            identity, "", token_provider=AsyncMock(return_value="local-token")
        )
        http._exchange = exchange
        state = client._state
        state.runtime, state.extension_state, state.http = runtime, ledger, http
        state.sender = SimpleNamespace(send=send)
        state.management = Management(
            identity,
            http,
            ledger,
            messages,
            settings=lambda: {"management_writes": management_writes},
        )
        adapter = Platform(
            config=config,
            identity=identity,
            client=client,
            owner=owner,
            bot_id="bot",
            session_isolated=True,
        )
        platforms[identity.platform_id] = adapter

        def message(
            *, button=None, member="player-openid", role="member", observed=True
        ):
            now = datetime.now(UTC)
            seq = next(sequence)
            data = {
                "id": f"source-{seq}",
                "group_openid": "group-openid",
                "timestamp": now.isoformat(),
            }
            payload = {"op": 0, "id": f"event-{seq}", "d": data}
            if button is not None:
                data.update(
                    scene="group",
                    type=11,
                    application_id=identity.robot.appid,
                    group_member_openid=member,
                )
                payload["t"] = "INTERACTION_CREATE"
                interaction = ExtensionEvent.parse(identity, payload, now.timestamp())
                return PortableButtonEvent(
                    adapter,
                    interaction,
                    PortableClick(0, button.id, button.action.data),
                )
            data.update(
                content="/装填",
                author={
                    "member_openid": member,
                    "member_role": role,
                    "member_nickname": "owner",
                },
            )
            payload["t"] = "GROUP_AT_MESSAGE_CREATE"
            chat = convert_chat(
                identity,
                RawEnvelope(payload, now.timestamp()),
                isolated=adapter.session_isolated,
                bot_id=adapter.bot_id,
            )
            if observed:
                messages.observe(chat)
            return adapter.create_event(chat.message)

        return SimpleNamespace(
            message=message,
            adapter=adapter,
            send=send,
            exchange=exchange,
            error=V2Error,
            remove_service=lambda: registry._remove(provider),
            ledger=ledger,
            native=native,
        )

    try:
        yield plugin, source
    finally:
        await plugin.terminate()
        registry._remove(provider)
        runtime.close()
        await ledger.close()
        messages.close()
