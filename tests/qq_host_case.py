"""在隔离宿主和回环 QQ HTTP 服务之间验证群指令、按钮和禁言。"""

import asyncio
import json
import os
import secrets
import sys
import time
from collections import defaultdict
from unittest.mock import AsyncMock, patch

import httpx
from aiohttp import web
from aiohttp.test_utils import TestServer
from botpy.http import Route
from botpy.robot import Token

RG2 = "piexian/astrbot_plugin_rg2"
EXPAND = "piexian/astrbot_plugin_qqoffice_expand"
MESSAGES = "/v2/groups/group/messages"
MUTE = "/v2/groups/group/restrict_chat_setting"


class QQPeer:
    def __init__(self):
        self.calls = defaultdict(list)
        self.reject_keyboards = False
        self.fail_mute = False
        self.fail_notice = False
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.receive)
        self.server = TestServer(app, host="127.0.0.1")

    async def receive(self, request):
        assert request.headers["Authorization"] == "QQBot offline"
        appid = request.headers["X-Union-Appid"]
        body = await request.json() if request.can_read_body else None
        calls = self.calls[appid, request.method, request.path]
        calls.append(body)
        status = 200
        if request.path == "/users/@me":
            result = {"id": appid, "username": "测试机器人"}
        elif request.path == "/gateway/bot":
            result = {"session_start_limit": {"max_concurrency": 1}}
        elif request.path == MESSAGES:
            if self.reject_keyboards and body.get("keyboard"):
                status, result = (
                    403,
                    {"code": 304037, "message": "没有发消息按钮组件的权限"},
                )
            elif self.fail_notice and "游戏已自动结束" in body.get("content", ""):
                status, result = 502, {"message": "Bad Gateway"}
            else:
                result = {"id": f"out-{len(calls)}"}
        elif request.path == MUTE and self.fail_mute:
            status, result = 502, {"message": "Bad Gateway"}
        elif request.path == MUTE or request.path.startswith("/interactions/"):
            result = {}
        elif request.path.endswith("/info"):
            result = {"group_name": "测试群"}
        else:
            raise web.HTTPNotFound(text=request.path)
        return web.Response(
            body=json.dumps(result).encode(),
            status=status,
            content_type="application/json",
        )


async def make_ingress(adapter, queue):
    from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
        ManagedBotWebSocket,
    )
    from astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_server import (
        QQOfficialWebhook,
        _sign_qq_webhook_payload,
    )

    client = adapter.get_client()
    if adapter.meta().name == "qq_official":
        token = Token(adapter.appid, adapter.secret)
        token.access_token, token.expires_in = "offline", time.time() + 300
        await client._bot_login(token)
        gateway = ManagedBotWebSocket({}, client._connection, client)

        async def dispatch(frame):
            await gateway.on_message(None, json.dumps(frame))

        return dispatch

    helper = QQOfficialWebhook(adapter.config, queue, client)
    adapter.webhook_helper = helper
    helper.token.access_token, helper.token.expires_in = "offline", time.time() + 300
    await helper.initialize()
    transport = httpx.ASGITransport(app=helper.server.app)

    async def post(frame):
        body = json.dumps(frame).encode()
        stamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Signature-Timestamp": stamp,
            "X-Signature-Ed25519": _sign_qq_webhook_payload(
                adapter.secret, stamp, body
            ),
        }
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as peer:
            response = await peer.post(
                "/astrbot-qo-webhook/callback", content=body, headers=headers
            )
        assert response.status_code == 200 and response.json() == {"opcode": 12}

    return post


class GroupChat:
    def __init__(self, host, appid, dispatch):
        self.host = host
        self.appid = appid
        self.dispatch = dispatch

    @classmethod
    async def connect(cls, host, adapter_type, appid="314159"):
        cfg = dict(
            id="qq-test",
            type=adapter_type,
            enable=True,
            appid=appid,
            secret=secrets.token_hex(16),
            enable_group_c2c=True,
            enable_guild_direct_message=False,
            unified_webhook_mode=True,
        )
        with patch.object(host.platform_manager, "_start_platform_task"):
            await host.platform_manager.load_platform(cfg)
        adapter = host.star_context.get_platform_inst(cfg["id"])
        return cls(host, appid, await make_ingress(adapter, host.event_queue))

    async def receive(self, kind, data, seq):
        await self.dispatch(
            {"op": 0, "s": seq, "t": kind, "id": f"gateway-{seq}", "d": data}
        )
        return await asyncio.wait_for(self.host.event_queue.get(), 5)

    async def run(self, event):
        config_id = self.host.astrbot_config_mgr.get_conf_info(
            event.unified_msg_origin
        )["id"]
        await asyncio.wait_for(
            self.host.pipeline_scheduler_mapping[config_id].execute(event), 10
        )

    async def command(self, text, seq, member="starter"):
        event = await self.receive(
            "GROUP_AT_MESSAGE_CREATE",
            {
                "id": f"command-{seq}",
                "group_openid": "group",
                "content": text,
                "author": {"member_openid": member, "member_role": "member"},
            },
            seq,
        )
        await self.run(event)
        return event

    async def click_event(self, token, seq, member="clicker"):
        return await self.receive(
            "INTERACTION_CREATE",
            {
                "id": f"click-{seq}",
                "application_id": self.appid,
                "scene": "group",
                "type": 11,
                "group_openid": "group",
                "group_member_openid": member,
                "data": {
                    "type": 11,
                    "resolved": {"button_id": "rg2:shoot", "button_data": token},
                },
            },
            seq,
        )


