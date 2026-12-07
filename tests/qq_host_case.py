"""由 test_qq_host 在临时宿主目录中运行，每次处理一条群指令和一次点击。"""

import asyncio
import json
import os
import secrets
import sys
import time
from collections import defaultdict
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
from botpy.http import BotHttp
from botpy.robot import Token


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
        ts = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Signature-Timestamp": ts,
            "X-Signature-Ed25519": _sign_qq_webhook_payload(adapter.secret, ts, body),
        }
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as peer:
            response = await peer.post(
                "/astrbot-qo-webhook/callback", content=body, headers=headers
            )
        assert response.status_code == 200 and response.json() == {"opcode": 12}

    return post


async def exercise(host, adapter_type):
    calls = defaultdict(list)

    async def local_qq(http, route, **kwargs):
        path = urlsplit(route.url).path
        requests = calls[route.method, path]
        requests.append(kwargs.get("json"))
        if path == "/users/@me":
            return {"id": "314159", "username": "offline"}
        if path == "/gateway/bot":
            return {"session_start_limit": {"max_concurrency": 1}}
        if path.endswith("/info"):
            return {"group_name": "测试群"}
        return {"id": f"out-{len(requests)}"}

    cfg = dict(
        id="qq-test",
        type=adapter_type,
        enable=True,
        appid="314159",
        secret=secrets.token_hex(16),
        enable_group_c2c=True,
        enable_guild_direct_message=False,
        unified_webhook_mode=True,
    )
    with patch.object(host.platform_manager, "_start_platform_task"):
        await host.platform_manager.load_platform(cfg)
    adapter = host.star_context.get_platform_inst(cfg["id"])
    provider = host.star_context.get_registered_star(
        "astrbot_plugin_qqoffice_expand"
    ).star_cls
    sdk = provider.get_service(api_version=1)
    assert sdk.get_status()["ready"]

    async def process(kind, data, seq):
        await dispatch(
            {"op": 0, "s": seq, "t": kind, "id": f"gateway-{seq}", "d": data}
        )
        event = await asyncio.wait_for(host.event_queue.get(), 5)
        config_id = host.astrbot_config_mgr.get_conf_info(event.unified_msg_origin)[
            "id"
        ]
        await asyncio.wait_for(
            host.pipeline_scheduler_mapping[config_id].execute(event), 10
        )

    with patch.object(BotHttp, "request", local_qq):
        dispatch = await make_ingress(adapter, host.event_queue)
        outbox = calls["POST", "/v2/groups/group/messages"]
        await process(
            "GROUP_AT_MESSAGE_CREATE",
            {
                "id": "command",
                "group_openid": "group",
                "content": "/装填",
                "author": {"member_openid": "starter", "member_role": "member"},
            },
            1,
        )
        (panel,) = outbox
        assert panel["msg_id"] == "command"
        (row,) = panel["keyboard"]["content"]["rows"]
        (shoot,) = [button for button in row["buttons"] if button["id"] == "rg2:shoot"]
        token = shoot["action"]["data"]
        assert token.startswith("astrbot:")

        group_api = type(sdk.instance(cfg["id"]).group)
        with patch.object(
            group_api, "mute_member", autospec=True, side_effect=group_api.mute_member
        ) as mute:
            await process(
                "INTERACTION_CREATE",
                {
                    "id": "click",
                    "application_id": cfg["appid"],
                    "scene": "group",
                    "type": 11,
                    "group_openid": "group",
                    "group_member_openid": "clicker",
                    "data": {
                        "type": 11,
                        "resolved": {"button_id": shoot["id"], "button_data": token},
                    },
                },
                2,
            )
        mute.assert_awaited_once()
        assert mute.await_args.args[1:3] == ("group", "clicker")
        assert calls["PUT", "/interactions/click"] == [{"code": 0}]
        (restriction,) = calls["POST", "/v2/groups/group/restrict_chat_setting"]
        (member,) = restriction["members"]
        assert member["member_openid"] == "clicker" and member["op"] == "add"
        _, reply = outbox
        assert reply["event_id"] == "gateway-2" and not reply.get("msg_id")
        assert "禁言" in reply["markdown"]["content"]


async def run(adapter_type):
    from astrbot.core import LogBroker, astrbot_config, db_helper
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle

    astrbot_config.update(disable_metrics=True, t2i=False)
    astrbot_config["provider_settings"]["enable"] = False
    astrbot_config["platform_settings"]["enable_id_white_list"] = False
    astrbot_config["platform_settings"]["segmented_reply"]["enable"] = False
    host = AstrBotCoreLifecycle(LogBroker(), db_helper)
    with patch(
        "astrbot.core.core_lifecycle.update_llm_metadata", new_callable=AsyncMock
    ):
        await host.initialize()
    try:
        await exercise(host, adapter_type)
    finally:
        await host.stop()
        await db_helper.engine.dispose()


def deny_network(event, args):
    if event == "socket.getaddrinfo" or (
        event == "socket.connect" and isinstance(args[1], tuple)
    ):
        raise OSError("QQ 宿主回归禁止外部网络连接")


if __name__ == "__main__":
    sys.addaudithook(deny_network)
    sys.path.insert(0, os.environ["ASTRBOT_ROOT"])
    asyncio.run(run(sys.argv[1]))
