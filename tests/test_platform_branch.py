import asyncio
import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_rg2.core.qq_official import GameGroup
from astrbot_plugin_rg2.core.qqoffice import INSTALL_HINT
from astrbot_plugin_rg2.tools.revolver_game_tool import RevolverGameTool
from tests.qq_v2_fixture import V2_ID, v2_game as v2_game
from tests.qqoffice_fake import (
    QQOfficeFixture,
    make_context,
    make_native_plugin,
    make_plugin,
    native_event,
)


def make_event(
    platform="aiocqhttp", group_id="123", sender="456", role="member", svc=None
):
    if svc is not None:
        return svc.routes[platform].event(
            group=str(group_id), member=str(sender), role=role
        )
    return native_event(
        None, platform, str(group_id), platform=platform, member=str(sender), role=role
    )


async def play_one_shot(plugin, event):
    plugin.chamber_count = plugin.fixed_bullet_count = 1
    await collect_replies(plugin.load_bullets, event)
    replies = await collect_replies(plugin.shoot, event)
    return "\n".join(reply.get_plain_text() for reply in replies)


def test_get_group_id_returns_str(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    assert plugin._get_group_id(make_event(group_id=123)) == "123"
    assert (
        plugin._get_group_id(make_event(platform="qq_official", group_id="OID"))
        == "OID"
    )
    # message_obj 无 group_id 时从 unified_msg_origin 解析
    event = make_event()
    event.message_obj = SimpleNamespace(group_id=None)
    assert plugin._get_group_id(event) == "123"


def test_misfire_config_str_keys(tmp_path, monkeypatch):
    (tmp_path / "group_misfire.json").write_text(json.dumps({"123": True, 456: False}))
    plugin = make_plugin(tmp_path, monkeypatch)
    assert plugin.group_misfire == {"123": True, "456": False}


@pytest.mark.asyncio
async def test_get_group_role_qqofficial(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    event = make_event(platform="qq_official", sender="MID", role="admin")
    assert await plugin._get_group_role(event, "MID") == "admin"
    assert await plugin._get_group_role(event, "other") == ""


@pytest.mark.asyncio
async def test_ban_user_qqofficial(tmp_path, monkeypatch):
    plugin, svc = make_native_plugin(tmp_path, monkeypatch)
    event = make_event(platform="qq_official", group_id="GID", sender="MID", svc=svc)
    assert "🔇 禁言" in await play_one_shot(plugin, event)
    mutes = [c for c in svc.calls if c["kind"] == "group.mute_member"]
    assert mutes and mutes[0]["target"] == "GID" and mutes[0]["member_openid"] == "MID"
    assert mutes[0]["appid"] == "APP-1"  # 来源机器人身份
    assert mutes[0]["binding"] == event.get_extra("qqoffice_source")
    assert (
        datetime.fromisoformat(mutes[0]["expire_at"]).utcoffset().total_seconds() == 0
    )


@pytest.mark.asyncio
async def test_ban_user_qqofficial_permission_hint(tmp_path, monkeypatch):
    """QQ 官机禁言失败时按错误内容区分：机器人没权限 / 对方是管理免疫。"""
    plugin, svc = make_native_plugin(tmp_path, monkeypatch)
    event = make_event(platform="qq_official", group_id="GID", sender="MID", svc=svc)
    mute = AsyncMock(side_effect=RuntimeError("机器人不是群管理员"))
    monkeypatch.setattr(svc.group, "mute_member", mute)
    assert "机器人需要群管理员权限" in await play_one_shot(plugin, event)

    mute.side_effect = RuntimeError("只能操作普通成员，不能操作群主，管理员")
    assert "免疫" in await play_one_shot(plugin, event)
    assert mute.await_count == 2


@pytest.mark.asyncio
async def test_ban_user_qqofficial_stale_source(tmp_path, monkeypatch):
    """来源核验失败（适配器重载）：禁言失败并提示，不换机器人重试。"""
    plugin, svc = make_native_plugin(tmp_path, monkeypatch)
    event = make_event(platform="qq_official", group_id="GID", sender="MID", svc=svc)
    await collect_replies(plugin.load_bullets, event)
    svc.routes["qq_official"].reload()  # client 对象更换 → 事件来源过期
    (denied,) = await collect_replies(plugin.shoot, event)
    assert "来源" in denied.get_plain_text()
    (game,) = plugin.group_games.values()
    assert game["shot_count"] == 0
    await plugin.terminate()
    assert svc.calls == []


@pytest.mark.asyncio
async def test_ban_user_qqofficial_svc_missing(tmp_path, monkeypatch):
    """中台未绑定时官机禁言直接失败并提示安装。"""
    plugin = make_plugin(tmp_path, monkeypatch)
    event = make_event(platform="qq_official", group_id="GID", sender="MID")
    (denied,) = await collect_replies(plugin.shoot, event)
    assert "qqoffice_expand" in denied.get_plain_text()


@pytest.mark.parametrize(
    ("platform", "disabled"),
    [("qq_official", False), ("qq_official_webhook", False), ("qq_official", True)],
)
async def test_ai_tool_reports_builtin_expand_state(
    tmp_path, monkeypatch, platform, disabled
):
    context = make_context(QQOfficeFixture() if disabled else None)
    if disabled:
        context.metadata[0].activated = False
        context.handles.clear()
    plugin = make_plugin(tmp_path, monkeypatch, context=context)
    event = make_event(platform=platform)
    reply = await RevolverGameTool(plugin).run(event, "start")
    if disabled:
        assert reply == "PLATFORM_LIMIT: qqoffice_expand 已被禁用，请启用后再试。"
    else:
        assert reply == f"PLATFORM_LIMIT: {INSTALL_HINT}"
    assert not plugin.ai_trigger_queue


@pytest.mark.asyncio
async def test_onebot_downed_player_belongs_to_the_receiving_account(
    tmp_path, monkeypatch
):
    plugin = make_plugin(tmp_path, monkeypatch)
    bot = SimpleNamespace(
        get_group_member_info=AsyncMock(return_value={"role": "member"}),
        set_group_ban=AsyncMock(),
    )
    event = make_event(group_id=123, sender=456)
    event.bot = bot
    assert "🔇 禁言" in await play_one_shot(plugin, event)
    kwargs = bot.set_group_ban.call_args.kwargs
    assert kwargs["group_id"] == 123  # OneBot 调用点转回 int
    assert kwargs["user_id"] == 456
    (denied,) = await collect_replies(plugin.load_bullets, event)
    assert "哀嚎" in denied.get_plain_text()
    other = make_event(group_id=123, sender=456)
    other.message_obj.self_id = "8765"
    other.bot = bot
    assert "🔇 禁言" in await play_one_shot(plugin, other)
    assert bot.set_group_ban.await_count == 2


@pytest.mark.asyncio
async def test_send_group_text_onebot_and_bound_instance(tmp_path, monkeypatch):
    plugin, svc = make_native_plugin(tmp_path, monkeypatch)
    bot = SimpleNamespace(send_group_msg=AsyncMock())
    event = native_event(bot, group="123", platform="aiocqhttp")
    await plugin._send_group_text(event, GameGroup("123"), "hi")
    bot.send_group_msg.assert_awaited_once_with(group_id=123, message="hi")

    event = svc.routes["qq_official"].event(group="GID")
    group, hint = await plugin._game_target(event)
    assert not hint
    await plugin._send_group_text(event, group, "hi")
    texts = [c for c in svc.calls if c["kind"] == "group.send"]
    assert texts and texts[0]["target"] == "GID"

    assert texts[0]["binding"]["kind"] == "instance"
    await plugin._send_group_text(event, replace(group, appid="different"), "不可代发")
    assert len([c for c in svc.calls if c["kind"] == "group.send"]) == 1


@pytest.mark.parametrize("platform", ["qq_official", "qq_official_webhook"])
@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "instance",
        "unissued",
        "revoked",
        "platform",
        "appid",
        "environment",
        "client",
        "member",
        "raw_group",
    ],
)
async def test_builtin_entries_require_the_current_event(
    tmp_path, monkeypatch, platform, fault
):
    plugin, office = make_native_plugin(
        tmp_path, monkeypatch, platform=platform, sandbox=platform.endswith("webhook")
    )
    route = office.routes["qq_official"]
    await collect_replies(plugin.load_bullets, route.event())
    (game,) = plugin.group_games.values()
    plugin.group_misfire["G"] = True
    plugin.misfire_prob = 1
    event = route.event(role="admin")
    source = event.get_extra("qqoffice_source")
    if fault == "missing":
        event.set_extra("qqoffice_source", None)
    elif fault == "instance":
        event.set_extra(
            "qqoffice_source", await office.bind_instance(route.platform_id)
        )
    elif fault == "unissued":
        source["source_id"] = "never-issued"
    elif fault == "revoked":
        route.issued.clear()
    elif fault == "platform":
        event.set_extra(
            "qqoffice_source",
            office.add_route("B", route.appid).event().get_extra("qqoffice_source"),
        )
    elif fault == "appid":
        route.appid = "different-robot"
    elif fault == "environment":
        event.bot.http.is_sandbox = not route.sandbox
    elif fault == "client":
        event.bot = SimpleNamespace(http=route.client.http)
    elif fault == "member":
        event.message_obj.raw_message.author.member_openid = "different-member"
    else:
        event.message_obj.raw_message.group_openid = "different-group"
    try:
        for handler in (
            plugin.load_bullets,
            plugin.shoot,
            plugin.game_status,
            plugin.enable_misfire,
            plugin.disable_misfire,
        ):
            (notice,) = [r async for r in handler(event)]
            assert any(
                reason in notice.get_plain_text() for reason in ("来源", "仅限群聊")
            )
        notices = [r.get_plain_text() async for r in plugin.on_group_message(event)]
        if fault == "raw_group":
            assert not notices
        else:
            (notice,) = notices
            assert "来源" in notice
        for action in ("start", "join", "status"):
            assert (await RevolverGameTool(plugin).run(event, action)).startswith(
                "PLATFORM_LIMIT:"
            )
        assert game["shot_count"] == 0 and len(plugin.group_games) == 1
        assert plugin.group_misfire == {"G": True} and not plugin.config_file.exists()
        assert not plugin.ai_trigger_queue and not office.calls
        event.send.assert_not_awaited()
    finally:
        await plugin.terminate()


