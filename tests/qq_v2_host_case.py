"""通过本地 QQ 网关和 OpenAPI 对端验证 V2 的原生点击与文本降级。"""

import asyncio
import json
import os
import secrets
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import aiohttp
import httpx
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL


APP_ID = "314159"
GROUP = "group-openid"
ACTOR = "clicker-openid"
MESSAGES = f"/v2/groups/{GROUP}/messages"
MUTE = f"/v2/groups/{GROUP}/restrict_chat_setting"


class QQPeer:
    def __init__(self):
        self.calls = defaultdict(list)
        self.click_acks = {
            ("PUT", "/interactions/click"),
            ("PUT", "/interactions/second"),
        }
        self.reject_keyboard = False
        self.last_message_id = None
        self.mute_received_at = None
        self.identify_intents = None
        self.connected = asyncio.get_running_loop().create_future()
        app = web.Application()
        app.router.add_get("/ws", self.gateway)
        app.router.add_route("*", "/{path:.*}", self.openapi)
        self.server = TestServer(app, host="127.0.0.1")

    async def gateway(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 60000}})
        identify = await ws.receive_json()
        assert identify["op"] == 2
        self.identify_intents = identify["d"]["intents"]
        ready = {"session_id": "local", "user": {"id": APP_ID}}
        await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": ready})
        self.connected.set_result(ws)
        async for msg in ws:
            if msg.json()["op"] == 1:
                await ws.send_json({"op": 11})
        return ws

    async def openapi(self, request):
        route = request.method, request.path
        if route == ("POST", MUTE):
            self.mute_received_at = datetime.now(UTC)
        if route == ("POST", "/app/getAppAccessToken"):
            return web.json_response(
                {"access_token": "local-token", "expires_in": 3600}
            )
        body = await request.json() if request.can_read_body else None
        calls = self.calls[route]
        calls.append(body)
        assert request.headers["Authorization"] == "QQBot local-token"
        assert request.headers["X-Union-Appid"] == APP_ID
        if route == ("GET", "/gateway/bot"):
            gateway = str(self.server.make_url("/ws").with_scheme("ws"))
            limits = dict(total=10, remaining=10, reset_after=60000, max_concurrency=1)
            return web.json_response(
                {"url": gateway, "shards": 1, "session_start_limit": limits}
            )
        if route == ("POST", MESSAGES):
            if self.reject_keyboard and "keyboard" in body:
                return web.json_response(
                    {"code": 304037, "message": "没有发消息按钮组件的权限"}, status=400
                )
            self.last_message_id = f"sent-{len(calls)}"
            return web.json_response({"id": self.last_message_id})
        if route == ("POST", MUTE):
            return web.Response(status=204)
        if route in self.click_acks:
            return web.json_response({})
        raise web.HTTPNotFound(text=f"未配置的 QQ 请求：{route}")

    def redirect_qq(self):
        request = aiohttp.ClientSession.request

        def local_request(session, method, url, **kwargs):
            target = URL(url)
            if target.origin() == URL("https://api.bot.qq.com"):
                url = self.server.make_url(target.raw_path_qs)
            return request(session, method, url, **kwargs)

        return patch.object(aiohttp.ClientSession, "request", local_request)


async def webhook_ingress(host, adapter, config):
    from astrbot.dashboard.api.platform import router
    from astrbot.dashboard.services.platform_service import PlatformService
    from data.plugins.astrbot_plugin_qq_official_v2adapter.v2.transport.webhook import (
        signing_key,
    )
    from fastapi import FastAPI

    await asyncio.wait_for(adapter.ready.wait(), 5)
    app = FastAPI()
    app.include_router(router)
    app.state.services = SimpleNamespace(platforms=PlatformService(host))
    key = signing_key(config["secret"])

    async def post(frame):
        body = json.dumps(frame).encode()
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Bot-Appid": APP_ID,
            "X-Signature-Timestamp": timestamp,
            "X-Signature-Ed25519": key.sign(timestamp.encode() + body).hex(),
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            reply = await client.post(
                f"/webhooks/platforms/{config['webhook_uuid']}",
                content=body,
                headers=headers,
            )
        assert (reply.status_code, reply.json()) == (200, {"op": 12})

    return post


async def receive(host, dispatch, seq, kind, data):
    data["timestamp"] = datetime.now(UTC).isoformat()
    await dispatch({"op": 0, "s": seq, "id": f"gateway-{seq}", "t": kind, "d": data})
    event = await asyncio.wait_for(host.event_queue.get(), 5)
    assert event.get_group_id() == GROUP
    assert event.message_obj.raw_message["id"] == f"gateway-{seq}"
    return event


