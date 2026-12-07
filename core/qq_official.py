"""游戏会话来源与 QQ 官机原生按钮。"""

from dataclasses import dataclass

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import ActionRow, Button
from astrbot.api.platform import MessageType


@dataclass(frozen=True)
class GameGroup:
    group_id: str
    platform_id: str = ""
    appid: str = ""
    sandbox: bool = False

    def panel_data(self, round_id: str) -> dict:
        return {
            "group_id": self.group_id,
            "platform_id": self.platform_id,
            "appid": self.appid,
            "sandbox": self.sandbox,
            "round_id": round_id,
        }


def is_qq_official_event(event: AstrMessageEvent) -> bool:
    return event.get_platform_name() in ("qq_official", "qq_official_webhook")


def is_qq_group(event: AstrMessageEvent) -> bool:
    """频道也有 group_id，只有 QQ 群原始消息带对应的 group_openid。"""
    if (
        not is_qq_official_event(event)
        or event.get_message_type() != MessageType.GROUP_MESSAGE
    ):
        return False
    raw = event.message_obj.raw_message
    group_id = event.get_group_id()
    return bool(
        group_id
        and group_id == getattr(raw, "group_openid", None)
        and getattr(raw, "scene", "group") == "group"
    )


def build_panel_row(data: dict, turn: int | None, timeout: float) -> ActionRow:
    if turn is None:
        buttons = [
            Button(
                id="rg2:load", label="开始游戏", action=Button.CallbackAction(data=data)
            )
        ]
    else:
        buttons = [
            Button(
                id="rg2:shoot",
                label="开枪",
                action=Button.CallbackAction(data={**data, "turn": turn}),
            ),
            Button(
                id="rg2:status", label="状态", action=Button.CallbackAction(data=data)
            ),
        ]
    return ActionRow(buttons=buttons, action_timeout=timeout)