async def collect_replies(handler, event):
    return [reply async for reply in handler(event)]


@pytest.mark.parametrize("action", ["start", "join", "status"])
@pytest.mark.parametrize("change", ["revoked", "replaced", "missing_group"])
async def test_ai_rechecks_queued_builtin_event(tmp_path, monkeypatch, action, change):
    plugin, office = make_native_plugin(
        tmp_path, monkeypatch, platform="qq_official_webhook"
    )
    route = office.routes["qq_official"]
    event = route.event()
    if action != "start":
        await collect_replies(plugin.load_bullets, route.event())
    try:
        assert (await RevolverGameTool(plugin).run(event, action)).startswith(
            "TRIGGER_QUEUED:"
        )
        (trigger,) = plugin.ai_trigger_queue
        if change == "revoked":
            route.issued.clear()
        elif change == "replaced":
            event.set_extra(
                "qqoffice_source", route.event().get_extra("qqoffice_source")
            )
        else:
            del plugin.context.handles["qq-group"]
        await plugin._execute_ai_trigger(trigger)
        assert not plugin.ai_trigger_queue and not office.calls
        assert [g["shot_count"] for g in plugin.group_games.values()] == (
            [] if action == "start" else [0]
        )
        event.send.assert_not_awaited()
    finally:
        await plugin.terminate()


