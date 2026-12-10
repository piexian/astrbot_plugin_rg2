"""通过 OneBot 反向 WebSocket 验证未安装 QQ 扩展时的群指令。"""

import asyncio
import time
from contextlib import suppress
from unittest.mock import patch


async def exercise_napcat(host):
    services = host.star_context.service
    status = await services.require(
        "piexian/astrbot_plugin_rg2", "rg2-status", timeout=0
    )
    assert (await status.get_status())["qqoffice_available"] is False
    assert all(
        star.name != "astrbot_plugin_qqoffice_expand"
        for star in host.star_context.get_all_stars()
    )

    cfg = dict(
        id="onebot-test",
        type="aiocqhttp",
        enable=True,
        ws_reverse_host="127.0.0.1",
        ws_reverse_port=0,
    )
    with patch.object(host.platform_manager, "_start_platform_task"):
        await host.platform_manager.load_platform(cfg)
    adapter = host.star_context.get_platform_inst(cfg["id"])
    headers = {"X-Client-Role": "Universal", "X-Self-ID": "4321"}
    actions = []
    client = adapter.bot.server_app.test_client()
    async with client.websocket("/ws", headers=headers) as ws:

        async def answer_actions():
            while True:
                action = await ws.receive_json()
                name = action["action"]
                params = action["params"]
                actions.append((name, params))
                if name == "get_group_member_info":
                    data = {"user_id": params["user_id"], "role": "member"}
                elif name == "send_group_msg":
                    data = {"message_id": len(actions)}
                elif name == "set_group_ban":
                    data = None
                else:
                    raise AssertionError(f"意外的 OneBot 调用：{action}")
                await ws.send_json(
                    {"status": "ok", "retcode": 0, "data": data, "echo": action["echo"]}
                )

        peer = asyncio.create_task(answer_actions())
        try:
            for seq, command in enumerate(
                ("/装填 1", "/装填", "/左轮 状态", "/开枪"), 1
            ):
                await ws.send_json(
                    {
                        "time": int(time.time()),
                        "post_type": "message",
                        "message_type": "group",
                        "sub_type": "normal",
                        "self_id": 4321,
                        "user_id": 456,
                        "group_id": 123,
                        "message_id": seq,
                        "raw_message": command,
                        "sender": {
                            "user_id": 456,
                            "nickname": "测试玩家",
                            "role": "member",
                        },
                        "message": [{"type": "text", "data": {"text": command}}],
                    }
                )
                event = await asyncio.wait_for(host.event_queue.get(), 5)
                config_id = host.astrbot_config_mgr.get_conf_info(
                    event.unified_msg_origin
                )["id"]
                await asyncio.wait_for(
                    host.pipeline_scheduler_mapping[config_id].execute(event), 8
                )
        finally:
            peer.cancel()
            with suppress(asyncio.CancelledError):
                await peer
    (ban,) = [params for name, params in actions if name == "set_group_ban"]
    assert ban["group_id"] == 123 and ban["user_id"] == 456 and ban["duration"] > 0
    texts = [
        part["data"]["text"]
        for name, params in actions
        if name == "send_group_msg"
        for part in params["message"]
        if part["type"] == "text"
    ]
    assert any("管理" in text for text in texts) and any(
        "弹膛" in text for text in texts
    )
    assert any("禁言" in text for text in texts)
