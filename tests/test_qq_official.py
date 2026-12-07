import pytest

from astrbot.api.event.filter import ButtonActionFilter, CustomFilter
from astrbot.core.platform import button_interaction
from astrbot.core.star.register.star_handler import get_handler_full_name
from astrbot.core.star.star_handler import star_handlers_registry

from astrbot_plugin_rg2.core.qq_official import build_panel_row
from astrbot_plugin_rg2.main import RevolverGunPlugin
from tests.qqoffice_fake import native_event


@pytest.mark.parametrize(
    ("platform", "pid", "allowed"),
    [
        ("qq_official", "自定义实例", True),
        ("qq_official_v2", "qq_official_webhook", True),
        ("qq_official_webhook", "qq_official", False),
        ("qq_official_v2_webhook", "qq_official_v2", False),
        ("aiocqhttp", "qq_official", False),
        ("telegram", "qq_official_v2", False),
    ],
)
def test_buttons_match_only_the_registered_action_and_platform(platform, pid, allowed):
    handlers = [
        RevolverGunPlugin.button_load,
        RevolverGunPlugin.button_shoot,
        RevolverGunPlugin.button_status,
    ]
    filters = []
    for handler in handlers:
        metadata = star_handlers_registry.get_handler_by_full_name(
            get_handler_full_name(handler)
        )
        assert any(isinstance(f, ButtonActionFilter) for f in metadata.event_filters)
        assert any(isinstance(f, CustomFilter) for f in metadata.event_filters)
        filters.append(metadata.event_filters)
    buttons = build_panel_row({}, None, 30).buttons + build_panel_row({}, 0, 30).buttons
    for i, button in enumerate(buttons):
        event = native_event(None, pid, platform=platform, button=button)
        assert [all(f.filter(event, None) for f in fs) for fs in filters] == [
            allowed and i == j for j in range(3)
        ]
    plain = native_event(None, pid, platform=platform, text="/开枪")
    assert not any(all(f.filter(plain, None) for f in fs) for fs in filters)


@pytest.mark.parametrize("turn", [None, 0])
def test_row_deadline_expires_all_its_actions(monkeypatch, turn):
    row = build_panel_row({"round_id": "round"}, turn, 30)
    expires = row.action_expires_at
    tokens = [
        button_interaction.encode_button_callback(
            b.id, b.action.data, expires_at=expires
        )
        for b in row.buttons
    ]
    assert [button_interaction.decode_button_callback(t)[0] for t in tokens] == [
        b.id for b in row.buttons
    ]
    monkeypatch.setattr(button_interaction.time, "time", lambda: expires + 1)
    for token in tokens:
        with pytest.raises(button_interaction.ButtonActionExpiredError):
            button_interaction.decode_button_callback(token)
