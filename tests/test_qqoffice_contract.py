"""通过 AstrBot 插件管理器验证原生服务重载、事件失效和通知的机器人身份。"""

import asyncio

import pytest


def test_service_lifecycle(tmp_path):
    from tests.test_qq_host import run_host

    run_host(tmp_path, "services")


async def exercise_services(host, peer):
    from astrbot.api.star import ServiceUnavailableError
    from qq_host_case import EXPAND, MESSAGES, MUTE, RG2, GroupChat, button

    services = host.star_context.service
    rg2 = await services.require(RG2, "rg2-status", timeout=0)
    first = await rg2.get_status()
    metadata = next(
        star for star in host.star_context.get_all_stars() if star.plugin_id == RG2
    )
    assert first["instance_id"] and first["version"] == metadata.version
    assert first["qqoffice_available"] is True
    office = await services.require(EXPAND, "qq-office", timeout=0)
    chat = await GroupChat.connect(host, "qq_official")
    outbox = peer.calls[chat.appid, "POST", MESSAGES]
    restrictions = peer.calls[chat.appid, "POST", MUTE]
    await chat.command("/装填", 10)
    shoot = button(outbox[-1], "rg2:shoot")
    stale = await chat.click_event(shoot, 11)
    assert stale.get_extra("qqoffice_source")["kind"] == "event"

    manager = host.plugin_manager
    await manager.turn_off_plugin("astrbot_plugin_qqoffice_expand")
    with pytest.raises(ServiceUnavailableError):
        await office.get_status()
    assert (await rg2.get_status())["qqoffice_available"] is False
    await chat.command("/开枪", 12)
    assert "扩展" in outbox[-1]["content"] or "qqoffice_expand" in outbox[-1]["content"]
    await manager.turn_on_plugin("astrbot_plugin_qqoffice_expand")
    assert await rg2.get_status() == first
    before = len(outbox)
    await chat.run(stale)
    assert len(outbox) == before and not restrictions
    peer.fail_mute = True
    await chat.run(await chat.click_event(shoot, 13))
    assert "没有收到禁言确认" in outbox[-1]["markdown"]["content"]
    await chat.command("/装填", 14, "clicker")
    assert "哀嚎" in outbox[-1]["content"] and not outbox[-1].get("keyboard")
    assert len(restrictions) == 1 and len(peer.calls[chat.appid, "GET", MUTE]) == 1
    peer.fail_mute = False

    plugin = metadata.star_cls
    plugin.timeout = 1.5
    for seq, next_appid, fail in (
        (15, chat.appid, False),
        (16, chat.appid, True),
        (17, "271828", False),
    ):
        previous = chat.appid
        peer.fail_notice = fail
        await chat.command("/装填", seq)
        (timer,) = plugin.timeout_tasks.values()
        before = len(outbox)
        await host.platform_manager.terminate_platform("qq-test")
        chat = await GroupChat.connect(host, "qq_official", next_appid)
        await asyncio.wait_for(timer, 5)
        if next_appid == previous:
            (notice,) = outbox[before:]
            assert "游戏已自动结束" in notice["content"]
        else:
            assert len(outbox) == before
            assert not peer.calls[next_appid, "POST", MESSAGES]
        assert not plugin.group_games

    ok, error = await manager.reload("astrbot_plugin_rg2")
    assert ok, error
    with pytest.raises(ServiceUnavailableError):
        await rg2.get_status()
    new_rg2 = await services.require(RG2, "rg2-status", timeout=0)
    restored = await new_rg2.get_status()
    assert (
        restored["instance_id"] != first["instance_id"]
        and restored["qqoffice_available"] is True
    )