@pytest.mark.parametrize("status", [200, 502, 504])
async def test_unconfirmed_builtin_mute_is_not_reported_or_replayed(
    tmp_path, monkeypatch, status
):
    plugin, office = make_native_plugin(
        tmp_path, monkeypatch, platform="qq_official_webhook"
    )
    plugin.chamber_count = plugin.fixed_bullet_count = 1
    route = office.routes["qq_official"]
    error = RuntimeError("网关返回的响应无法确认禁言结果")
    error.status = error.code = status
    mute = AsyncMock(side_effect=error)
    monkeypatch.setattr(office.group, "mute_member", mute)
    try:
        await collect_replies(plugin.load_bullets, route.event())
        event = route.event()
        replies = [r.get_plain_text() async for r in plugin.shoot(event)]
        assert "没有收到禁言确认" in replies[0] and "🔇" not in replies[0]
        mute.assert_awaited_once()
        assert mute.await_args.args[:3] == (
            event.get_extra("qqoffice_source"),
            "G",
            "U",
        )
        assert not plugin.group_games
        assert office.calls == [
            {
                "kind": "group.get_mute",
                "target": "G",
                "binding": event.get_extra("qqoffice_source"),
            }
        ]
    finally:
        await plugin.terminate()


@pytest.mark.parametrize("transport", ["websocket", "webhook"])
async def test_v2_game_uses_bound_group_and_member_without_expand(v2_game, transport):
    plugin, source = v2_game
    v2 = source(transport)
    event = v2.message()
    assert event.bot is not v2.adapter.get_client()
    assert plugin.context.service.probe(V2_ID, "qq-native")
    assert not plugin.context.service.probe(
        "piexian/astrbot_plugin_qqoffice_expand", "qq-group"
    )
    assert await plugin._get_group_role(event, event.get_sender_id()) == "member"
    assert not await plugin._is_group_admin(event)
    assert await plugin._is_group_admin(v2.message(role="admin"))
    assert await plugin._is_group_admin(v2.message(role="owner"))
    assert await plugin._get_group_role(event, "other-openid") == ""
    replies = [r async for r in plugin.load_bullets(event)]
    if transport == "websocket":
        assert not replies
        route, card = v2.send.await_args.args
        assert route == event.route and card.use_markdown_ is True
        shot = v2.message(button=card.chain[1].buttons[0], member="clicker-openid")
        await plugin.button_shoot(shot)
        route, result = v2.send.await_args.args
        assert route == shot.route and "禁言 30秒" in result.get_plain_text()
    else:
        assert len(replies) == 1 and replies[0].use_markdown_ is False
        v2.send.assert_not_awaited()
        shot = v2.message(member="clicker-openid")
        replies = [r async for r in plugin.shoot(shot)]
        assert any("禁言 30秒" in r.get_plain_text() for r in replies)
    v2.exchange.assert_awaited_once()
    request = v2.exchange.await_args
    assert request.args == (
        "POST",
        "https://api.bot.qq.com/v2/groups/group-openid/restrict_chat_setting",
    )
    assert request.kwargs["headers"]["X-Union-Appid"] == "APP-V2"
    members = request.kwargs["json_body"]["members"]
    v2.native.set_group_restrict_chat_setting.assert_awaited_once_with(
        shot.get_extra("qq_v2_ref"), "group-openid", members
    )
    (member,) = members
    assert (member["op"], member["member_openid"]) == ("add", "clicker-openid")
    assert datetime.fromisoformat(member["mute_expire_at"]).tzinfo is not None
    assert not plugin.group_games
    acquired = plugin.context.service.require.await_args_list
    assert acquired and all(
        call.args == (V2_ID, "qq-native") and call.kwargs == {"timeout": 0}
        for call in acquired
    )