async def execute(host, event):
    config_id = host.astrbot_config_mgr.get_conf_info(event.unified_msg_origin)["id"]
    await asyncio.wait_for(
        host.pipeline_scheduler_mapping[config_id].execute(event), 10
    )


async def process(host, dispatch, seq, kind, data):
    event = await receive(host, dispatch, seq, kind, data)
    await execute(host, event)
    return event


def group_command(message_id, text, member):
    return {
        "id": message_id,
        "group_openid": GROUP,
        "content": text,
        "author": {"member_openid": member, "member_role": "member"},
    }


def assert_one_mute(peer, actor=ACTOR):
    (restriction,) = peer.calls["POST", MUTE]
    (member,) = restriction["members"]
    assert (member["op"], member["member_openid"]) == ("add", actor)
    expiry = datetime.fromisoformat(member["mute_expire_at"])
    assert expiry.utcoffset() is not None
    remaining = (expiry - peer.mute_received_at).total_seconds()
    assert 28 <= remaining <= 31, (expiry, peer.mute_received_at, remaining)


def plain_text(body):
    assert (
        body["msg_type"] == 0 and "keyboard" not in body and "markdown" not in body
    ), body
    return body["content"]


def result_text(attempts, *, rejected):
    if rejected:
        panel, plain = attempts
        assert plain_text(plain) == panel["markdown"]["content"]
    else:
        (panel,) = attempts
    assert panel["msg_type"] == 2 and panel["keyboard"]["content"]["rows"], panel
    return panel["markdown"]["content"]


async def check_webhook_reloads(host, peer, dispatch, event):
    """平台或服务重载后，旧事件的延迟加入不能结算仍在进行的游戏。"""
    from data.plugins.astrbot_plugin_rg2.tools.revolver_game_tool import (
        RevolverGameTool,
    )

    ctx = host.star_context
    plugin = ctx.get_registered_star("astrbot_plugin_rg2").star_cls
    provider = "astrbot_plugin_qq_official_v2adapter"
    tool = RevolverGameTool(plugin)
    platform_id = event.get_platform_id()
    outbox = peer.calls["POST", MESSAGES]
    for seq, reload_service in ((3, False), (4, True)):
        assert (await tool.run(event, "join")).startswith("TRIGGER_QUEUED:")
        (trigger,) = plugin.ai_trigger_queue
        old = event.get_extra("qq_v2_ref")
        native = await ctx.service.require(
            f"astrhub/{provider}", "qq-native", timeout=0
        )
        assert (await native.get_status(old))["generation"] == old["generation"]
        if reload_service:
            ok, detail = await host.plugin_manager.reload(provider)
            assert ok, detail
        else:
            (saved,) = (
                p for p in ctx.get_config()["platform"] if p["id"] == platform_id
            )
            await host.platform_manager.reload(saved)
        adapter = ctx.get_platform_inst(platform_id)
        await asyncio.wait_for(adapter.ready.wait(), 5)
        assert adapter.identity.generation != old["generation"]
        current = await ctx.service.require(
            f"astrhub/{provider}", "qq-native", timeout=0
        )
        assert (current is not native) == reload_service

        before = len(outbox)
        await plugin._execute_ai_trigger(trigger)
        (denied,) = [reply async for reply in plugin.shoot(event)]
        assert "来源" in denied.get_plain_text()
        assert not plugin.ai_trigger_queue and not peer.calls["POST", MUTE]
        assert len(outbox) == before
        assert [game["shot_count"] for game in plugin.group_games.values()] == [0]
        command = group_command(f"status-{seq}", "/左轮 状态", ACTOR)
        event = await process(host, dispatch, seq, "GROUP_AT_MESSAGE_CREATE", command)
        ref = event.get_extra("qq_v2_ref")
        status = await current.get_status(ref)
        assert status["generation"] == adapter.identity.generation
        (reply,) = outbox[before:]
        assert reply["msg_id"] == command["id"] and "当前弹膛" in plain_text(reply)


def click_payload(click_id, member, button, panel_id):
    return {
        "id": click_id,
        "application_id": APP_ID,
        "type": 11,
        "scene": "group",
        "group_openid": GROUP,
        "group_member_openid": member,
        "data": {
            "type": 11,
            "resolved": {
                "button_id": button["id"],
                "button_data": button["action"]["data"],
                "message_id": panel_id,
            },
        },
    }


