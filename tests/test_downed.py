"""验证倒地期限、禁言结算和延迟游戏操作。"""

import asyncio
from datetime import datetime
from time import time
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_rg2.tools.revolver_game_tool import RevolverGameTool
from tests.qqoffice_fake import make_native_plugin


@pytest.fixture
async def game(tmp_path, monkeypatch):
    plugin, office = make_native_plugin(
        tmp_path, monkeypatch, platform="qq_official_webhook"
    )
    plugin.chamber_count = plugin.fixed_bullet_count = 1
    plugin.min_ban = plugin.max_ban = 30
    plugin.ai_trigger_delay = 0
    try:
        yield plugin, office
    finally:
        await plugin.terminate()


async def text(handler, event):
    return "\n".join([reply.get_plain_text() async for reply in handler(event)])


async def test_pending_mute_still_blocks_after_its_deadline(game, monkeypatch):
    plugin, office = game
    route = office.routes["qq_official"]
    now = time()
    monkeypatch.setattr("astrbot_plugin_rg2.core.downed.time", lambda: now)
    entered, finish = asyncio.Event(), asyncio.Event()
    original = office.group.mute_member

    async def wait_for_receipt(*args):
        entered.set()
        await finish.wait()
        return await original(*args)

    mute = AsyncMock(side_effect=wait_for_receipt)
    monkeypatch.setattr(office.group, "mute_member", mute)
    await text(plugin.load_bullets, route.event(member="B"))
    hit = asyncio.create_task(text(plugin.shoot, route.event(member="A")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        now += 31
        assert "哀嚎" in await text(plugin.load_bullets, route.event(member="A"))
        assert "弹膛" in await text(plugin.load_bullets, route.event(member="B"))
        assert "哀嚎" in await text(plugin.shoot, route.event(member="A"))
        assert next(iter(plugin.group_games.values()))["shot_count"] == 0
        mute.assert_awaited_once()
    finally:
        finish.set()
        await hit
    assert "禁言" in await text(plugin.shoot, route.event(member="A"))
    assert mute.await_count == 2


async def test_misfire_survives_reload_without_extending_the_original_deadline(
    game, tmp_path, monkeypatch
):
    plugin, office = game
    route = office.routes["qq_official"]
    now = time()
    monkeypatch.setattr("astrbot_plugin_rg2.core.downed.time", lambda: now)
    plugin.group_misfire["G"] = True
    plugin.misfire_prob = 1
    assert "免疫" in await text(plugin.on_group_message, route.event(role="admin"))
    assert not office.calls
    assert "禁言" in await text(plugin.on_group_message, route.event())
    (mute,) = office.calls
    expiry = datetime.fromisoformat(mute["expire_at"]).timestamp()
    assert not await text(plugin.on_group_message, route.event())
    assert "哀嚎" in await text(plugin.load_bullets, route.event())
    assert office.calls == [mute]

    await plugin.terminate()
    restarted, again = make_native_plugin(
        tmp_path, monkeypatch, platform="qq_official_webhook"
    )
    actor = again.routes["qq_official"].event
    try:
        now = expiry - 0.01
        assert "哀嚎" in await text(restarted.load_bullets, actor())
        assert "弹膛" in await text(
            restarted.load_bullets, actor(group="another-group")
        )
        now = expiry
        assert "弹膛" in await text(restarted.load_bullets, actor())
        assert not again.calls
    finally:
        await restarted.terminate()


@pytest.mark.parametrize("action", ["start", "join"])
async def test_downed_ai_request_only_laments_after_its_own_reply(
    game, monkeypatch, action
):
    plugin, office = game
    route = office.routes["qq_official"]
    now = time()
    monkeypatch.setattr("astrbot_plugin_rg2.core.downed.time", lambda: now)
    await text(plugin.load_bullets, route.event(member="B"))
    await text(plugin.shoot, route.event(member="A"))
    if action == "join":
        await text(plugin.load_bullets, route.event(member="B"))
    request = route.event(member="A")
    assert (await RevolverGameTool(plugin).run(request, action)).startswith(
        "TRIGGER_QUEUED:"
    )
    await plugin._on_message_sent(route.event(member="A"))
    assert [c["kind"] for c in office.calls] == ["group.mute_member"]
    now += 31
    await asyncio.gather(
        plugin._on_message_sent(request), plugin._on_message_sent(request)
    )
    assert [c["kind"] for c in office.calls] == ["group.mute_member", "group.send"]
    assert "哀嚎" in office.calls[-1]["content"]
    assert [g["shot_count"] for g in plugin.group_games.values()] == (
        [0] if action == "join" else []
    )
    assert not plugin.ai_trigger_queue