@pytest.mark.parametrize(
    "fault",
    [
        "channel",
        "group",
        "member",
        "robot",
        "generation",
        "stopped",
        "bad_signature",
        "no_source",
        "no_ref",
        "no_service",
    ],
)
async def test_v2_wrong_source_never_queues_plays_or_mutes(v2_game, fault):
    plugin, source = v2_game
    v2 = source()
    event = v2.message(role="owner", observed=fault != "no_source")
    if fault == "channel":
        event.route = replace(event.route, scene="channel")
    elif fault == "group":
        event.message_obj.raw_message["d"]["group_openid"] = "elsewhere"
    elif fault == "member":
        event.message_obj.sender.user_id = "different-member"
    elif fault == "robot":
        event.route = replace(
            event.route, robot=replace(event.route.robot, appid="different-app")
        )
    elif fault == "generation":
        replacement = source()
        assert (
            replacement.adapter.identity.generation
            != event.get_extra("qq_v2_ref")["generation"]
        )
    elif fault == "stopped":
        await v2.adapter.client.close()
    elif fault == "bad_signature":
        ref = event.get_extra("qq_v2_ref")
        signed = ref["source"]
        ref["source"] = ("0" if signed[0] != "0" else "1") + signed[1:]
    elif fault == "no_source":
        assert set(event.get_extra("qq_v2_ref")) == {"platform_id", "generation"}
    elif fault == "no_ref":
        event.set_extra("qq_v2_ref", None)
    else:
        v2.remove_service()
    (notice,) = [r async for r in plugin.load_bullets(event)]
    reason = notice.get_plain_text()
    expected = "仅限群聊" if fault in ("channel", "group", "member") else "机器人来源"
    if fault == "no_service":
        expected = "qq-native 服务不可用"
    assert expected in reason and "qqoffice_expand" not in reason
    assert not await plugin._is_group_admin(event)
    (denied,) = await collect_replies(plugin.shoot, event)
    assert denied.get_plain_text() == reason
    plugin.group_misfire[event.get_group_id()] = True
    plugin.misfire_prob = 1
    replies = [r.get_plain_text() async for r in plugin.on_group_message(event)]
    assert replies == ([] if fault in ("channel", "group", "member") else [reason])
    for action in ("start", "join", "status"):
        reply = await RevolverGameTool(plugin).run(event, action)
        assert reply == f"PLATFORM_LIMIT: {reason}"
    assert not plugin.ai_trigger_queue and not plugin.group_games
    v2.exchange.assert_not_awaited()
    v2.send.assert_not_awaited()


