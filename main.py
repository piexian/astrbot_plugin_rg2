import asyncio
import datetime
import json
import os
import random
from dataclasses import dataclass
from functools import partial
from uuid import uuid4
from weakref import ref

import yaml
from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable, HttpFailed

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, ServiceUnavailableError, Star, StarTools

from .core import qq_v2, qqoffice
from .core.downed import DownedPlayers, MuteWindow, PlayerKey
from .core.qq_official import (
    GameButtonFilter,
    GameGroup,
    build_panel_row,
    is_qq_group,
    is_qq_v2,
    panel_rejected,
    supports_game_buttons,
    uses_qqoffice,
)
from .core.qqoffice import (
    checked_event_source,
    native_group,
    qqoffice_available,
    send_group_notice,
    unavailable_hint,
)
from .service_protocol import RG2Status, RG2StatusProtocol
from .text_manager import TextManager

_FALLBACK_VERSION = "1.5.0"


@dataclass
class GameReply:
    messages: list[str]
    allow_panel: bool = True

    @classmethod
    def downed(cls, user_name: str) -> "GameReply":
        return cls(
            [f"呃啊……{user_name} 已经倒地，只能躺在地上哀嚎。"], allow_panel=False
        )


class RevolverGunPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        """初始化左轮手枪插件

        Args:
            context: AstrBot上下文对象
            config: 插件配置字典
        """
        super().__init__(context)
        self.context = context
        self.config = config if config is not None else {}

        # 读取插件版本（来自 metadata.yaml，失败回落到 _FALLBACK_VERSION）
        self.plugin_version = self._load_plugin_version()

        self.group_games: dict[GameGroup, dict] = {}
        self.group_misfire: dict[str, bool] = {}
        self.timeout_tasks: dict[GameGroup, asyncio.Task] = {}
        # 保留最近一局的标识，使上一次空闲时发出的开始按钮也能失效。
        self._qq_round_ids: dict[GameGroup, str] = {}

        # AI触发器事件队列
        self.ai_trigger_queue: dict[str, dict] = {}
        self.ai_trigger_counter = 0  # 用于生成一致的ID

        # 数据持久化
        self.data_dir = StarTools.get_data_dir("astrbot_plugin_rg2")
        self.config_file = self.data_dir / "group_misfire.json"
        self.downed_players = DownedPlayers(self.data_dir / "downed_players.sqlite3")

        # 加载持久化配置
        self._load_misfire_config()

        # 初始化文本管理器（构造永远成功，加载错误内部消化）
        self.text_manager = TextManager(
            custom_texts=self.config.get("custom_texts", []) or []
        )
        logger.info(f"文本管理器初始化成功，已加载分类: {self.text_manager.categories}")

        # 配置参数
        self.timeout = self.config.get("timeout_seconds", 120)
        self.misfire_prob = self.config.get("misfire_probability", 0.003)
        self.min_ban = self.config.get("min_ban_seconds", 60)
        self.max_ban = self.config.get("max_ban_seconds", 300)
        self.default_misfire = self.config.get("misfire_enabled_by_default", False)
        self.ai_trigger_delay = self.config.get("ai_trigger_delay", 2)

        self._instance_id = f"rg2-{uuid4().hex}"
        self._closed = False

        # 弹膛/装弹相关
        self.max_bullet_count = self.config.get("max_bullet_count", 6)
        self.chamber_count = self.config.get("chamber_count", self.max_bullet_count)
        self.fixed_bullet_count = self.config.get("fixed_bullet_count", 0)
        self.no_full_chamber = self.config.get("no_full_chamber", False)
        self.end_on_full_rotation = self.config.get("end_on_full_rotation", False)
        self.hide_bullet_count = self.config.get("hide_bullet_count", False)

        # 验证配置有效性
        if self.chamber_count < 1:
            raise ValueError(f"chamber_count 必须 >= 1，当前值: {self.chamber_count}")
        if self.max_bullet_count < 1:
            raise ValueError(
                f"max_bullet_count 必须 >= 1，当前值: {self.max_bullet_count}"
            )
        if self.max_bullet_count > self.chamber_count:
            raise ValueError(
                f"max_bullet_count({self.max_bullet_count}) 不能超过 chamber_count({self.chamber_count})"
            )

        # 注册函数工具
        self._register_function_tools()

    def _load_plugin_version(self) -> str:
        """从 metadata.yaml 读取插件版本，失败则回落到默认值"""
        try:
            current_dir = os.path.dirname(os.path.abspath(__file__))
            metadata_path = os.path.join(current_dir, "metadata.yaml")
            if os.path.exists(metadata_path):
                with open(metadata_path, encoding="utf-8") as f:
                    metadata = yaml.safe_load(f) or {}
                version = metadata.get("version", _FALLBACK_VERSION)
                logger.info(f"插件版本从 metadata.yaml 读取: {version}")
                return version
            logger.warning(f"未找到 metadata.yaml，使用默认版本: {_FALLBACK_VERSION}")
        except Exception as e:
            logger.error(f"读取插件版本失败，使用默认版本: {e}")
        return _FALLBACK_VERSION

    def _register_function_tools(self):
        """注册函数工具到AstrBot"""
        try:
            from .tools.revolver_game_tool import RevolverGameTool

            self.context.add_llm_tools(RevolverGameTool(plugin_instance=self))

            logger.info("左轮手枪统一触发器工具注册成功")
        except Exception as e:
            logger.error(f"注册函数工具失败: {e}", exc_info=True)

    async def initialize(self):
        self.context.service.provide((RG2StatusProtocol, self))

    async def get_status(self) -> RG2Status:
        return {
            "version": self.plugin_version,
            "instance_id": self._instance_id,
            "qqoffice_available": qqoffice_available(self.context),
        }

    async def _game_target(
        self, event: AstrMessageEvent
    ) -> tuple[GameGroup | None, str]:
        group, _, hint = await self._resolve_target(event)
        return group, hint

    async def _resolve_target(
        self, event: AstrMessageEvent, expected_v2: qq_v2.V2Source | None = None
    ) -> tuple[GameGroup | None, qq_v2.V2Source | None, str]:
        group_id = self._get_group_id(event)
        if not group_id:
            return None, None, "❌ 仅限群聊使用"
        if is_qq_v2(event) or expected_v2 is not None:
            try:
                _, source = await qq_v2.checked_event_source(
                    self.context, event, expected_v2
                )
            except ServiceUnavailableError:
                return None, None, qq_v2.UNAVAILABLE_HINT
            except qq_v2.InvalidSource:
                return None, None, qq_v2.INVALID_SOURCE_HINT
            return source.group, source, ""
        if not uses_qqoffice(event):
            return GameGroup(group_id), None, ""
        try:
            group, _ = await checked_event_source(self.context, event)
        except ServiceUnavailableError:
            return None, None, unavailable_hint(self.context)
        except Exception as exc:
            logger.warning(f"核对 QQ 群来源失败: {exc}")
            return None, None, "❌ 无法确认 QQ 群消息的机器人来源，请重新发送指令。"
        return group, None, ""

    def _panel_data(self, group: GameGroup) -> dict:
        round_id = self._qq_round_ids.get(group, self._instance_id)
        return group.panel_data(round_id)

    async def _send_panel(
        self, event: AstrMessageEvent, group: GameGroup, text: str
    ) -> bool:
        if not supports_game_buttons(event, self.context) or not group.platform_id:
            return False
        event.stop_event()
        game = self.group_games.get(group)
        turn = game["shot_count"] if game is not None else None
        try:
            row = build_panel_row(self._panel_data(group), turn, max(1, self.timeout))
            result = event.chain_result([Plain(text), row]).use_markdown(True)
        except (TypeError, ValueError) as exc:
            logger.warning(f"QQ 游戏按钮未生成，改发文本: {exc}")
        else:
            try:
                await event.send(result)
                return True
            except Exception as exc:
                if not panel_rejected(event, exc):
                    logger.warning(f"QQ 游戏面板发送失败，不再补发: {exc}")
                    return True
                logger.warning(f"QQ 游戏按钮被拒绝，改发文本: {exc}")
        try:
            await event.send(event.plain_result(text).use_markdown(False))
        except Exception as exc:
            logger.warning(f"QQ 游戏文本发送失败，不再补发: {exc}")
        return True

    @filter.button_action("rg2:load")
    @filter.custom_filter(GameButtonFilter)
    async def button_load(self, event: AstrMessageEvent):
        await self._handle_button(event, "rg2:load")

    @filter.button_action("rg2:shoot")
    @filter.custom_filter(GameButtonFilter)
    async def button_shoot(self, event: AstrMessageEvent):
        await self._handle_button(event, "rg2:shoot")

    @filter.button_action("rg2:status")
    @filter.custom_filter(GameButtonFilter)
    async def button_status(self, event: AstrMessageEvent):
        await self._handle_button(event, "rg2:status")

    async def _handle_button(self, event: AstrMessageEvent, action: str):
        interaction = event.get_button_interaction()
        if interaction is None or interaction.action_id != action:
            return
        if not supports_game_buttons(event, self.context) or not is_qq_group(event):
            return
        event.stop_event()
        group, v2_source, hint = await self._resolve_target(event)
        if self._closed:
            return
        if group is None:
            if not uses_qqoffice(event) or qqoffice_available(self.context):
                return
            group = native_group(self.context, event)
            if group is None:
                return

        game = self.group_games.get(group)
        expected = self._panel_data(group)
        if action == "rg2:load":
            if game is not None:
                return
        elif game is None:
            return
        elif action == "rg2:shoot":
            expected["turn"] = game["shot_count"]
        if interaction.data != expected:
            return

        if hint:
            await event.send(event.plain_result(hint).use_markdown(False))
            return
        if action == "rg2:load":
            reply = await self._do_load_game(
                event, group, self._get_user_name(event), None, v2_source=v2_source
            )
        elif action == "rg2:shoot":
            reply = await self._do_shoot_game(
                event,
                group,
                self._get_user_name(event),
                v2_source=v2_source,
            )
        else:
            reply = GameReply([self._do_status(group)])
        text = "\n".join(reply.messages)
        # 如果禁言期间新局已经开始，旧局的结果不能附带新局的按钮。
        round_changed = action == "rg2:shoot" and expected[
            "round_id"
        ] != self._qq_round_ids.get(group)
        if (
            not reply.allow_panel
            or round_changed
            or not await self._send_panel(event, group, text)
        ):
            await event.send(event.plain_result(text).use_markdown(False))

    def _get_group_id(self, event: AstrMessageEvent) -> str | None:
        """获取群ID（统一返回字符串；QQ 官机为 group_openid）

        Args:
            event: 消息事件对象

        Returns:
            群ID字符串，如果不在群聊中返回None
        """
        if uses_qqoffice(event) or is_qq_v2(event):
            return event.get_group_id() if is_qq_group(event) else None
        # 首先尝试从 message_obj 获取（普通消息）
        group_id = getattr(event.message_obj, "group_id", None)
        if group_id:
            return str(group_id)

        # 如果失败，尝试从 unified_msg_origin 解析（LLM工具调用）
        try:
            origin = getattr(event, "unified_msg_origin", "")
            # 格式: platform_name:GroupMessage:group_id（兼容旧格式 :group:）
            if origin and (":GroupMessage:" in origin or ":group:" in origin):
                parts = origin.split(":")
                if len(parts) >= 3:
                    return parts[2]
        except (ValueError, AttributeError):
            pass

        return None

    def _get_user_name(self, event: AstrMessageEvent) -> str:
        """获取用户昵称

        Args:
            event: 消息事件对象

        Returns:
            用户昵称，如果获取失败返回"玩家"
        """
        return event.get_sender_name() or "玩家"

    async def _get_group_role(
        self,
        event: AstrMessageEvent,
        user_id: str,
        v2_source: qq_v2.V2Source | None = None,
    ) -> str:
        """查询用户在群内的角色

        Returns:
            ``"owner"`` / ``"admin"`` / ``"member"``；获取失败返回 ""。
        """
        try:
            group_id = self._get_group_id(event)
            if not group_id:
                return ""
            # QQ 官机：群消息原始 payload 的 author.member_role 直接带角色
            if is_qq_v2(event) or v2_source is not None:
                if v2_source is None:
                    _, v2_source = await qq_v2.checked_event_source(self.context, event)
                return v2_source.role if user_id == v2_source.member else ""
            if uses_qqoffice(event):
                raw = getattr(event.message_obj, "raw_message", None)
                if user_id != event.get_sender_id():
                    return ""
                raw_data = getattr(raw, "raw_data", None)
                author = raw_data.get("author") if isinstance(raw_data, dict) else None
                if isinstance(author, dict) and author.get("member_openid") == user_id:
                    return str(author.get("member_role") or "").lower()
                return ""
            if not hasattr(event.bot, "get_group_member_info"):
                return ""
            member_info = await event.bot.get_group_member_info(
                group_id=int(group_id), user_id=int(user_id), no_cache=True
            )
            if isinstance(member_info, dict):
                return str(member_info.get("role", "") or "")
            return str(getattr(member_info, "role", "") or "")
        except Exception as e:
            logger.error(f"获取群角色失败: {e}")
            return ""

    async def _is_group_admin(
        self, event: AstrMessageEvent, v2_source: qq_v2.V2Source | None = None
    ) -> bool:
        """检查发送者是否是群主/管理员或 Bot 超管"""
        try:
            if is_qq_v2(event) or v2_source is not None:
                if v2_source is None:
                    _, v2_source = await qq_v2.checked_event_source(self.context, event)
                return event.is_admin() or v2_source.role in ("owner", "admin")
            if event.is_admin():
                return True
            return await self._get_group_role(event, event.get_sender_id()) in (
                "owner",
                "admin",
            )
        except Exception as e:
            logger.error(f"检查群管理员权限失败: {e}")
            return False

    def _init_group(self, group_id: str):
        """初始化群状态

        Args:
            group_id: 群ID
        """
        if group_id not in self.group_misfire:
            self.group_misfire[group_id] = self.default_misfire

    def _load_misfire_config(self):
        """加载走火配置

        key 统一归一为字符串（兼容历史 int key 与 QQ 官机 openid）。
        """
        try:
            if self.config_file.exists():
                with open(self.config_file, encoding="utf-8") as f:
                    data = json.load(f)
                # 兼容历史 str / int key，统一转 str
                normalized = {}
                for k, v in data.items():
                    try:
                        normalized[str(k)] = bool(v)
                    except (TypeError, ValueError):
                        continue
                self.group_misfire.update(normalized)
                logger.info(f"已加载 {len(normalized)} 个群的走火配置")
            else:
                logger.info("未找到走火配置文件，使用默认配置")
        except Exception as e:
            logger.error(f"加载走火配置失败: {e}")

    def _save_misfire_config(self):
        """保存走火配置

        JSON 仅支持字符串 key，序列化时显式转 str 以保证语义稳定。
        """
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            serializable = {str(k): bool(v) for k, v in self.group_misfire.items()}
            with open(self.config_file, "w", encoding="utf-8") as f:
                json.dump(serializable, f, ensure_ascii=False, indent=2)
            logger.debug(f"已保存 {len(serializable)} 个群的走火配置")
        except Exception as e:
            logger.error(f"保存走火配置失败: {e}")

    def _create_chambers(self, bullet_count: int) -> list[bool]:
        """创建弹膛状态

        Args:
            bullet_count: 子弹数量

        Returns:
            弹膛状态列表，True表示有子弹
        """
        chambers = [False] * self.chamber_count
        if bullet_count > 0:
            positions = random.sample(range(self.chamber_count), bullet_count)
            for pos in positions:
                chambers[pos] = True
        return chambers

    def _get_random_bullet_count(self) -> int:
        """获取随机子弹数量

        根据配置决定随机范围：
        - 如果设置了固定数量，返回固定值
        - 如果开启了禁止满膛，最大值为 max_bullet_count - 1
        - 否则范围为 1 到 max_bullet_count

        Returns:
            子弹数量
        """
        # 如果设置了固定装弹数量
        if self.fixed_bullet_count > 0:
            return min(self.fixed_bullet_count, self.max_bullet_count)

        # 计算随机范围
        max_count = self.max_bullet_count
        if self.no_full_chamber and max_count > 1:
            max_count -= 1

        return random.randint(1, max_count)

    def _parse_bullet_count(self, message: str) -> int | None:
        """解析子弹数量

        Args:
            message: 用户输入的消息

        Returns:
            解析出的子弹数量，如果解析失败返回None
        """
        parts = message.strip().split()
        if len(parts) < 2:
            return None

        try:
            count = int(parts[1])
            max_allowed = (
                self.chamber_count - 1 if self.no_full_chamber else self.chamber_count
            )
            if 1 <= count <= max_allowed:
                return count
        except (ValueError, IndexError):
            pass
        return None

    def _check_misfire(self, group_id: str) -> bool:
        """检查是否触发随机走火

        Args:
            group_id: 群ID

        Returns:
            是否触发走火
        """
        if not self.group_misfire.get(group_id, False):
            return False
        return random.random() < self.misfire_prob

    def _check_game_end(self, game: dict) -> bool:
        """检查游戏是否应该结束

        Args:
            game: 游戏状态字典

        Returns:
            是否应该结束游戏
        """
        chambers = game.get("chambers", [])
        remaining = sum(chambers)

        if remaining == 0:
            return True

        if self.end_on_full_rotation:
            shot_count = game.get("shot_count", 0)
            remaining_chambers = self.chamber_count - (shot_count % self.chamber_count)
            if remaining == remaining_chambers:
                return True

        return False

    def _cleanup_game(self, group: GameGroup):
        if task := self.timeout_tasks.pop(group, None):
            task.cancel()
        self.group_games.pop(group, None)

    async def _is_user_bannable(
        self,
        event: AstrMessageEvent,
        user_id: str,
        v2_source: qq_v2.V2Source | None = None,
    ) -> bool:
        """检查用户是否可以被禁言（群主/管理员免疫）

        无法判断角色时（接口缺失/异常）默认可以禁言，避免游戏卡住。
        """
        role = await self._get_group_role(event, user_id, v2_source)
        if role in ("owner", "admin"):
            logger.info(f"用户 {user_id} 是{role}，跳过禁言")
            return False
        return True

    def _format_ban_duration(self, seconds: int) -> str:
        """格式化禁言时长显示

        Args:
            seconds: 禁言时长（秒）

        Returns:
            格式化后的时长字符串
        """
        if seconds < 60:
            return f"{seconds}秒"
        elif seconds < 3600:
            minutes = seconds // 60
            remaining_seconds = seconds % 60
            if remaining_seconds > 0:
                return f"{minutes}分{remaining_seconds}秒"
            else:
                return f"{minutes}分钟"
        else:
            hours = seconds // 3600
            remaining_minutes = (seconds % 3600) // 60
            if remaining_minutes > 0:
                return f"{hours}小时{remaining_minutes}分钟"
            else:
                return f"{hours}小时"

    @staticmethod
    def _player_key(event: AstrMessageEvent, group: GameGroup) -> PlayerKey:
        bot_id = group.appid if group.platform_id else str(event.get_self_id() or "")
        return PlayerKey(
            group.platform_id or event.get_platform_id(),
            group.group_id,
            str(event.get_sender_id() or ""),
            bot_id,
            group.sandbox,
        )

    @staticmethod
    async def _mute_onebot(
        set_ban, group_id: int, member: int, window: MuteWindow
    ) -> str | None:
        try:
            await set_ban(group_id=group_id, user_id=member, duration=window.seconds)
        except Exception as exc:
            logger.warning(f"OneBot 禁言未完成：{exc}")
            if isinstance(exc, PermissionError):
                return "bot_admin"
            # aiocqhttp 的 WebSocket 回执超时是 NetworkError，属于 OSError。
            if isinstance(exc, OSError):
                return "mute_unknown"
            if isinstance(exc, HttpFailed):
                if exc.status_code in (401, 403):
                    return "bot_admin"
                if exc.status_code == 408 or not 400 <= exc.status_code < 500:
                    return "mute_unknown"
                return "mute_failed"
            if any(
                word in str(exc).lower() for word in ("permission", "权限", "privilege")
            ):
                return "bot_admin"
            if isinstance(exc, (ActionFailed, ApiNotAvailable)):
                return "mute_failed"
            return "mute_unknown"
        return None

    async def _settle_hit(
        self,
        event: AstrMessageEvent,
        group: GameGroup,
        player: PlayerKey,
        v2_source: qq_v2.V2Source | None,
    ) -> tuple[int, str]:
        """占住本次命中，核实来源后只写一次禁言。"""
        member = player.member_id
        with self.downed_players.reserve(player) as reserved:
            if not reserved:
                return 0, "downed"
            if not await self._is_user_bannable(event, member, v2_source):
                return 0, "immune"
            if (
                not player.platform_id
                or not player.appid
                or not member
                or event.get_platform_id() != player.platform_id
                or self._get_group_id(event) != player.group_id
                or self._player_key(event, group) != player
            ):
                return 0, "no_source"
            if is_qq_v2(event) or v2_source is not None:
                mute = await qq_v2.prepare_mute(
                    self.context, event, group, member, v2_source
                )
            elif uses_qqoffice(event):
                mute = await qqoffice.prepare_mute(self.context, event, group, member)
            elif group.platform_id:
                return 0, "no_source"
            else:
                set_ban = getattr(getattr(event, "bot", None), "set_group_ban", None)
                if not callable(set_ban):
                    return 0, "mute_failed"
                try:
                    mute = partial(
                        self._mute_onebot, set_ban, int(group.group_id), int(member)
                    )
                except ValueError:
                    return 0, "no_source"
            if isinstance(mute, str):
                return 0, mute
            if self._closed:
                return 0, "no_source"
            seconds = random.randint(self.min_ban, self.max_ban)
            if seconds <= 0:
                return 0, "mute_failed"
            window = MuteWindow.start(seconds, whole_seconds=bool(group.platform_id))
            if not self.downed_players.record(player, window.expires_at):
                return 0, "downed"

            # 写出后即使任务被取消，记录也只保留到这次请求的到期时间。
            reason = await mute(window)
            if reason is None:
                return window.seconds, ""
            if reason not in ("mute_unknown", "mute_observed"):
                self.downed_players.release(player, window.expires_at)
            return 0, reason

    @staticmethod
    def _format_ban_failure(reason: str) -> str:
        if reason == "mute_unknown":
            return "⚠️ 没有收到禁言确认，未重复禁言。"
        if reason == "mute_observed":
            return "没有收到禁言回执；群内该成员的禁言期限与本次一致，未重复禁言。"
        if reason == "management_disabled":
            return "⚠️ 禁言失败！QQ V2 适配器没有启用群管理写入。"
        if reason == "v2_svc_missing":
            return f"⚠️ 禁言失败！{qq_v2.UNAVAILABLE_HINT}"
        if reason == "svc_missing":
            return "⚠️ 禁言失败！（qqoffice_expand 群服务不可用）"
        if reason == "no_source":
            return "⚠️ 禁言失败！（无法确认事件来源）"
        if reason == "target_immune":
            return "⚠️ 对方是群主/管理员，免疫禁言！"
        if reason == "bot_admin":
            return "⚠️ 禁言失败！（机器人需要群管理员权限）"
        return "⚠️ 禁言失败！"

    async def _send_group_text(
        self,
        event: AstrMessageEvent,
        group: GameGroup,
        text: str,
        v2_source: qq_v2.V2Source | None = None,
    ) -> None:
        """用本局的来源发送群通知，不更换机器人重试。"""
        group_id = group.group_id
        try:
            if v2_source is not None or is_qq_v2(event):
                if (
                    v2_source is None
                    or v2_source.group != group
                    or qq_v2.event_source(self.context, event) != v2_source
                ):
                    logger.warning("QQ V2 群通知与本局的来源不符，跳过发送")
                    return
                await qq_v2.send_group_notice(self.context, v2_source, text)
                return
            if uses_qqoffice(event):
                if (
                    event.get_platform_id() != group.platform_id
                    or self._get_group_id(event) != group_id
                ):
                    logger.warning("QQ 群通知与本局的来源不符，跳过发送")
                    return
                await send_group_notice(self.context, group, text)
                return
            if (
                group.platform_id
                or event.get_message_type() != MessageType.GROUP_MESSAGE
                or self._get_group_id(event) != group_id
            ):
                logger.warning("群通知与原事件的群不符，跳过发送")
                return
            send_group_msg = getattr(
                getattr(event, "bot", None), "send_group_msg", None
            )
            if callable(send_group_msg):
                await send_group_msg(group_id=int(group_id), message=text)
            else:
                await event.send(event.plain_result(text).use_markdown(False))
        except Exception as exc:
            logger.warning(
                f"{event.get_platform_name()} 群通知发送失败，不再补发: {exc}"
            )

    # ========== 共享业务逻辑 ==========

    async def _do_load_game(
        self,
        event: AstrMessageEvent,
        group: GameGroup,
        user_name: str,
        requested: int | None,
        ai_mode: bool = False,
        v2_source: qq_v2.V2Source | None = None,
    ) -> GameReply:
        """执行装填流程。"""
        player = self._player_key(event, group)
        if self.downed_players.is_downed(player):
            return GameReply.downed(user_name)
        self._init_group(group.group_id)
        if group in self.group_games:
            return GameReply([f"💥 {user_name}，游戏还在进行中！"])

        bullet_count: int | None = None
        if requested is not None:
            max_allowed = (
                self.chamber_count - 1 if self.no_full_chamber else self.chamber_count
            )
            if 1 <= requested <= max_allowed:
                bullet_count = requested

        if bullet_count is not None:
            is_admin = await self._is_group_admin(event, v2_source)
            if self.downed_players.is_downed(player):
                return GameReply.downed(user_name)
            if not is_admin:
                return GameReply(
                    [
                        f"😏 {user_name}，你又不是管理才不听你的！\n💡 请使用 /装填 进行随机装填"
                    ]
                )
            if group in self.group_games:
                return GameReply([f"💥 {user_name}，游戏还在进行中！"])
        else:
            bullet_count = self._get_random_bullet_count()

        chambers = self._create_chambers(bullet_count)
        if group.platform_id:
            self._qq_round_ids[group] = uuid4().hex
        self.group_games[group] = {
            "chambers": chambers,
            "current": 0,
            "start_time": datetime.datetime.now(),
            "shot_count": 0,
        }
        self._start_timeout(event, group, v2_source)
        logger.info(
            f"{'AI: ' if ai_mode else ''}用户 {user_name} 在群 {group.group_id} 装填 {bullet_count} 发子弹"
        )

        bullet_display = "?" if self.hide_bullet_count else bullet_count
        load_msg = self.text_manager.get_text(
            "load_messages",
            sender_nickname=user_name,
            bullet_count=bullet_display,
        )
        if ai_mode:
            body = (
                f"🎯 {user_name} 挑战命运！\n🔫 {load_msg}\n"
                f"💀 {self.chamber_count} 弹膛，谁敢扣动扳机？\n"
                f"⚡ 限时 {self.timeout} 秒！"
            )
        else:
            body = (
                f"🔫 {load_msg}\n"
                f"💀 {self.chamber_count} 弹膛，生死一线！\n"
                f"⚡ 限时 {self.timeout} 秒！"
            )
        return GameReply([body])

    async def _do_shoot_game(
        self,
        event: AstrMessageEvent,
        group: GameGroup,
        user_name: str,
        ai_mode: bool = False,
        v2_source: qq_v2.V2Source | None = None,
    ) -> GameReply:
        """执行开枪流程。"""
        player = self._player_key(event, group)
        if self.downed_players.is_downed(player):
            return GameReply.downed(user_name)
        group_id = group.group_id
        user_id = player.member_id
        self._init_group(group_id)
        game = self.group_games.get(group)
        if not game:
            return GameReply([f"⚠️ {user_name}，枪里没子弹！"])

        # 在第一次异步调用前结算回合，同一回合的并发点击只能推进一次。
        chambers = game["chambers"]
        current = game["current"]
        hit = chambers[current]
        chambers[current] = False
        game["current"] = (current + 1) % self.chamber_count
        game["shot_count"] += 1
        ended = self._check_game_end(game)
        if ended:
            self._cleanup_game(group)
        else:
            self._start_timeout(event, group, v2_source)

        prefix = "AI: " if ai_mode else ""
        msgs: list[str] = []

        if hit:
            ban_duration, reason = await self._settle_hit(
                event, group, player, v2_source
            )
            if reason == "downed":
                return GameReply.downed(user_name)
            if reason == "immune":
                logger.info(
                    f"⏭️ {prefix}用户 {user_name}({user_id}) 是管理员/群主，免疫中弹"
                )
                msgs.append(
                    f"💥 枪声炸响！\n😱 {user_name} 中弹倒地！\n⚠️ 管理员/群主免疫！"
                )
            else:
                if ban_duration > 0:
                    ban_msg = f"🔇 禁言 {self._format_ban_duration(ban_duration)}"
                else:
                    ban_msg = self._format_ban_failure(reason)
                logger.info(
                    f"💥 {prefix}用户 {user_name}({user_id}) 在群 {group_id} 中弹"
                )
                trigger_msg = self.text_manager.get_text("trigger_descriptions")
                reaction_msg = self.text_manager.get_text(
                    "user_reactions", sender_nickname=user_name
                )
                msgs.append(f"💥 {trigger_msg}\n😱 {reaction_msg}\n{ban_msg}")
        else:
            logger.info(f"{prefix}用户 {user_name}({user_id}) 在群 {group_id} 空弹逃生")
            msgs.append(
                self.text_manager.get_text("miss_messages", sender_nickname=user_name)
            )

        if ended:
            logger.info(f"{prefix}群 {group_id} 游戏结束")
            end_msg = self.text_manager.get_text("game_end")
            msgs.append(f"🏁 {end_msg}\n🔄 再来一局？")
        return GameReply(msgs)

    def _do_status(self, group: GameGroup) -> str:
        """生成游戏状态文案。"""
        game = self.group_games.get(group)
        if not game:
            return (
                "🔍 没有游戏进行中\n"
                "💡 使用 /装填 开始游戏（随机装填）\n"
                "💡 管理员可使用 /装填 [数量] 指定子弹"
            )
        chambers = game["chambers"]
        current = game["current"]
        remaining = sum(chambers)
        status = "🎯 有子弹" if chambers[current] else "🍀 安全"
        title = self.text_manager.get_text("game_status")
        return (
            f"🔫 {title}\n"
            f"📊 剩余子弹：{remaining}发\n"
            f"🎯 当前弹膛：第{current + 1}膛\n"
            f"{status}"
        )

    async def _do_misfire(
        self,
        event: AstrMessageEvent,
        group: GameGroup,
        user_name: str,
        v2_source: qq_v2.V2Source | None = None,
    ) -> str | None:
        """执行随机走火，已倒地的玩家不再触发或收到回复。"""
        group_id = group.group_id
        player = self._player_key(event, group)
        user_id = player.member_id
        ban_duration, reason = await self._settle_hit(event, group, player, v2_source)
        if reason == "downed":
            return None
        if reason == "immune":
            logger.info(
                f"⏭️ 群 {group_id} 用户 {user_name}({user_id}) 是管理员/群主，免疫随机走火"
            )
            return f"💥 手枪走火！\n😱 {user_name} 不幸中弹！\n⚠️ 管理员/群主免疫！"
        if ban_duration > 0:
            ban_msg = f"🔇 禁言 {self._format_ban_duration(ban_duration)}！"
        else:
            ban_msg = self._format_ban_failure(reason)
        logger.info(f"💥 群 {group_id} 用户 {user_name}({user_id}) 触发随机走火")
        misfire_desc = self.text_manager.get_text("misfire_descriptions")
        reaction_msg = self.text_manager.get_text(
            "user_reactions", sender_nickname=user_name
        )
        return f"💥 {misfire_desc}\n😱 {reaction_msg}\n{ban_msg}"

    # ========== 独立指令 ==========

    @filter.command("装填")
    async def load_bullets(self, event: AstrMessageEvent):
        """装填子弹

        用法: [指令前缀]装填 [数量]
        不指定数量则随机装填1-6发子弹（所有用户可用）
        指定数量则装填固定子弹（仅限管理员）
        """
        try:
            group, v2_source, hint = await self._resolve_target(event)
            if group is None:
                yield event.plain_result(hint).use_markdown(False)
                return
            user_name = self._get_user_name(event)
            requested = self._parse_bullet_count(event.message_str or "")
            reply = await self._do_load_game(
                event, group, user_name, requested, v2_source=v2_source
            )
            if reply.allow_panel and await self._send_panel(
                event, group, "\n".join(reply.messages)
            ):
                return
            for msg in reply.messages:
                yield event.plain_result(msg).use_markdown(False)
        except Exception as e:
            logger.error(f"装填子弹失败: {e}")
            yield event.plain_result("❌ 装填失败，请重试")

    @filter.command("开枪")
    async def shoot(self, event: AstrMessageEvent):
        """扣动扳机

        用法: [指令前缀]开枪
        参与当前游戏的射击，可能中弹或空弹
        """
        try:
            group, v2_source, hint = await self._resolve_target(event)
            if group is None:
                yield event.plain_result(hint).use_markdown(False)
                return
            user_name = self._get_user_name(event)
            reply = await self._do_shoot_game(
                event, group, user_name, v2_source=v2_source
            )
            for msg in reply.messages:
                yield event.plain_result(msg).use_markdown(False)
        except Exception as e:
            logger.error(f"开枪失败: {e}")
            yield event.plain_result("❌ 操作失败，请重试")

    @filter.command_group("左轮")
    def revolver_group(self):
        """左轮手枪游戏指令组"""
        pass

    @revolver_group.command("状态")
    async def game_status(self, event: AstrMessageEvent):
        """查看游戏状态

        用法: [指令前缀]左轮 状态
        查看当前游戏的子弹剩余情况和弹膛状态
        """
        try:
            group, hint = await self._game_target(event)
            if group is None:
                yield event.plain_result(hint).use_markdown(False)
                return
            status_text = self._do_status(group)
            if await self._send_panel(event, group, status_text):
                return
            yield event.plain_result(status_text).use_markdown(False)
        except Exception as e:
            logger.error(f"查询游戏状态失败: {e}")
            yield event.plain_result("❌ 查询失败，请重试")

    @revolver_group.command("帮助")
    async def show_help(self, event: AstrMessageEvent):
        """显示帮助信息

        用法: [指令前缀]左轮 帮助
        显示插件的使用说明和游戏规则
        """
        try:
            help_text = f"""🔫 左轮手枪对决 v{self.plugin_version}

【用户指令】
/装填 - 随机装填子弹（1-6发）
/开枪 - 扣动扳机
/左轮 状态 - 查看游戏状态
/左轮 帮助 - 显示帮助

【管理员指令】
/装填 [数量] - 装填指定数量子弹（1-6发）
/走火开 - 开启随机走火
/走火关 - 关闭随机走火

【AI功能】
• "来玩左轮手枪" - 开启游戏
• "我也要玩" - 参与游戏
• "游戏状态" - 查询状态

【游戏规则】
• 6弹膛，随机装填指定数量子弹
• 中弹禁言60-300秒随机时长
• 倒地时不能装填或开枪，到期后可继续游戏
• 超时120秒自动结束游戏
• 走火概率0.3%(如开启)
• 支持自然语言交互"""

            yield event.plain_result(help_text).use_markdown(False)
        except Exception as e:
            logger.error(f"显示帮助失败: {e}")
            yield event.plain_result("❌ 显示帮助失败")

    @filter.command("走火开")
    async def enable_misfire(self, event: AstrMessageEvent):
        """开启随机走火

        用法: [指令前缀]走火开
        开启后群聊中每条消息都有概率触发随机走火
        """
        try:
            group, v2_source, hint = await self._resolve_target(event)
            if group is None:
                yield event.plain_result(hint).use_markdown(False)
                return
            group_id = group.group_id

            # 检查群管理员权限
            if not await self._is_group_admin(event, v2_source):
                user_name = self._get_user_name(event)
                yield event.plain_result(
                    f"😏 {user_name}，你又不是管理才不听你的！"
                ).use_markdown(False)
                return

            self._init_group(group_id)
            self.group_misfire[group_id] = True
            self._save_misfire_config()
            logger.info(f"群 {group_id} 随机走火已开启")
            yield event.plain_result("🔥 随机走火已开启！").use_markdown(False)
        except Exception as e:
            logger.error(f"开启走火失败: {e}")
            yield event.plain_result("❌ 操作失败，请重试")

    @filter.command("走火关")
    async def disable_misfire(self, event: AstrMessageEvent):
        """关闭随机走火

        用法: [指令前缀]走火关
        关闭随机走火功能
        """
        try:
            group, v2_source, hint = await self._resolve_target(event)
            if group is None:
                yield event.plain_result(hint).use_markdown(False)
                return
            group_id = group.group_id

            # 检查群管理员权限
            if not await self._is_group_admin(event, v2_source):
                user_name = self._get_user_name(event)
                yield event.plain_result(
                    f"😏 {user_name}，你又不是管理才不听你的！"
                ).use_markdown(False)
                return

            self._init_group(group_id)
            self.group_misfire[group_id] = False
            self._save_misfire_config()
            logger.info(f"群 {group_id} 随机走火已关闭")
            yield event.plain_result("💤 随机走火已关闭！").use_markdown(False)
        except Exception as e:
            logger.error(f"关闭走火失败: {e}")
            yield event.plain_result("❌ 操作失败，请重试")

    # ========== 随机走火监听 ==========

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent):
        """监听群消息，触发随机走火

        监听非指令消息，根据设定的概率触发随机走火事件
        """
        try:
            if event.get_button_interaction() is not None:
                return
            group_id = self._get_group_id(event)
            if group_id and self._check_misfire(group_id):
                group, v2_source, hint = await self._resolve_target(event)
                if group is None:
                    yield event.plain_result(hint).use_markdown(False)
                    return
                user_name = self._get_user_name(event)
                text = await self._do_misfire(event, group, user_name, v2_source)
                if text is not None:
                    yield event.plain_result(text).use_markdown(False)
        except Exception as e:
            logger.error(f"随机走火监听失败: {e}")

    # ========== 辅助功能 ==========

    def _start_timeout(
        self,
        event: AstrMessageEvent,
        group: GameGroup,
        v2_source: qq_v2.V2Source | None,
    ):
        """超时任务固定本局所属的群和机器人身份。"""
        group_id = group.group_id
        if previous := self.timeout_tasks.get(group):
            previous.cancel()

        if v2_source is not None:
            send_notice = partial(qq_v2.send_group_notice, self.context, v2_source)
        else:
            send_notice = partial(self._send_group_text, event, group)

        async def timeout_check():
            try:
                await asyncio.sleep(self.timeout)
                if group in self.group_games:
                    del self.group_games[group]

                    # 发送超时通知（跨平台）
                    try:
                        timeout_msg = self.text_manager.get_text("timeout")
                        await send_notice(
                            f"⏰ {timeout_msg}\n⏱️ {self.timeout} 秒无人操作\n🏁 游戏已自动结束"
                        )
                    except Exception as e:
                        logger.error(f"发送超时通知失败: {e}")

                    logger.info(f"群 {group_id} 游戏因超时而结束")
            except asyncio.CancelledError:
                # 任务被取消，说明有新操作
                pass
            except Exception as e:
                logger.error(f"超时检查失败: {e}")
            finally:
                if self.timeout_tasks.get(group) is asyncio.current_task():
                    del self.timeout_tasks[group]

        # 启动超时任务
        self.timeout_tasks[group] = asyncio.create_task(timeout_check())
        logger.debug(f"群 {group_id} 超时任务已启动，{self.timeout} 秒后触发")

    # ========== AI触发器管理 ==========

    async def _register_ai_trigger(
        self, action: str, event: AstrMessageEvent
    ) -> tuple[str | None, str]:
        """核验消息来源后把 AI 操作加入队列。"""
        group, v2_source, hint = await self._resolve_target(event)
        if hint and (uses_qqoffice(event) or is_qq_v2(event)):
            return None, hint
        player = (
            self._player_key(event, group)
            if group is not None and action in ("start", "join")
            else None
        )
        if player is not None and self.downed_players.is_downed(player):
            action = "downed"
            for key, job in self.ai_trigger_queue.items():
                if job["action"] == "downed" and job["event_ref"]() is event:
                    return key, ""
        self.ai_trigger_counter += 1
        unique_id = f"trigger_{self.ai_trigger_counter}_{event.get_sender_id()}"

        def discard_unsent(_):
            self.ai_trigger_queue.pop(unique_id, None)

        logger.info(f"AI trigger registered: {unique_id}, action={action}")
        self.ai_trigger_queue[unique_id] = {
            "action": action,
            "player": player,
            "event_ref": ref(event, discard_unsent),
            "v2_source": v2_source,
            "timestamp": datetime.datetime.now(),
        }

        if uses_qqoffice(event):
            self.ai_trigger_queue[unique_id]["qq_origin"] = self._ai_qq_origin(event)
        return unique_id, ""

    @staticmethod
    def _ai_qq_origin(event: AstrMessageEvent) -> tuple:
        source = event.get_extra("qqoffice_source")
        return (
            event.get_platform_name(),
            event.get_platform_id(),
            event.get_group_id(),
            event.get_sender_id(),
            source.copy() if isinstance(source, dict) else None,
        )

    async def _execute_ai_trigger(self, unique_id: str):
        """执行AI触发的操作

        Args:
            unique_id: 唯一标识符
        """
        trigger_data = self.ai_trigger_queue.pop(unique_id, None)
        if trigger_data is None:
            return
        event = trigger_data["event_ref"]()
        if event is None:
            return
        action = trigger_data["action"]
        v2_source = trigger_data["v2_source"]
        if (
            "qq_origin" in trigger_data
            and self._ai_qq_origin(event) != trigger_data["qq_origin"]
        ):
            logger.warning("AI 操作的 QQ 事件来源已变更，跳过执行")
            return

        try:
            execution_time = datetime.datetime.now() - trigger_data["timestamp"]
            logger.info(
                f"Executing AI trigger: {unique_id}, action={action}, wait_time={execution_time.total_seconds():.1f}s"
            )

            if action == "downed":
                group, source, hint = await self._resolve_target(event, v2_source)
                if group is None:
                    logger.warning(hint)
                    return
                if self._player_key(event, group) != trigger_data["player"]:
                    logger.warning("AI 倒地回复的玩家来源已变更，跳过发送")
                    return
                text = GameReply.downed(self._get_user_name(event)).messages[0]
                await self._send_group_text(event, group, text, source)
            elif action == "start":
                await self.ai_start_game(event, expected_v2=v2_source)
            elif action == "join":
                await self.ai_join_game(event, expected_v2=v2_source)
            elif action == "status":
                await self.ai_check_status(event, expected_v2=v2_source)

        except Exception as e:
            logger.error(f"AI trigger execution failed: {e}")

    @filter.after_message_sent(priority=10)
    async def _on_message_sent(self, event: AstrMessageEvent):
        """只在原消息得到回复后执行该事件排队的操作。"""
        pending = [
            key
            for key, job in self.ai_trigger_queue.copy().items()
            if job["event_ref"]() is event and not job.get("scheduled")
        ]
        if not pending:
            return
        for key in pending:
            self.ai_trigger_queue[key]["scheduled"] = True
        try:
            await asyncio.sleep(self.ai_trigger_delay)
            for key in pending:
                await self._execute_ai_trigger(key)
        finally:
            for key in pending:
                self.ai_trigger_queue.pop(key, None)

    # ========== AI工具调用方法 ==========

    async def ai_start_game(
        self,
        event: AstrMessageEvent,
        bullets: int | None = None,
        *,
        expected_v2: qq_v2.V2Source | None = None,
    ):
        """AI启动游戏 - 供 AI 工具调用"""
        group, v2_source, hint = await self._resolve_target(event, expected_v2)
        if group is None:
            logger.warning(hint)
            return
        try:
            user_name = self._get_user_name(event)
            reply = await self._do_load_game(
                event, group, user_name, bullets, ai_mode=True, v2_source=v2_source
            )
            if reply.allow_panel and await self._send_panel(
                event, group, "\n".join(reply.messages)
            ):
                return
            for msg in reply.messages:
                await self._send_group_text(event, group, msg, v2_source)
        except Exception as e:
            logger.error(f"AI启动游戏失败: {e}")
            await self._send_group_text(
                event, group, "❌ 游戏启动失败，请重试", v2_source
            )

    async def ai_join_game(
        self, event: AstrMessageEvent, *, expected_v2: qq_v2.V2Source | None = None
    ):
        """AI参与游戏 - 供 AI 工具调用"""
        group, v2_source, hint = await self._resolve_target(event, expected_v2)
        if group is None:
            logger.warning(hint)
            return
        try:
            user_name = self._get_user_name(event)
            reply = await self._do_shoot_game(
                event, group, user_name, ai_mode=True, v2_source=v2_source
            )
            for msg in reply.messages:
                await self._send_group_text(event, group, msg, v2_source)
        except Exception as e:
            logger.error(f"AI参与游戏失败: {e}")
            await self._send_group_text(event, group, "❌ 操作失败，请重试", v2_source)

    async def ai_check_status(
        self, event: AstrMessageEvent, *, expected_v2: qq_v2.V2Source | None = None
    ):
        """AI查询游戏状态 - 供 AI 工具调用"""
        group, v2_source, hint = await self._resolve_target(event, expected_v2)
        if group is None:
            logger.warning(hint)
            return
        try:
            await self._send_group_text(event, group, self._do_status(group), v2_source)
        except Exception as e:
            logger.error(f"AI查询状态失败: {e}")
            await self._send_group_text(event, group, "❌ 查询失败，请重试", v2_source)

    async def terminate(self):
        """取消本次加载的任务并清理游戏状态。"""
        self._closed = True
        try:
            self._qq_round_ids.clear()
            # 先记录数量再清理
            num_games = len(self.group_games)
            num_configs = len(self.group_misfire)
            num_tasks = len(self.timeout_tasks)
            num_ai_triggers = len(self.ai_trigger_queue)

            # 取消所有超时任务
            for task in self.timeout_tasks.values():
                if not task.done():
                    task.cancel()

            # 清理游戏状态
            self.group_games.clear()
            self.group_misfire.clear()
            self.timeout_tasks.clear()
            self.ai_trigger_queue.clear()

            # 记录卸载日志
            logger.info(f"左轮手枪插件 v{self.plugin_version} 已安全卸载")
            logger.info(f"清理了 {num_games} 个游戏状态")
            logger.info(f"清理了 {num_configs} 个群配置")
            logger.info(f"取消了 {num_tasks} 个超时任务")
            logger.info(f"清理了 {num_ai_triggers} 个AI触发器")
        except Exception as e:
            logger.error(f"插件卸载失败: {e}")
            # 即使清理失败也不抛出异常，确保插件能够卸载