def button(message, action):
    (row,) = message["keyboard"]["content"]["rows"]
    return next(b["action"]["data"] for b in row["buttons"] if b["id"] == action)


async def exercise(host, peer, adapter_type):
    from astrbot.core.platform.button_interaction import encode_button_callback

    chat = await GroupChat.connect(host, adapter_type)
    outbox = peer.calls[chat.appid, "POST", MESSAGES]
    restrictions = peer.calls[chat.appid, "POST", MUTE]
    await chat.command("/装填", 1)
    (loaded,) = outbox
    assert loaded.get("msg_id") == "command-1", loaded
    if adapter_type == "qq_official_webhook":
        assert "弹膛" in loaded["content"], loaded
        plugin = next(
            star.star_cls
            for star in host.star_context.get_all_stars()
            if star.plugin_id == RG2
        )
        (active_group,) = plugin.group_games
        token = encode_button_callback(
            "rg2:shoot", {**plugin._panel_data(active_group), "turn": 0}
        )
        actor = "clicker"
        await chat.run(await chat.click_event(token, 2))
        assert not restrictions and len(outbox) == 1
        await chat.command("/开枪", 3, "clicker")
        assert any(
            msg.get("msg_id") == "command-3" and "禁言" in msg["content"]
            for msg in outbox
        )
        assert all(msg["msg_type"] == 0 and not msg.get("keyboard") for msg in outbox)
    else:
        assert loaded.get("keyboard"), loaded
        token = button(loaded, "rg2:shoot")
        assert token.startswith("astrbot:")
        first = await chat.click_event(token, 2)
        duplicate = await chat.click_event(token, 3, "other-player")
        await asyncio.gather(chat.run(first), chat.run(duplicate))
        _, reply = outbox
        assert reply["event_id"] in ("gateway-2", "gateway-3") and not reply.get(
            "msg_id"
        )
        actor = "clicker" if reply["event_id"] == "gateway-2" else "other-player"
        assert "禁言" in reply["markdown"]["content"] and reply["keyboard"]
        peer.reject_keyboards = True
        await chat.command("/装填", 4)
        rejected, plain = outbox[2:-1], outbox[-1]
        assert rejected and all(msg.get("keyboard") for msg in rejected)
        assert plain["content"] == rejected[0]["markdown"]["content"]
        assert plain["msg_id"] == "command-4" and plain["msg_type"] == 0
        assert not plain.get("keyboard") and not plain.get("markdown")
    (restriction,) = restrictions
    (member,) = restriction["members"]
    assert member["member_openid"] == actor and member["op"] == "add"
    assert peer.calls[chat.appid, "PUT", "/interactions/click-2"] == [{"code": 0}]


async def run(case):
    from astrbot.core import LogBroker, astrbot_config, db_helper
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle

    peer = QQPeer()
    astrbot_config.update(disable_metrics=True, t2i=False)
    astrbot_config["provider_settings"]["enable"] = False
    astrbot_config["platform_settings"]["enable_id_white_list"] = False
    astrbot_config["platform_settings"]["segmented_reply"]["enable"] = False
    async with peer.server:
        address = ("127.0.0.1", peer.server.port)

        def deny_external(event, args):
            if event == "socket.getaddrinfo" and args[:2] != address:
                raise OSError("宿主回归只允许访问本地 QQ 对端")
            if (
                event == "socket.connect"
                and isinstance(args[1], tuple)
                and args[1] != address
            ):
                raise OSError("宿主回归只允许连接本地 QQ 对端")

        sys.addaudithook(deny_external)
        with (
            patch.object(Route, "DOMAIN", f"127.0.0.1:{peer.server.port}"),
            patch.object(Route, "SCHEME", "http"),
            patch(
                "astrbot.core.core_lifecycle.update_llm_metadata",
                new_callable=AsyncMock,
            ),
        ):
            host = AstrBotCoreLifecycle(LogBroker(), db_helper)
            await host.initialize()
            try:
                if case == "services":
                    from test_qqoffice_contract import exercise_services

                    await exercise_services(host, peer)
                elif case == "napcat":
                    from napcat_host_case import exercise_napcat

                    await exercise_napcat(host)
                else:
                    await exercise(host, peer, case)
            finally:
                await host.stop()
                await db_helper.engine.dispose()


if __name__ == "__main__":
    sys.path.insert(0, os.environ["ASTRBOT_ROOT"])
    asyncio.run(run(sys.argv[1]))