@pytest.mark.parametrize("changed", [False, True])
async def test_v2_timeout_text_stays_on_original_generation(v2_game, changed):
    plugin, source = v2_game
    v2 = source(intents=1 << 30)
    event = v2.message()
    plugin.timeout = 0.02
    (plain,) = [r async for r in plugin.load_bullets(event)]
    assert plain.use_markdown_ is False and len(plain.chain) == 1
    v2.send.assert_not_awaited()
    (task,) = plugin.timeout_tasks.values()
    if changed:
        source(intents=1 << 30)
    await asyncio.wait_for(task, 1)
    assert not plugin.group_games
    if changed:
        v2.send.assert_not_awaited()
    else:
        v2.send.assert_awaited_once()
        route, text = v2.send.await_args.args
        assert route == event.route and "游戏已自动结束" in text
        assert v2.send.await_args.kwargs["markdown"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "management_disabled",
        "request_deadline",
        "gateway_timeout",
        "observed",
        "other_member",
    ],
)
async def test_v2_mute_failure_reports_reason_without_retry(v2_game, fault):
    plugin, source = v2_game
    disabled = fault == "management_disabled"
    v2 = source(management_writes=not disabled)
    sent_member = {}

    async def exchange(method, url, **kwargs):
        assert url.endswith("/v2/groups/group-openid/restrict_chat_setting")
        if method == "GET":
            members = []
            if fault in ("observed", "other_member"):
                member = (
                    sent_member["member_openid"]
                    if fault == "observed"
                    else "another-member"
                )
                members.append(
                    {
                        "member_openid": member,
                        "mute_expire_at": sent_member["mute_expire_at"],
                    }
                )
            return 200, json.dumps({"members": members}).encode(), {}
        assert method == "POST"
        sent_member.update(kwargs["json_body"]["members"][0])
        if fault == "request_deadline":
            raise v2.error(fault, "mute deadline", phase="result_unknown")
        return 504, b"", {}

    v2.exchange.side_effect = exchange
    event = v2.message()
    assert not [r async for r in plugin.load_bullets(event)]
    replies = [r.get_plain_text() async for r in plugin.shoot(event)]
    reason = "没有启用群管理写入" if disabled else "没有收到禁言确认"
    if fault == "observed":
        reason = "群内该成员的禁言期限与本次一致"
    assert reason in replies[0] and "🔇" not in replies[0]
    v2.native.set_group_restrict_chat_setting.assert_awaited_once()
    operations = v2.ledger.recent(v2.adapter.identity.robot)
    if disabled:
        v2.exchange.assert_not_awaited()
        v2.native.extension_status.assert_not_awaited()
        assert not operations
    else:
        assert [call.args[0] for call in v2.exchange.await_args_list] == ["POST", "GET"]
        (operation,) = operations
        assert (operation["kind"], operation["state"]) == (
            "group_restrict_chat",
            "unknown",
        )
        v2.native.extension_status.assert_awaited_once_with(
            event.get_extra("qq_v2_ref"), operation["op_id"]
        )


async def test_v2_webhook_ai_uses_original_group_text_channel(v2_game):
    plugin, source = v2_game
    v2 = source("webhook")
    event = v2.message()
    tool = RevolverGameTool(plugin)
    for action in ("start", "status", "join"):
        assert (await tool.run(event, action)).startswith("TRIGGER_QUEUED")
        (trigger,) = plugin.ai_trigger_queue
        await plugin._execute_ai_trigger(trigger)
    assert not plugin.group_games
    messages = [call.args[1] for call in v2.send.await_args_list]
    assert (
        "挑战命运" in messages[0]
        and "当前弹膛" in messages[1]
        and "禁言" in messages[2]
    )
    assert all(
        call.args[0] == event.route and call.kwargs["markdown"] is False
        for call in v2.send.await_args_list
    )
    v2.exchange.assert_awaited_once()


