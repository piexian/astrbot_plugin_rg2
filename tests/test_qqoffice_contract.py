"""真实扩展契约：在本地记录原生回包、禁言和延迟通知。"""

import asyncio
import importlib
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from astrbot_plugin_rg2.main import QQOFFICE_PLUGIN, RevolverGunPlugin
from tests.qqoffice_fake import native_event

SOURCE = Path(
    os.environ.get(
        "QQOFFICE_SOURCE", str(Path(__file__).resolve().parents[2] / QQOFFICE_PLUGIN)
    )
)
if not (SOURCE / "core" / "plugin_service.py").is_file():
    pytest.skip(
        "设置 QQOFFICE_SOURCE 可运行真实提供者契约测试", allow_module_level=True
    )
Client = pytest.importorskip("botpy.client").Client
ConnectionState = pytest.importorskip("botpy.connection").ConnectionState
package = types.ModuleType("sdk_contract_qqoffice")
package.__path__ = [str(SOURCE)]
sys.modules[package.__name__] = package
Provider = importlib.import_module(f"{package.__name__}.main").Main


class LocalHTTP:
    def __init__(self):
        self._token = object()
        self.is_sandbox = False
        self.calls = []
        self.fail_messages = False

    async def request(self, route, **kwargs):
        self.calls.append((route.method, route.path, kwargs))
        if (
            self.fail_messages
            and route.method == "POST"
            and route.path.endswith("/messages")
        ):
            raise TimeoutError("upstream result is unknown")
        return {"id": f"M{len(self.calls)}", "file_info": "local-file", "ttl": 3600}


def make_adapter(pid="A", appid="bot-A"):
    http = LocalHTTP()
    client = Client.__new__(Client)
    client._closed = False
    client.loop = asyncio.get_running_loop()
    client.api = NS(_http=http)
    client.http = http
    client.intents = (1 << 30) | (1 << 26)
    client._connection = NS(
        state=ConnectionState(client.ws_dispatch, client.api), _session_list=[]
    )
    return NS(
        appid=appid,
        config={"id": pid, "appid": appid},
        client=client,
        get_client=lambda: client,
        meta=lambda: NS(name="qq_official", id=pid),
        intents=NS(value=client.intents),
    )


@pytest.fixture
async def pair(tmp_path, monkeypatch):
    def data_dir(name=None):
        path = tmp_path / (name or "provider")
        path.mkdir(exist_ok=True)
        return path

    monkeypatch.setattr("astrbot_plugin_rg2.main.StarTools.get_data_dir", data_dir)
    adapters = {"A": make_adapter(), "B": make_adapter("B", "bot-B")}
    manager = NS(_inst_map={key: {"inst": value} for key, value in adapters.items()})
    registry = {}
    context = NS(
        platform_manager=manager,
        get_registered_star=registry.get,
        get_platform_inst=lambda pid: manager._inst_map[pid]["inst"],
        add_llm_tools=lambda *args: None,
        get_config=lambda *args: {},
    )
    provider = Provider(context, {"retry_max": 0})
    meta = NS(name=QQOFFICE_PLUGIN, activated=True, star_cls=provider, version="0.3.0")
    registry[QQOFFICE_PLUGIN] = meta
    consumer = RevolverGunPlugin(context, {})
    try:
        yield NS(
            provider=provider,
            consumer=consumer,
            meta=meta,
            registry=registry,
            adapters=adapters,
            manager=manager,
        )
    finally:
        await consumer.terminate()
        await provider.terminate()


async def start(pair):
    await pair.provider.initialize()
    await pair.consumer.initialize()
    assert pair.consumer.qq_svc is pair.provider.get_service()


@pytest.mark.asyncio
async def test_native_button_mutes_clicking_member_through_real_provider(
    pair, monkeypatch
):
    await start(pair)
    client = pair.adapters["B"].client
    monkeypatch.setattr(
        pair.consumer, "_create_chambers", lambda n: [True] + [False] * 5
    )
    event = native_event(client, "B")
    assert [r async for r in pair.consumer.load_bullets(event)] == []
    (_, row) = event.send.await_args.args[0].chain
    click = native_event(client, "B", button=row.buttons[0], member="clicker")
    await pair.consumer.button_shoot(click)
    click.send.assert_awaited_once()
    response = click.send.await_args.args[0].chain
    assert "禁言" in response[0].text and response[1].buttons[0].id == "rg2:load"
    assert len(client.http.calls) == 1
    _, path, kwargs = client.http.calls[0]
    assert path == "/v2/groups/G/restrict_chat_setting"
    assert kwargs["json"]["members"][0]["member_openid"] == "clicker"
    assert not pair.adapters["A"].client.http.calls


