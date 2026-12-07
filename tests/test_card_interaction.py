"""原生面板、回合与来源隔离回归。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.api.message_components import ActionRow, Button, Plain

from astrbot_plugin_rg2.main import QQOFFICE_PLUGIN
from tests.qqoffice_fake import FakeGroupAPI, make_bound_plugin, native_event


@pytest.fixture
async def game(tmp_path, monkeypatch):
    plugin, service = make_bound_plugin(tmp_path, monkeypatch)
    plugin.fixed_bullet_count = 1
    monkeypatch.setattr(
        plugin, "_create_chambers", lambda n: [False, True] + [False] * 4
    )
    try:
        yield plugin, service
    finally:
        await plugin.terminate()


def message(service, button=None, *, pid="A", **kwargs):
    route = service.routes[pid]
    return native_event(route.client, pid, button=button, appid=route.appid, **kwargs)


async def results(handler, event):
    return [result async for result in handler(event)]


def sent_chain(event):
    event.send.assert_awaited_once()
    return event.send.await_args.args[0].chain


def panel(event):
    plain, row = sent_chain(event)
    assert event.is_stopped() and isinstance(plain, Plain) and plain.text
    assert isinstance(row, ActionRow) and row.action_timeout > 0
    assert all(
        isinstance(button.action, Button.CallbackAction) for button in row.buttons
    )
    return {button.id: button for button in row.buttons}


async def command_panel(handler, service, **kwargs):
    event = message(service, **kwargs)
    assert await results(handler, event) == []
    return panel(event)


@pytest.mark.parametrize("platform", ["qq_official", "qq_official_webhook"])
async def test_command_and_each_click_send_one_fresh_panel(game, platform):
    plugin, service = game
    idle = await command_panel(plugin.game_status, service, platform=platform)
    assert set(idle) == {"rg2:load"}
    load = message(service, idle["rg2:load"], platform=platform)
    await plugin.button_load(load)
    running = panel(load)
    assert set(running) == {"rg2:shoot", "rg2:status"}
    status = message(service, running["rg2:status"], platform=platform)
    await plugin.button_status(status)
    assert panel(status)["rg2:shoot"] is not running["rg2:shoot"]
    first = message(service, running["rg2:shoot"], platform=platform)
    await plugin.button_shoot(first)
    next_turn = panel(first)["rg2:shoot"]
    second = message(service, next_turn, platform=platform, member="other-player")
    await plugin.button_shoot(second)
    assert set(panel(second)) == {"rg2:load"}
    assert not plugin.group_games
    assert [
        (c["kind"], c["appid"], c["target"], c["member_openid"]) for c in service.calls
    ] == [("group.mute_member", "APP-1", "G", "other-player")]


async def test_old_idle_and_previous_game_buttons_cannot_restart_or_shoot(game):
    plugin, service = game
    begin = (await command_panel(plugin.game_status, service))["rg2:load"]
    running = await command_panel(plugin.load_bullets, service)
    duplicate = message(service, begin)
    await plugin.button_load(duplicate)
    duplicate.send.assert_not_awaited()
    assert next(iter(plugin.group_games.values()))["shot_count"] == 0

    for _ in range(2):
        assert await results(plugin.shoot, message(service))
    assert not plugin.group_games
    await plugin.button_load(duplicate)
    duplicate.send.assert_not_awaited()
    assert not plugin.group_games
    await command_panel(plugin.load_bullets, service)
    for handler, old in (
        (plugin.button_shoot, running["rg2:shoot"]),
        (plugin.button_status, running["rg2:status"]),
    ):
        click = message(service, old)
        await handler(click)
        click.send.assert_not_awaited()
    assert next(iter(plugin.group_games.values()))["shot_count"] == 0


async def test_same_group_on_two_instances_has_independent_games(game):
    plugin, service = game
    service.add_route("B", "APP-1")
    idle = (await command_panel(plugin.game_status, service))["rg2:load"]
    for kwargs in ({"group": "other"}, {"pid": "B"}):
        wrong = message(service, idle, **kwargs)
        await plugin.button_load(wrong)
        wrong.send.assert_not_awaited()
    assert not plugin.group_games
    a = await command_panel(plugin.load_bullets, service)
    b = await command_panel(plugin.load_bullets, service, pid="B")
    await plugin.button_shoot(message(service, a["rg2:shoot"]))
    status = message(service, b["rg2:status"], pid="B")
    await plugin.button_status(status)
    assert "第1膛" in sent_chain(status)[0].text
    assert len(plugin.group_games) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        "member",
        "raw_member",
        "raw_group",
        "appid",
        "stale_client",
        "no_client",
        "payload",
    ],
)
async def test_untrusted_native_click_does_nothing(game, invalid):
    plugin, service = game
    start = (await command_panel(plugin.game_status, service))["rg2:load"]
    click = message(service, start)
    if invalid == "member":
        click.message_obj.sender.user_id = ""
    elif invalid == "raw_member":
        click.message_obj.raw_message.group_member_openid = "other"
    elif invalid == "raw_group":
        click.message_obj.raw_message.group_openid = "other"
    elif invalid == "appid":
        click.message_obj.raw_message.application_id = "other"
    elif invalid == "stale_client":
        service.routes["A"].reload()
    elif invalid == "no_client":
        click.bot = None
    else:
        click.get_button_interaction().data = "unrelated"
    await plugin.button_load(click)
    click.send.assert_not_awaited()
    assert not plugin.group_games and not service.calls


async def test_concurrent_click_consumes_turn_before_mute_returns(game, monkeypatch):
    plugin, service = game
    monkeypatch.setattr(
        plugin, "_create_chambers", lambda n: [True, True] + [False] * 4
    )
    entered, release = asyncio.Event(), asyncio.Event()
    mute = FakeGroupAPI.mute_member

    async def slow_mute(api, *args):
        entered.set()
        await release.wait()
        await mute(api, *args)

    monkeypatch.setattr(FakeGroupAPI, "mute_member", slow_mute)
    shoot = (await command_panel(plugin.load_bullets, service))["rg2:shoot"]
    first, duplicate = message(service, shoot), message(service, shoot, member="second")
    task = asyncio.create_task(plugin.button_shoot(first))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await plugin.button_shoot(duplicate)
        duplicate.send.assert_not_awaited()
        assert next(iter(plugin.group_games.values()))["shot_count"] == 1
    finally:
        release.set()
        await task
    assert set(panel(first)) == {"rg2:shoot", "rg2:status"}
    assert [c["member_openid"] for c in service.calls] == ["U"]


async def test_disabling_buttons_blocks_issued_mutations_but_keeps_text_commands(game):
    plugin, service = game
    start = (await command_panel(plugin.game_status, service))["rg2:load"]
    plugin.config["qq_card_enabled"] = False
    click = message(service, start)
    await plugin.button_load(click)
    assert "已关闭" in sent_chain(click)[0].text and not plugin.group_games
    load = message(service)
    (loaded,) = await results(plugin.load_bullets, load)
    assert isinstance(loaded.chain[0], Plain)
    load.send.assert_not_awaited()

    plugin.config["qq_card_enabled"] = True
    running = await command_panel(plugin.game_status, service)
    plugin.config["qq_card_enabled"] = False
    for handler, button, text in (
        (plugin.button_shoot, "rg2:shoot", "已关闭"),
        (plugin.button_status, "rg2:status", "第1膛"),
    ):
        click = message(service, running[button])
        await handler(click)
        (plain,) = sent_chain(click)
        assert isinstance(plain, Plain) and text in plain.text
    assert await results(plugin.shoot, message(service))
    (status,) = await results(plugin.game_status, message(service))
    assert "第2膛" in status.chain[0].text


@pytest.mark.parametrize("scene", ["guild", "c2c"])
async def test_non_group_qq_never_plays_or_mutes(game, scene):
    plugin, service = game
    plugin.group_misfire["G"] = True
    plugin.misfire_prob = 1
    event = message(service, scene=scene)
    for handler in (
        plugin.load_bullets,
        plugin.shoot,
        plugin.game_status,
        plugin.enable_misfire,
        plugin.disable_misfire,
    ):
        (denied,) = await results(handler, event)
        assert "仅限群聊" in denied.chain[0].text
    assert await results(plugin.on_group_message, event) == []
    assert await plugin._ban_user(event, "U", is_bannable=True) == 0
    await plugin.ai_start_game(event)
    idle = (await command_panel(plugin.game_status, service))["rg2:load"]
    await plugin.button_load(message(service, idle, scene=scene))
    event.send.assert_not_awaited()
    assert not plugin.group_games and not service.calls


@pytest.mark.parametrize(
    ("state", "reason"),
    [("missing", "未发现"), ("disabled", "已被禁用"), ("unready", "尚未就绪")],
)
async def test_dependency_notice_uses_only_the_current_native_click(
    game, state, reason
):
    plugin, service = game
    old_round = (await command_panel(plugin.load_bullets, service))["rg2:shoot"]
    for _ in range(2):
        await results(plugin.shoot, message(service))
    calls_before = list(service.calls)
    running = await command_panel(plugin.load_bullets, service)
    button = running["rg2:shoot"]
    old_client = message(service, button)
    service.routes["A"].reload()
    service.add_route("B", "APP-1")
    if state == "missing":
        plugin.context.registry.clear()
    elif state == "disabled":
        plugin.context.registry[QQOFFICE_PLUGIN].activated = False
    else:
        service.state = "initializing"
    click = message(service, button)
    await plugin.button_shoot(click)
    (notice,) = sent_chain(click)
    assert isinstance(notice, Plain) and reason in notice.text
    for wrong in (
        old_client,
        message(service, old_round),
        message(service, button, pid="B"),
        message(service, button, group="elsewhere"),
    ):
        await plugin.button_shoot(wrong)
        wrong.send.assert_not_awaited()
    assert next(iter(plugin.group_games.values()))["shot_count"] == 0
    assert service.calls == calls_before


@pytest.mark.parametrize("entry", ["load", "status", "button", "ai"])
async def test_uncertain_native_send_is_not_repeated(game, entry):
    plugin, service = game
    event = message(service)
    if entry == "button":
        shoot = (await command_panel(plugin.load_bullets, service))["rg2:shoot"]
        event = message(service, shoot)
    event.send.side_effect = TimeoutError("delivery unknown")
    if entry == "ai":
        await plugin.ai_start_game(event)
    elif entry == "button":
        await plugin.button_shoot(event)
    else:
        handler = plugin.load_bullets if entry == "load" else plugin.game_status
        assert await results(handler, event) == []
    assert isinstance(sent_chain(event)[1], ActionRow) and event.is_stopped()
    assert not service.calls


@pytest.mark.parametrize("same_robot", [True, False])
async def test_timeout_only_notifies_original_identity(game, same_robot):
    plugin, service = game
    plugin.timeout = 0.02
    start = (await command_panel(plugin.game_status, service))["rg2:load"]
    await plugin.button_load(message(service, start))
    (timeout,) = plugin.timeout_tasks.values()
    route = service.routes["A"]
    route.rebind(route.appid if same_robot else "different")
    await asyncio.wait_for(timeout, 1)
    assert not plugin.group_games
    assert [(c["appid"], c["target"]) for c in service.calls] == (
        [("APP-1", "G")] if same_robot else []
    )


async def test_terminate_cancels_inflight_timeout_notification(game, monkeypatch):
    plugin, service = game
    entered, release = asyncio.Event(), asyncio.Event()
    send = FakeGroupAPI.send

    async def slow_send(api, *args):
        entered.set()
        await release.wait()
        await send(api, *args)

    monkeypatch.setattr(FakeGroupAPI, "send", slow_send)
    plugin.timeout = 0.01
    await command_panel(plugin.load_bullets, service)
    (task,) = plugin.timeout_tasks.values()
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await plugin.terminate()
    finally:
        release.set()
        await task
    assert not service.calls and not plugin.timeout_tasks


async def test_onebot_and_ai_text_paths(game):
    plugin, service = game
    bot = SimpleNamespace(send_group_msg=AsyncMock(), set_group_ban=AsyncMock())
    event = native_event(bot, "ob", "123", platform="aiocqhttp", member="456")
    assert await results(plugin.load_bullets, event)
    assert await results(plugin.shoot, event)
    (status,) = await results(plugin.game_status, event)
    assert "第2膛" in status.chain[0].text
    event.send.assert_not_awaited()
    await plugin.ai_check_status(event)
    bot.send_group_msg.assert_awaited_once()

    qq = message(service)
    await plugin.ai_start_game(qq)
    assert set(panel(qq)) == {"rg2:shoot", "rg2:status"}
    await plugin.ai_join_game(qq)
    await plugin.ai_check_status(qq)
    assert [(c["appid"], c["target"]) for c in service.calls] == [
        ("APP-1", "G"),
        ("APP-1", "G"),
    ]
    assert "第2膛" in service.calls[-1]["content"]