async def check_downed_clicks(host, peer, dispatch):
    """中弹后，同一张新面板只允许仍能行动的玩家推进游戏。"""
    outbox = peer.calls["POST", MESSAGES]
    mutes = peer.calls["POST", MUTE]
    plugin = host.star_context.get_registered_star("astrbot_plugin_rg2").star_cls

    async def click(card, action, actor, click_id, seq):
        panel_id, body = card
        (row,) = body["keyboard"]["content"]["rows"]
        (button,) = [b for b in row["buttons"] if b["id"] == action]
        payload = click_payload(click_id, actor, button, panel_id)
        peer.click_acks.add(("PUT", f"/interactions/{click_id}"))
        before = len(outbox)
        await process(host, dispatch, seq, "INTERACTION_CREATE", payload)
        (reply,) = outbox[before:]
        assert reply["event_id"] == f"gateway-{seq}"
        assert peer.calls["PUT", f"/interactions/{click_id}"] == [{"code": 0}]
        return peer.last_message_id, reply

    other = "other-player"
    opening = peer.last_message_id, outbox[-1]
    idle = await click(opening, "rg2:shoot", ACTOR, "hit", 3)
    assert_one_mute(peer)
    assert not plugin.group_games

    _, denied = await click(idle, "rg2:load", ACTOR, "down-start", 4)
    assert "哀嚎" in plain_text(denied) and not plugin.group_games and len(mutes) == 1
    playing = await click(idle, "rg2:load", other, "other-start", 5)
    (group,) = plugin.group_games
    timer = plugin.timeout_tasks[group]
    _, denied = await click(playing, "rg2:shoot", ACTOR, "down-shoot", 6)
    assert "哀嚎" in plain_text(denied) and len(mutes) == 1
    assert plugin.group_games[group]["shot_count"] == 0
    assert plugin.group_games[group]["chambers"] == [True]
    assert plugin.timeout_tasks[group] is timer

    await click(playing, "rg2:shoot", other, "other-shoot", 7)
    assert [body["members"][0]["member_openid"] for body in mutes] == [ACTOR, other]
    assert not plugin.group_games


async def exercise(host, peer, config, case):
    from astrbot.core.platform.button_interaction import (
        BUTTON_CALLBACK_PREFIX,
        decode_button_callback,
    )
    from data.plugins.astrbot_plugin_qq_official_v2adapter.v2.extensions.callbacks import (
        PortableButtonEvent,
    )

    installed = {
        star.name
        for star in host.star_context.get_all_stars()
        if not star.reserved and star.activated
    }
    assert installed == {
        "astrbot_plugin_rg2",
        "astrbot_plugin_qq_official_v2adapter",
    }, installed
    status_service = await host.star_context.service.require(
        "piexian/astrbot_plugin_rg2", "rg2-status", timeout=0
    )
    assert (await status_service.get_status())["qqoffice_available"] is False
    adapter = host.star_context.get_platform_inst(config["id"])
    key = adapter.identity.settings_key
    settings = adapter.owner.store
    policy = settings.get(key)
    assert not policy["applied"]["extensions"]["keyboard_enabled"]
    if case != "ws-reject-load":
        settings.apply_runtime_policy(
            key, policy["revision"], "test", {"management_writes": True}
        )
    if case == "webhook-text":
        dispatch = await webhook_ingress(host, adapter, config)
    else:
        dispatch = (await asyncio.wait_for(peer.connected, 5)).send_json
        assert bool(peer.identify_intents & (1 << 26)) == (case != "ws-no-interaction")

    outbox = peer.calls["POST", MESSAGES]
    peer.reject_keyboard = case == "ws-reject-load"
    command = group_command("load", "/装填", "starter-openid")
    opening = await process(host, dispatch, 2, "GROUP_AT_MESSAGE_CREATE", command)
    assert all(body.get("msg_id") == "load" for body in outbox), outbox
    assert not peer.calls["POST", MUTE]
    if case == "ws-downed":
        await check_downed_clicks(host, peer, dispatch)
        return
    if case in ("ws-no-interaction", "webhook-text"):
        (plain,) = outbox
        assert "1 弹膛" in plain_text(plain)
        if case == "webhook-text":
            await check_webhook_reloads(host, peer, dispatch, opening)
        else:
            status = group_command("status", "/左轮 状态", ACTOR)
            await process(host, dispatch, 3, "GROUP_AT_MESSAGE_CREATE", status)
            (reply,) = outbox[1:]
            assert reply["msg_id"] == "status" and "当前弹膛" in plain_text(reply)
        before = len(outbox)
        shot = group_command("shoot", "/开枪", ACTOR)
        await process(host, dispatch, 5, "GROUP_AT_MESSAGE_CREATE", shot)
        assert_one_mute(peer)
        replies = outbox[before:]
        assert len(replies) == 2, replies
        assert all(
            body.get("msg_id") == "shoot" and "event_id" not in body for body in replies
        )
        assert sum("禁言 30秒" in plain_text(body) for body in replies) == 1, replies
        return
    assert "1 弹膛" in result_text(outbox, rejected=peer.reject_keyboard)
    panel = outbox[0]
    (row,) = panel["keyboard"]["content"]["rows"]
    (shoot,) = [b for b in row["buttons"] if b["id"] == "rg2:shoot"]
    token = shoot["action"]["data"]
    assert shoot["action"]["type"] == 1 and token.startswith(BUTTON_CALLBACK_PREFIX)
    if case == "ws-reject-load":
        peer.reject_keyboard = False
        before = len(outbox)
        status = group_command("status", "/左轮 状态", ACTOR)
        await process(host, dispatch, 3, "GROUP_AT_MESSAGE_CREATE", status)
        (current,) = outbox[before:]
        (row,) = current["keyboard"]["content"]["rows"]
        (shot,) = [b for b in row["buttons"] if b["id"] == "rg2:shoot"]
        _, opening = decode_button_callback(token)
        _, after = decode_button_callback(shot["action"]["data"])
        assert after == opening and after["group_id"] == GROUP and after["turn"] == 0
        before = len(outbox)
        command = group_command("disabled", "/开枪", ACTOR)
        await process(host, dispatch, 4, "GROUP_AT_MESSAGE_CREATE", command)
        replies = outbox[before:]
        assert len(replies) == 2, replies
        assert all(body["msg_id"] == "disabled" for body in replies)
        texts = [plain_text(body) for body in replies]
        assert sum("没有启用群管理写入" in text for text in texts) == 1, texts
        assert not any("禁言 30秒" in text for text in texts)
        assert not peer.calls["POST", MUTE]
        return

    panel_id = peer.last_message_id
    peer.reject_keyboard = case == "ws-reject-reply"
    payload = click_payload("click", ACTOR, shoot, panel_id)
    click = await receive(host, dispatch, 3, "INTERACTION_CREATE", payload)
    clicks = [click]
    actors = {"gateway-3": ACTOR}
    if case == "ws-buttons":
        second = {**payload, "id": "second", "group_member_openid": "other-clicker"}
        clicks.append(await receive(host, dispatch, 4, "INTERACTION_CREATE", second))
        actors["gateway-4"] = second["group_member_openid"]
    await asyncio.gather(*(execute(host, event) for event in clicks))
    for event in clicks:
        assert isinstance(event, PortableButtonEvent) and event.button_admitted
        interaction = event.get_button_interaction()
        assert (interaction.action_id, interaction.callback_data) == (
            shoot["id"],
            token,
        )
        assert interaction.source_message_id == panel_id
        assert peer.calls["PUT", f"/interactions/{interaction.interaction_id}"] == [
            {"code": 0}
        ]
    replies = outbox[1:]
    assert "禁言 30秒" in result_text(replies, rejected=peer.reject_keyboard)
    winning_event = replies[0]["event_id"]
    assert all(
        body.get("event_id") == winning_event and "msg_id" not in body
        for body in replies
    )
    assert_one_mute(peer, actors[winning_event])


