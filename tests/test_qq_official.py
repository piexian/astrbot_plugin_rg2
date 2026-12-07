import pytest

from astrbot.api.event.filter import ButtonActionFilter
from astrbot.core.platform import button_interaction
from astrbot.core.star.register.star_handler import get_handler_full_name
from astrbot.core.star.star_handler import star_handlers_registry

from astrbot_plugin_rg2.core.qq_official import build_panel_row
from astrbot_plugin_rg2.main import RevolverGunPlugin
from tests.qqoffice_fake import native_event


def test_buttons_match_exactly_one_registered_handler():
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
        (action_filter,) = [
            f for f in metadata.event_filters if isinstance(f, ButtonActionFilter)
        ]
        filters.append(action_filter)
    buttons = build_panel_row({}, None, 30).buttons + build_panel_row({}, 0, 30).buttons
    for i, button in enumerate(buttons):
        event = native_event(None, button=button)
        assert [f.filter(event, None) for f in filters] == [i == j for j in range(3)]
    assert not any(f.filter(native_event(None, text="/开枪"), None) for f in filters)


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
