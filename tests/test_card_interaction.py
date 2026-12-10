"""原生面板、回合与来源隔离回归。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.api.message_components import ActionRow, Button, Plain
from botpy.errors import ForbiddenError, ServerError

from astrbot_plugin_rg2.core.qq_official import GameGroup
from tests.qqoffice_fake import FakeGroupAPI, make_native_plugin, native_event


@pytest.fixture
async def game(tmp_path, monkeypatch):
    plugin, service = make_native_plugin(tmp_path, monkeypatch, platform_id="A")
    plugin.fixed_bullet_count = 1
    monkeypatch.setattr(
        plugin, "_create_chambers", lambda n: [False, True] + [False] * 4
    )
    try:
        yield plugin, service
    finally:
        await plugin.terminate()


def message(service, button=None, *, pid="A", **kwargs):
    return service.routes[pid].event(button=button, **kwargs)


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


async def test_command_and_each_click_send_one_fresh_panel(game):
    plugin, service = game
    platform = "qq_official"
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
        "missing_source",
        "instance_source",
        "revoked_source",
        "forged_source",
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
    elif invalid == "missing_source":
        click.set_extra("qqoffice_source", None)
    elif invalid == "instance_source":
        click.set_extra("qqoffice_source", await service.bind_instance("A"))
    elif invalid == "revoked_source":
        service.routes["A"].issued.clear()
    elif invalid == "forged_source":
        click.get_extra("qqoffice_source")["source_id"] = "unissued"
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
        return await mute(api, *args)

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


async def test_old_disabled_setting_does_not_disable_panels_or_clicks(game):
    plugin, service = game
    plugin.config["qq_card_enabled"] = False
    start = (await command_panel(plugin.game_status, service))["rg2:load"]
    click = message(service, start)
    await plugin.button_load(click)
    running = panel(click)
    shoot = message(service, running["rg2:shoot"])
    await plugin.button_shoot(shoot)
    status = message(service, panel(shoot)["rg2:status"])
    await plugin.button_status(status)
    assert "第2膛" in status.send.await_args.args[0].get_plain_text()
    assert panel(status)["rg2:shoot"].action.data["turn"] == 1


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
    [("missing", "未发现"), ("disabled", "已被禁用"), ("unready", "尚未同时提供")],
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
    plugin.context.handles.clear()
    if state == "missing":
        plugin.context.metadata.clear()
    elif state == "disabled":
        plugin.context.metadata[0].activated = False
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


@pytest.mark.parametrize("platform", ["qq_official_webhook", "aiocqhttp", "telegram"])
async def test_excluded_platform_never_builds_or_handles_game_buttons(
    game, platform, monkeypatch
):
    plugin, service = game
    button = (await command_panel(plugin.game_status, service))["rg2:load"]
    monkeypatch.setattr(
        "astrbot_plugin_rg2.main.build_panel_row",
        lambda *args: pytest.fail("不应创建按钮"),
    )
    event = message(service, platform=platform)
    (plain,) = await results(plugin.game_status, event)
    assert plain.use_markdown_ is False and plain.get_plain_text()
    click = message(service, button, platform=platform)
    await plugin.button_load(click)
    click.send.assert_not_awaited()
    assert not plugin.group_games and not click.is_stopped()


async def test_known_missing_botpy_intent_uses_text_until_changed(game):
    plugin, service = game
    client = service.routes["A"].client
    client.intents = 1 << 30
    event = message(service)
    (plain,) = await results(plugin.load_bullets, event)
    assert plain.use_markdown_ is False and len(plain.chain) == 1
    event.send.assert_not_awaited()
    client.intents |= 1 << 26
    assert "rg2:shoot" in await command_panel(plugin.game_status, service)


@pytest.mark.parametrize("entry", ["load", "status", "button", "ai"])
@pytest.mark.parametrize("text_error", [None, TimeoutError("文本结果不明")])
async def test_rejected_panel_sends_original_text_once(
    game, entry, text_error, monkeypatch
):
    plugin, service = game
    event = message(service)
    if entry == "button":
        monkeypatch.setattr(plugin, "_create_chambers", lambda n: [True] + [False] * 5)
        shoot = (await command_panel(plugin.load_bullets, service))["rg2:shoot"]
        event = message(service, shoot)
    event.send.side_effect = [ForbiddenError("没有发消息按钮组件的权限"), text_error]
    if entry == "ai":
        await plugin.ai_start_game(event)
    elif entry == "button":
        await plugin.button_shoot(event)
    else:
        handler = plugin.load_bullets if entry == "load" else plugin.game_status
        assert await results(handler, event) == []
    card, plain = [call.args[0] for call in event.send.await_args_list]
    assert card.use_markdown_ is True and isinstance(card.chain[1], ActionRow)
    assert plain.use_markdown_ is False and len(plain.chain) == 1
    assert plain.chain[0].text == card.chain[0].text and event.is_stopped()
    assert [call["kind"] for call in service.calls] == (
        ["group.mute_member"] if entry == "button" else []
    )
    assert bool(plugin.group_games) == (entry in ("load", "ai"))


@pytest.mark.parametrize(
    "error",
    [
        ValueError("Unsupported QQ inline keyboard button action."),
        ServerError("没有发消息按钮组件的权限"),
        ServerError("无Markdown模板权限"),
        ServerError("无markdown模板权限"),
    ],
)
async def test_specific_keyboard_errors_send_text(game, error):
    plugin, service = game
    event = message(service)
    event.send.side_effect = [error, None]
    assert await results(plugin.game_status, event) == []
    card, plain = [call.args[0] for call in event.send.await_args_list]
    assert plain.chain == [card.chain[0]] and plain.use_markdown_ is False


@pytest.mark.parametrize("entry", ["load", "status", "button", "ai"])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("delivery unknown"),
        ServerError("Bad Gateway"),
        ValueError("unknown"),
    ],
)
async def test_uncertain_native_send_is_not_repeated(game, entry, error):
    plugin, service = game
    event = message(service)
    if entry == "button":
        shoot = (await command_panel(plugin.load_bullets, service))["rg2:shoot"]
        event = message(service, shoot)
    event.send.side_effect = error
    if entry == "ai":
        await plugin.ai_start_game(event)
    elif entry == "button":
        await plugin.button_shoot(event)
    else:
        handler = plugin.load_bullets if entry == "load" else plugin.game_status
        assert await results(handler, event) == []
    assert isinstance(sent_chain(event)[1], ActionRow) and event.is_stopped()
    assert not service.calls


@pytest.mark.parametrize("change", ["reload", "appid", "environment"])
async def test_timeout_only_notifies_original_identity(game, change):
    plugin, service = game
    plugin.timeout = 0.02
    start = (await command_panel(plugin.game_status, service))["rg2:load"]
    await plugin.button_load(message(service, start))
    (timeout,) = plugin.timeout_tasks.values()
    route = service.routes["A"]
    if change == "environment":
        route.sandbox = True
    route.rebind("different" if change == "appid" else route.appid)
    await asyncio.wait_for(timeout, 1)
    assert not plugin.group_games
    assert [(c["appid"], c["target"]) for c in service.calls] == (
        [("APP-1", "G")] if change == "reload" else []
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


@pytest.mark.parametrize("missing_bot", [True, False])
async def test_other_group_ai_and_timeout_reply_to_original_event(game, missing_bot):
    plugin, service = game
    plugin.timeout = 0.02
    event = native_event(SimpleNamespace(), "chat-1", "room-X", platform="telegram")
    if missing_bot:
        del event.bot
    await plugin.ai_start_game(event)
    (task,) = plugin.timeout_tasks.values()
    await asyncio.wait_for(task, 1)
    opened, expired = [call.args[0] for call in event.send.await_args_list]
    assert "挑战命运" in opened.get_plain_text()
    assert "游戏已自动结束" in expired.get_plain_text()
    for result in (opened, expired):
        assert result.use_markdown_ is False and len(result.chain) == 1
        assert isinstance(result.chain[0], Plain)
    assert not plugin.group_games and not service.calls


@pytest.mark.parametrize("failure", [PermissionError("拒绝发送文字"), TimeoutError()])
async def test_other_group_text_failure_does_not_send_a_second_reply(game, failure):
    plugin, service = game
    event = native_event(None, "chat-1", "room-X", platform="telegram")
    del event.bot
    await plugin._send_group_text(event, GameGroup("another-room"), "不应发送")
    event.send.assert_not_awaited()
    event.send.side_effect = failure
    await plugin.ai_start_game(event)
    (text,) = sent_chain(event)
    assert isinstance(text, Plain) and "挑战命运" in text.text
    assert len(plugin.group_games) == 1 and not service.calls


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


async def test_concurrent_clicks_finish_source_checks_before_consuming_turn(
    game, monkeypatch
):
    plugin, office = game
    shoot = (await command_panel(plugin.load_bullets, office))["rg2:shoot"]
    first, second = message(office, shoot), message(office, shoot)
    entered = asyncio.Event()
    release = asyncio.Event()
    validate = office.ref_from_event

    async def hold_first(binding):
        if binding == first.get_extra("qqoffice_source"):
            entered.set()
            await release.wait()
        return await validate(binding)

    monkeypatch.setattr(office, "ref_from_event", hold_first)
    task = asyncio.create_task(plugin.button_shoot(first))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await plugin.button_shoot(second)
        assert panel(second)["rg2:shoot"].action.data["turn"] == 1
    finally:
        release.set()
        await task
    first.send.assert_not_awaited()
    assert next(iter(plugin.group_games.values()))["shot_count"] == 1


@pytest.mark.parametrize("change", ["replaced", "revoked", "unknown"])
async def test_timeout_acquires_current_group_service_once(game, change):
    plugin, office = game
    plugin.timeout = 0.01
    await command_panel(plugin.load_bullets, office)
    (task,) = plugin.timeout_tasks.values()
    send = AsyncMock(return_value={})
    if change == "revoked":
        del plugin.context.handles["qq-group"]
    else:
        if change == "unknown":
            send.side_effect = TimeoutError("发送结果未知")
        plugin.context.handles["qq-group"] = SimpleNamespace(send=send)
    await asyncio.wait_for(task, 1)
    assert not plugin.group_games and not office.calls
    if change == "revoked":
        send.assert_not_awaited()
    else:
        send.assert_awaited_once()
        binding, target, text = send.await_args.args
        assert binding == office.routes["A"].instance_binding() and target == "G"
        assert "游戏已自动结束" in text