async def run(case):
    peer = QQPeer()
    limit_network_to(peer)

    from astrbot.core import LogBroker, astrbot_config, db_helper
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle

    config = {
        "id": "rg2-v2",
        "enable": True,
        "appid": APP_ID,
        "secret": secrets.token_hex(16),
        "type": "qq_official_v2_webhook"
        if case == "webhook-text"
        else "qq_official_v2",
        "webhook_uuid": str(uuid4()),
        "reply_markdown": case != "ws-buttons",
        "intent_interaction": case != "ws-no-interaction",
    }
    astrbot_config.update(platform=[config], disable_metrics=True, t2i=False)
    astrbot_config["provider_settings"]["enable"] = False
    astrbot_config["platform_settings"]["enable_id_white_list"] = False
    astrbot_config["platform_settings"]["segmented_reply"]["enable"] = False
    host = AstrBotCoreLifecycle(LogBroker(), db_helper)
    async with peer.server:
        with peer.redirect_qq():
            await host.initialize()
            try:
                await exercise(host, peer, config, case)
                writes = {
                    route
                    for route, bodies in peer.calls.items()
                    if route[0] != "GET" and bodies
                }
                assert (
                    writes <= {("POST", MESSAGES), ("POST", MUTE)} | peer.click_acks
                ), writes
                assert not peer.calls["GET", MUTE]
            finally:
                await host.stop()
                await db_helper.engine.dispose()


def limit_network_to(peer):
    def guard(event, args):
        if event == "socket.getaddrinfo":
            address = args[:2]
        elif event == "socket.connect" and isinstance(args[1], tuple):
            address = args[1]
        else:
            return
        if address != ("127.0.0.1", peer.server.port):
            raise OSError("V2 宿主回归只允许连接本地 QQ 对端")

    sys.addaudithook(guard)


if __name__ == "__main__":
    sys.path.insert(0, os.environ["ASTRBOT_ROOT"])
    asyncio.run(run(sys.argv[1]))
