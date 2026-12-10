import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_rg2.core.qq_official import GameGroup
from astrbot_plugin_rg2.core.qqoffice import INSTALL_HINT
from astrbot_plugin_rg2.tools.revolver_game_tool import RevolverGameTool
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
    duration = await plugin._ban_user(event, "MID", is_bannable=True)
    assert duration > 0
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
    assert await plugin._ban_user(event, "MID", is_bannable=True) == 0
    assert plugin._last_ban_error == "bot_admin"
    assert "机器人需要群管理员权限" in plugin._format_ban_failure()

    mute.side_effect = RuntimeError("只能操作普通成员，不能操作群主，管理员")
    assert await plugin._ban_user(event, "MID", is_bannable=True) == 0
    assert plugin._last_ban_error == "target_immune"
    assert "免疫" in plugin._format_ban_failure()


@pytest.mark.asyncio
async def test_ban_user_qqofficial_stale_source(tmp_path, monkeypatch):
    """来源核验失败（适配器重载）：禁言失败并提示，不换机器人重试。"""
    plugin, svc = make_native_plugin(tmp_path, monkeypatch)
    event = make_event(platform="qq_official", group_id="GID", sender="MID", svc=svc)
    svc.routes["qq_official"].reload()  # client 对象更换 → 事件来源过期
    assert await plugin._ban_user(event, "MID", is_bannable=True) == 0
    assert plugin._last_ban_error == "no_source"
    assert "来源" in plugin._format_ban_failure()
    assert svc.calls == []