async def test_v2_after_send_only_consumes_its_own_events_join(v2_game):
    """只有登记待办的那条事件发完回复，才执行该回合的禁言。"""
    plugin, source = v2_game
    plugin.ai_trigger_delay = 0
    a = source("webhook", platform_id="A", appid="APP-A")
    b = source("webhook", platform_id="B", appid="APP-B")
    event_b = b.message(member="actor-B")
    await collect_replies(plugin.load_bullets, b.message())
    assert (await RevolverGameTool(plugin).run(event_b, "join")).startswith(
        "TRIGGER_QUEUED:"
    )
    (trigger,) = plugin.ai_trigger_queue

    for unrelated in (a.message(), b.message(member="actor-B")):
        await plugin._on_message_sent(unrelated)
        assert list(plugin.ai_trigger_queue) == [trigger]
        assert [game["shot_count"] for game in plugin.group_games.values()] == [0]
        b.exchange.assert_not_awaited()
        b.send.assert_not_awaited()

    await asyncio.gather(
        plugin._on_message_sent(event_b), plugin._on_message_sent(event_b)
    )
    assert not plugin.ai_trigger_queue and not plugin.group_games
    b.exchange.assert_awaited_once()
    request = b.exchange.await_args
    assert request.args == (
        "POST",
        "https://api.bot.qq.com/v2/groups/group-openid/restrict_chat_setting",
    )
    assert request.kwargs["headers"]["X-Union-Appid"] == "APP-B"
    (member,) = request.kwargs["json_body"]["members"]
    assert (member["op"], member["member_openid"]) == ("add", "actor-B")
    assert all(call.args[0] == event_b.route for call in b.send.await_args_list)
    assert any("禁言 30秒" in call.args[1] for call in b.send.await_args_list)


@pytest.mark.parametrize("action", ["start", "join", "status"])
@pytest.mark.parametrize("change", ["swapped_ref", "generation", "service_removed"])
async def test_v2_ai_rechecks_queued_source(v2_game, action, change):
    """延迟执行前更换有效引用、平台或服务时，不改变原回合。"""
    plugin, source = v2_game
    v2 = source("webhook")
    event = v2.message()
    if action != "start":
        await collect_replies(plugin.load_bullets, v2.message())
    assert (await RevolverGameTool(plugin).run(event, action)).startswith(
        "TRIGGER_QUEUED:"
    )
    (trigger,) = plugin.ai_trigger_queue
    if change == "swapped_ref":
        ref = event.get_extra("qq_v2_ref")
        other = v2.message().get_extra("qq_v2_ref")
        assert (
            other["generation"] == ref["generation"]
            and other["source"] != ref["source"]
        )
        ref.update(other)
    elif change == "generation":
        source("webhook")
    else:
        v2.remove_service()
    await plugin._execute_ai_trigger(trigger)
    assert not plugin.ai_trigger_queue
    assert [g["shot_count"] for g in plugin.group_games.values()] == (
        [] if action == "start" else [0]
    )
    v2.exchange.assert_not_awaited()
    v2.send.assert_not_awaited()


@pytest.mark.parametrize(
    ("code", "phase", "http_status", "business_code", "fallback"),
    [
        ("unsupported", "not_sent", None, None, True),
        ("qq_api_error", "rejected", 400, 304037, True),
        ("qq_api_error", "rejected", 200, 40034127, True),
        ("qq_api_error", "result_unknown", 403, 304037, False),
        ("qq_api_error", "rejected", 502, 304037, False),
        ("request_deadline", "not_sent", None, None, False),
    ],
)
async def test_v2_panel_send_phase_controls_text_fallback(
    v2_game, code, phase, http_status, business_code, fallback
):
    plugin, source = v2_game
    v2 = source()
    event = v2.message()
    v2.send.side_effect = [
        v2.error(
            code,
            "panel rejected",
            phase=phase,
            http_status=http_status,
            business_code=business_code,
        ),
        {},
    ]
    assert not [r async for r in plugin.load_bullets(event)]
    first, *rest = [call.args[1] for call in v2.send.await_args_list]
    assert first.use_markdown_ is True and len(first.chain) == 2
    assert len(rest) == int(fallback)
    if rest:
        assert rest[0].use_markdown_ is False and rest[0].chain == [first.chain[0]]
    assert len(plugin.group_games) == 1
