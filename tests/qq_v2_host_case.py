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
        self.reject_keyboard = False
        self.last_message_id = None
        self.connected = asyncio.get_running_loop().create_future()
        app = web.Application()
        app.router.add_get("/ws", self.gateway)
        app.router.add_route("*", "/{path:.*}", self.openapi)
        self.server = TestServer(app, host="127.0.0.1")

    async def gateway(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 60000}})
        assert (await ws.receive_json())["op"] == 2
        ready = {"session_id": "local", "user": {"id": APP_ID}}
        await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": ready})
        self.connected.set_result(ws)
        async for msg in ws:
            if msg.json()["op"] == 1:
                await ws.send_json({"op": 11})
        return ws

    async def openapi(self, request):
        route = request.method, request.path
        if route == ("POST", "/app/getAppAccessToken"):
            return web.json_response(
                {"access_token": "local-token", "expires_in": 3600}
            )
        assert request.headers["Authorization"] == "QQBot local-token"
        assert request.headers["X-Union-Appid"] == APP_ID
        body = await request.json() if request.can_read_body else None
        calls = self.calls[route]
        calls.append(body)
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
        if route in (("PUT", "/interactions/click"), ("POST", MUTE)):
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


async def process(host, dispatch, seq, kind, data):
    data["timestamp"] = datetime.now(UTC).isoformat()
    await dispatch({"op": 0, "s": seq, "id": f"gateway-{seq}", "t": kind, "d": data})
    event = await asyncio.wait_for(host.event_queue.get(), 5)
    assert event.get_group_id() == GROUP
    config_id = host.astrbot_config_mgr.get_conf_info(event.unified_msg_origin)["id"]
    await asyncio.wait_for(
        host.pipeline_scheduler_mapping[config_id].execute(event), 10
    )
    return event


def group_command(message_id, text, member):
    return {
        "id": message_id,
        "group_openid": GROUP,
        "content": text,
        "author": {"member_openid": member, "member_role": "member"},
    }


def assert_one_mute(peer, before):
    (restriction,) = peer.calls["POST", MUTE]
    (member,) = restriction["members"]
    assert (member["op"], member["member_openid"]) == ("add", ACTOR)
    expiry = datetime.fromisoformat(member["mute_expire_at"]).timestamp()
    assert before + 29 <= expiry <= time.time() + 30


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

    outbox = peer.calls["POST", MESSAGES]
    peer.reject_keyboard = case == "ws-reject-load"
    command = group_command("load", "/装填", "starter-openid")
    await process(host, dispatch, 2, "GROUP_AT_MESSAGE_CREATE", command)
    assert all(body.get("msg_id") == "load" for body in outbox), outbox
    assert not peer.calls["POST", MUTE]
    if case == "webhook-text":
        (plain,) = outbox
        assert "1 弹膛" in plain_text(plain)
        before = time.time()
        shot = group_command("shoot", "/开枪", ACTOR)
        await process(host, dispatch, 3, "GROUP_AT_MESSAGE_CREATE", shot)
        assert_one_mute(peer, before)
        replies = outbox[1:]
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
        return

    panel_id = peer.last_message_id
    peer.reject_keyboard = case == "ws-reject-reply"
    before = time.time()
    resolved = {"button_id": shoot["id"], "button_data": token, "message_id": panel_id}
    payload = {
        "id": "click",
        "application_id": APP_ID,
        "type": 11,
        "scene": "group",
        "group_openid": GROUP,
        "group_member_openid": ACTOR,
        "data": {"type": 11, "resolved": resolved},
    }
    click = await process(host, dispatch, 3, "INTERACTION_CREATE", payload)
    assert isinstance(click, PortableButtonEvent) and click.button_admitted
    interaction = click.get_button_interaction()
    assert (interaction.action_id, interaction.callback_data) == (shoot["id"], token)
    assert interaction.source_message_id == panel_id
    assert peer.calls["PUT", "/interactions/click"] == [{"code": 0}]
    assert_one_mute(peer, before)
    replies = outbox[1:]
    assert all(
        body.get("event_id") == "gateway-3" and "msg_id" not in body for body in replies
    ), replies
    assert "禁言 30秒" in result_text(replies, rejected=peer.reject_keyboard)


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