@pytest.mark.asyncio
async def test_ban_user_qqofficial_svc_missing(tmp_path, monkeypatch):
    """中台未绑定时官机禁言直接失败并提示安装。"""
    plugin = make_plugin(tmp_path, monkeypatch)
    event = make_event(platform="qq_official", group_id="GID", sender="MID")
    assert await plugin._ban_user(event, "MID", is_bannable=True) == 0
    assert plugin._last_ban_error == "svc_missing"
    assert "qqoffice_expand" in plugin._format_ban_failure()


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
async def test_ban_user_onebot_unchanged(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    bot = SimpleNamespace(set_group_ban=AsyncMock())
    event = make_event(group_id=123, sender=456)
    event.bot = bot
    duration = await plugin._ban_user(event, "456", is_bannable=True)
    assert duration > 0
    kwargs = bot.set_group_ban.call_args.kwargs
    assert kwargs["group_id"] == 123  # OneBot 调用点转回 int
    assert kwargs["user_id"] == 456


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
        assert await plugin._ban_user(event, "U", is_bannable=True) == 0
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
        assert not plugin.group_games and not office.calls
    finally:
        await plugin.terminate()


@pytest.fixture
async def v2_game(tmp_path, monkeypatch):
    pytest.importorskip("astrbot_plugin_qq_official_v2adapter.v2")
    from astrbot_plugin_qq_official_v2adapter.v2.adapter import V2Adapter
    from astrbot_plugin_qq_official_v2adapter.v2.client import NativeView, V2Client
    from astrbot_plugin_qq_official_v2adapter.v2.errors import V2Error
    from astrbot_plugin_qq_official_v2adapter.v2.event import V2MessageEvent
    from astrbot_plugin_qq_official_v2adapter.v2.extensions.callbacks import (
        PortableButtonEvent,
    )
    from astrbot_plugin_qq_official_v2adapter.v2.extensions.events import ExtensionEvent
    from astrbot_plugin_qq_official_v2adapter.v2.extensions.interactions import (
        PortableClick,
    )
    from astrbot_plugin_qq_official_v2adapter.v2.messaging.convert import convert_chat
    from astrbot_plugin_qq_official_v2adapter.v2.models import InstanceKey, RobotKey
    from astrbot_plugin_qq_official_v2adapter.v2.protocol import RawEnvelope

    monkeypatch.setattr(
        "astrbot.core.platform.astr_message_event.Metric.upload", AsyncMock()
    )
    context = make_context(None)
    plugin = make_plugin(tmp_path, monkeypatch, context=context)
    plugin.chamber_count = plugin.fixed_bullet_count = 1
    write = AsyncMock(return_value={})
    monkeypatch.setattr(NativeView, "_native_write", write)

    def source(transport="websocket", intents=1 << 26):
        identity = InstanceKey(
            "自定义实例", RobotKey("APP-V2"), transport=transport, intents=intents
        )
        client = V2Client(identity)
        send = AsyncMock(return_value={"message_id": "sent"})
        client._state.sender = SimpleNamespace(send=send)
        adapter = SimpleNamespace(
            identity=identity, client=client, bot_id="bot", session_isolated=True
        )
        adapter.get_client = lambda: adapter.client
        adapter.meta = lambda: V2Adapter.meta(adapter)
        context.get_platform_inst = {identity.platform_id: adapter}.get

        def message(*, button=None, member="player-openid", role="member"):
            now = datetime.now(timezone.utc)
            data = {
                "id": "source",
                "group_openid": "group-openid",
                "timestamp": now.isoformat(),
            }
            if button is not None:
                data.update(
                    scene="group",
                    type=11,
                    application_id=identity.robot.appid,
                    group_member_openid=member,
                )
                payload = {
                    "op": 0,
                    "t": "INTERACTION_CREATE",
                    "id": "click-event",
                    "d": data,
                }
                interaction = ExtensionEvent.parse(identity, payload, now.timestamp())
                return PortableButtonEvent(
                    adapter,
                    interaction,
                    PortableClick(0, button.id, button.action.data),
                )
            data.update(
                content="/装填",
                author={
                    "member_openid": member,
                    "member_role": role,
                    "member_nickname": "owner",
                },
            )
            payload = {
                "op": 0,
                "t": "GROUP_AT_MESSAGE_CREATE",
                "id": "chat-event",
                "d": data,
            }
            chat = convert_chat(
                identity,
                RawEnvelope(payload, now.timestamp()),
                isolated=True,
                bot_id="bot",
            )
            return V2MessageEvent(chat.message, adapter.meta(), client, chat.route)

        return SimpleNamespace(
            message=message, send=send, write=write, adapter=adapter, error=V2Error
        )

    try:
        yield plugin, source
    finally:
        await plugin.terminate()


@pytest.mark.parametrize("transport", ["websocket", "webhook"])
async def test_v2_game_uses_bound_group_and_member_without_expand(v2_game, transport):
    plugin, source = v2_game
    v2 = source(transport)
    event = v2.message()
    assert event.bot is not v2.adapter.get_client() and not plugin.context.handles
    assert await plugin._get_group_role(event, event.get_sender_id()) == "member"
    assert not await plugin._is_group_admin(event)
    assert await plugin._is_group_admin(v2.message(role="admin"))
    replies = [r async for r in plugin.load_bullets(event)]
    if transport == "websocket":
        assert not replies
        route, card = v2.send.await_args.args
        assert route == event.route and card.use_markdown_ is True
        click = v2.message(button=card.chain[1].buttons[0], member="clicker-openid")
        await plugin.button_shoot(click)
        assert v2.send.await_args.args[0] == click.route
    else:
        assert len(replies) == 1 and replies[0].use_markdown_ is False
        v2.send.assert_not_awaited()
        replies = [r async for r in plugin.shoot(v2.message(member="clicker-openid"))]
        assert any("禁言" in r.get_plain_text() for r in replies)
    v2.write.assert_awaited_once()
    _, path, body = v2.write.await_args.args
    assert path == "/v2/groups/group-openid/restrict_chat_setting"
    (member,) = body["members"]
    assert (member["op"], member["member_openid"]) == ("add", "clicker-openid")
    assert datetime.fromisoformat(member["mute_expire_at"]).tzinfo is not None
    assert not plugin.group_games
    plugin.context.service.require.assert_not_awaited()
    plugin.context.service.probe.assert_not_called()


@pytest.mark.parametrize(
    "fault", ["channel", "group", "member", "robot", "generation", "stopped"]
)
async def test_v2_wrong_source_never_queues_plays_or_mutes(v2_game, fault):
    from astrbot_plugin_rg2.tools.revolver_game_tool import RevolverGameTool

    plugin, source = v2_game
    v2 = source()
    event = v2.message(role="owner")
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
        v2.adapter.client.identity = replace(event.bot.identity, generation="new")
    else:
        v2.adapter.client._state.closed = True
    (notice,) = [r async for r in plugin.load_bullets(event)]
    reason = notice.get_plain_text()
    expected = "仅限群聊" if fault in ("channel", "group", "member") else "机器人来源"
    assert expected in reason and "qqoffice_expand" not in reason
    assert not await plugin._is_group_admin(event)
    assert await plugin._ban_user(event, event.get_sender_id(), is_bannable=True) == 0
    plugin.group_misfire[event.get_group_id()] = True
    plugin.misfire_prob = 1
    async for _ in plugin.on_group_message(event):
        pass
    reply = await RevolverGameTool(plugin).run(event, "start")
    assert reply == f"PLATFORM_LIMIT: {reason}"
    assert not plugin.ai_trigger_queue and not plugin.group_games
    v2.write.assert_not_awaited()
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
        v2.adapter.client.identity = replace(event.bot.identity, generation="new")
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
    ("code", "phase", "reason"),
    [
        ("management_disabled", "not_sent", "没有启用群管理写入"),
        ("request_deadline", "result_unknown", "没有收到禁言确认"),
    ],
)
async def test_v2_mute_failure_reports_reason_without_retry(
    v2_game, code, phase, reason
):
    plugin, source = v2_game
    v2 = source()
    v2.write.side_effect = v2.error(code, "mute failed", phase=phase)
    event = v2.message()
    assert not [r async for r in plugin.load_bullets(event)]
    replies = [r.get_plain_text() async for r in plugin.shoot(event)]
    assert reason in replies[0] and "🔇" not in replies[0]
    v2.write.assert_awaited_once()


async def test_v2_webhook_ai_uses_original_group_text_channel(v2_game):
    from astrbot_plugin_rg2.tools.revolver_game_tool import RevolverGameTool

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
    v2.write.assert_awaited_once()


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