@pytest.mark.asyncio
async def test_real_provider_unready_is_not_bound(pair):
    await pair.consumer.initialize()
    assert pair.consumer.get_service().get_status()["ready"] is True
    assert pair.consumer.qq_svc is None
    assert pair.consumer.qqoffice_dependency_status()["available"] is False
    await pair.provider.initialize()
    await pair.consumer._on_expand_loaded(pair.meta)
    assert pair.consumer.qq_svc is pair.provider.get_service()


@pytest.mark.asyncio
async def test_dependency_status_tracks_current_registry(pair):
    await start(pair)
    pair.meta.activated = False
    dep = pair.consumer.get_service().get_status()["dependencies"]["qqoffice"]
    assert dep["available"] is False
    assert dep["state"] == "disabled"
    assert dep["activated"] is False
    pair.registry.clear()
    assert pair.consumer.qqoffice_dependency_status()["state"] == "missing"


@pytest.mark.asyncio
async def test_closed_provider_rejected_and_consumer_unbinds(pair):
    await start(pair)
    old = pair.provider.get_service()
    await pair.provider.terminate()
    assert pair.consumer.qqoffice_dependency_status()["available"] is False
    assert pair.consumer._try_bind_qqoffice() is False
    assert pair.consumer.qq_svc is None
    assert old.get_status()["state"] == "closed"


@pytest.mark.asyncio
async def test_delayed_send_timeout_is_not_replayed(pair):
    await start(pair)
    client = pair.adapters["A"].client
    event = native_event(client)
    delayed = pair.consumer._delay_view_for(event)
    client.http.fail_messages = True
    await pair.consumer._send_group_text(event, "G", "通知", qq_view=delayed)
    assert len(client.http.calls) == 1
    assert client.http.calls[0][1] == "/v2/groups/G/messages"
    assert not pair.adapters["B"].client.http.calls


@pytest.mark.asyncio
async def test_real_provider_mute_and_delayed_identity_guard(pair):
    await start(pair)
    event = native_event(pair.adapters["A"].client)
    view = pair.consumer._view_for_event(event)
    assert await pair.consumer._ban_user(event, "U", is_bannable=True, qq_view=view) > 0
    mute = pair.adapters["A"].client.http.calls[-1]
    assert mute[1] == "/v2/groups/G/restrict_chat_setting"
    assert mute[2]["json"]["members"][0]["member_openid"] == "U"
    delayed = pair.consumer._delay_view_for(event)
    replacement = make_adapter("A", "different-bot")
    pair.manager._inst_map["A"] = {"inst": replacement}
    await pair.consumer._send_group_text(event, "G", "通知", qq_view=delayed)
    assert replacement.client.http.calls == []


@pytest.mark.asyncio
async def test_real_provider_rejects_click_after_client_replacement(pair):
    await start(pair)
    old_client = pair.adapters["A"].client
    status = native_event(old_client)
    assert [r async for r in pair.consumer.game_status(status)] == []
    load = status.send.await_args.args[0].chain[1].buttons[0]
    click = native_event(old_client, button=load)
    replacement = make_adapter("A", "bot-A")
    pair.manager._inst_map["A"] = {"inst": replacement}
    await pair.consumer.button_load(click)
    click.send.assert_not_awaited()
    assert not pair.consumer.group_games and not replacement.client.http.calls


@pytest.mark.asyncio
async def test_dependency_reload_replaces_cached_service(pair):
    await start(pair)
    old = pair.consumer.qq_svc
    await pair.provider.terminate()
    replacement = Provider(pair.provider.context, {"retry_max": 0})
    pair.meta.star_cls = replacement
    try:
        await replacement.initialize()
        await pair.consumer._on_expand_loaded(pair.meta)
        assert pair.consumer.qq_svc is replacement.get_service()
        assert pair.consumer.qq_svc is not old
        assert old.get_status()["state"] == "closed"
        assert pair.consumer.qqoffice_dependency_status()["available"] is True
    finally:
        await replacement.terminate()


@pytest.mark.asyncio
async def test_dependency_probe_does_not_bind_or_send(pair):
    await pair.provider.initialize()
    status = pair.consumer.qqoffice_dependency_status()
    assert status["state"] == "unbound" and status["ready"] is True
    assert status["available"] is False and pair.consumer.qq_svc is None
    assert all(not adapter.client.http.calls for adapter in pair.adapters.values())


@pytest.mark.asyncio
async def test_delayed_notification_follows_same_robot_after_reload(pair):
    await start(pair)
    old_client = pair.adapters["A"].client
    event = native_event(old_client)
    delayed = pair.consumer._delay_view_for(event)
    replacement = make_adapter("A", "bot-A")
    pair.manager._inst_map["A"] = {"inst": replacement}
    await pair.consumer._send_group_text(event, "G", "通知", qq_view=delayed)
    assert not old_client.http.calls
    assert [call[1] for call in replacement.client.http.calls] == [
        "/v2/groups/G/messages"
    ]
