import asyncio
import datetime
import json
import os
import random
from uuid import uuid4

import yaml

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, Star, StarTools

from .core.qq_official import (
    GameButtonFilter,
    GameGroup,
    bound_v2_group,
    build_panel_row,
    is_qq_group,
    is_qq_v2,
    panel_rejected,
    supports_game_buttons,
    uses_qqoffice,
    v2_event_data,
)
from .public_api import RevolverGameService, ServiceAPIVersionError
from .text_manager import TextManager

_FALLBACK_VERSION = "1.4.0"

QQOFFICE_PLUGIN = "astrbot_plugin_qqoffice_expand"
INSTALL_HINT = (
    "当前未发现已加载的 astrbot_plugin_qqoffice_expand，请检查安装与加载状态。\n"
    "插件地址：https://github.com/piexian/astrbot_plugin_qqoffice_expand"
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
        self._last_ban_error = ""  # 最近一次禁言失败的原因（供回复文案使用）

        self.qq_svc = None
        self._qq_bind_state = "unknown"

        # SDK v1 状态门面：同次加载返回同一对象
        self._public_service = RevolverGameService(self)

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

    # ========== SDK v1 公开接口 ==========

    def get_service(self, api_version: int = 1):
        """获取 SDK v1 状态服务；版本只接受整型 1。"""
        if type(api_version) is not int or api_version != 1:
            raise ServiceAPIVersionError("astrbot_plugin_rg2 仅支持整型 api_version=1")
        return self._public_service

    def qqoffice_dependency_status(self) -> dict:
        """读取当前注册表与服务状态，不触发绑定或网络请求。"""
        status, _ = self._probe_qqoffice()
        return status

    def _probe_qqoffice(self):
        status = {
            "available": False,
            "state": "unknown",
            "reason": "registry_unavailable",
            "activated": None,
            "has_instance": None,
            "api_supported": None,
            "version": None,
            "ready": None,
        }
        try:
            meta = self.context.get_registered_star(QQOFFICE_PLUGIN)
        except Exception:
            return status, None
        if meta is None:
            status.update(state="missing", reason="missing")
            return status, None
        star = meta.star_cls
        getter = getattr(star, "get_service", None)
        status.update(
            activated=bool(meta.activated),
            has_instance=star is not None,
            api_supported=callable(getter) if star is not None else None,
            version=getattr(meta, "version", None),
        )
        for unavailable, state in (
            (not meta.activated, "disabled"),
            (star is None, "no_instance"),
            (not callable(getter), "unsupported_api"),
        ):
            if unavailable:
                status.update(state=state, reason=state)
                return status, None
        try:
            service = getter(api_version=1)
        except Exception as exc:
            state = (
                "unsupported_version"
                if getattr(exc, "code", None) == "unsupported_version"
                else "bind_failed"
            )
            status.update(state=state, reason=state)
            return status, None
        try:
            provider_status = service.get_status()
            ready = provider_status["ready"] is True
        except Exception:
            status.update(state="bind_failed", reason="status_query_failed")
            return status, None
        bound = service is self.qq_svc
        status.update(
            available=ready and bound,
            ready=ready,
            state="bound" if ready and bound else "unbound" if ready else "unready",
            reason=None
            if ready and bound
            else "not_bound"
            if ready
            else provider_status.get("reason") or "provider_not_ready",
        )
        return status, service

    # ========== QQ 官机中台接入 ==========

    async def initialize(self):
        """尝试接入依赖但不阻塞本插件初始化。"""
        self._try_bind_qqoffice()
        self._public_service._set_state("ready")

    def _try_bind_qqoffice(self) -> bool:
        """只绑定注册表中当前且就绪的 SDK v1 服务。"""
        if self._public_service.state in ("closing", "closed"):
            return False
        status, service = self._probe_qqoffice()
        self._qq_bind_state = status["state"]
        if service is None or not status["ready"]:
            self.qq_svc = None
            if status["state"] in ("unsupported_api", "unsupported_version"):
                logger.warning("qqoffice_expand 不支持 SDK v1，请升级提供者")
            return False
        if status["available"]:
            return True
        self.qq_svc = service
        self._qq_bind_state = "bound"
        logger.info("已通过 SDK v1 接入 qqoffice_expand")
        return True

    @filter.on_plugin_loaded()
    async def _on_expand_loaded(self, metadata):
        """中台加载广播：晚于本插件加载时补绑"""
        if getattr(metadata, "name", "") == QQOFFICE_PLUGIN:
            self._try_bind_qqoffice()

    @filter.on_plugin_unloaded()
    async def _on_expand_unloaded(self, metadata):
        """中台卸载广播：解绑等待下次加载（幂等）。"""
        if getattr(metadata, "name", "") == QQOFFICE_PLUGIN:
            self.qq_svc = None
            self._qq_bind_state = "missing"
            logger.info("qqoffice_expand 已卸载，等待依赖重新加载")

    def _qq_gate(self, event: AstrMessageEvent) -> str | None:
        """AI 工具和走火设置只接受能绑定到本群的官机事件。"""
        if not (uses_qqoffice(event) or is_qq_v2(event)):
            return None
        _, hint = self._game_target(event)
        return hint or None

    def _qqoffice_hint(self) -> str | None:
        if self._try_bind_qqoffice():
            return None
        hints = {
            "disabled": "qqoffice_expand 已被禁用，请启用后再试。",
            "no_instance": "qqoffice_expand 当前没有可调用实例，请检查加载状态。",
            "unsupported_api": "qqoffice_expand 版本过旧，请升级到支持 SDK v1 的版本。",
            "unsupported_version": "qqoffice_expand 的 SDK 版本不兼容，请升级依赖插件。",
            "unready": "qqoffice_expand 尚未就绪或已关闭，请等待其完成加载。",
            "bind_failed": "qqoffice_expand 接入失败，请检查插件日志。",
        }
        return hints.get(self._qq_bind_state, INSTALL_HINT)

    def _view_for_event(self, event):
        """按原生事件的客户端绑定视图，缺少来源时不按实例名代发。"""
        if (
            self.qq_svc is None
            or not uses_qqoffice(event)
            or getattr(event, "bot", None) is None
        ):
            return None
        try:
            return self.qq_svc.for_event(event)
        except Exception as exc:
            logger.warning(f"绑定 qqoffice 来源视图失败: {exc}")
            return None

    def _delay_view_for(self, event):
        """为延迟行为（超时通知等）创建同身份长期视图。

        instance(platform_id) 视图跟随同机器人重载；改绑其他 AppID 后
        调用时明确失败，绝不自动换机器人或跨代次重试。非官机来源返回 None。
        """
        if self.qq_svc is None:
            return None
        try:
            view = self._view_for_event(event)
            if view is None:
                return None
            identity = view.prefix()
            delayed = self.qq_svc.instance(view.platform_id)
            if delayed.prefix() != identity:
                logger.warning("事件所属机器人已变更，跳过延迟发送")
                return None
            return delayed
        except Exception as e:
            logger.warning(f"创建官机延迟发送视图失败: {e}")
            return None

    def _game_target(self, event: AstrMessageEvent) -> tuple[GameGroup | None, str]:
        group_id = self._get_group_id(event)
        if not group_id:
            return None, "❌ 仅限群聊使用"
        if is_qq_v2(event):
            group = self._v2_group(event)
            if group is None:
                return None, "❌ 无法确认 QQ V2 群消息的机器人来源，请重新发送指令。"
            return group, ""
        if not uses_qqoffice(event):
            return GameGroup(group_id), ""
        if hint := self._qqoffice_hint():
            return None, hint

        view = self._view_for_event(event)
        platform_id = event.get_platform_id()
        if view is not None and platform_id and view.platform_id == platform_id:
            try:
                robot = view.robot_key
                group = GameGroup(
                    group_id, platform_id, robot.appid, robot.environment == "sandbox"
                )
                return group, ""
            except Exception as exc:
                logger.warning(f"核对 QQ 群来源身份失败: {exc}")
        return None, "❌ 无法确认 QQ 群消息的机器人来源，请重新发送指令。"

    def _v2_group(self, event: AstrMessageEvent) -> GameGroup | None:
        adapter = self.context.get_platform_inst(event.get_platform_id())
        return bound_v2_group(event, adapter)

    def _button_notice_group(self, event: AstrMessageEvent) -> GameGroup | None:
        """扩展不可用时，只允许宿主当前客户端在原群解释原因。"""
        platform_id = event.get_platform_id()
        adapter = self.context.get_platform_inst(platform_id)
        if (
            adapter is None
            or event.bot is None
            or adapter.get_client() is not event.bot
        ):
            return None
        return GameGroup(
            event.get_group_id(),
            platform_id,
            str(adapter.appid),
            event.bot.http.is_sandbox,
        )

    def _panel_data(self, group: GameGroup) -> dict:
        round_id = self._qq_round_ids.get(group, self._public_service.instance_id)
        return group.panel_data(round_id)

    async def _send_panel(
        self, event: AstrMessageEvent, group: GameGroup, text: str
    ) -> bool:
        if not supports_game_buttons(event) or not group.platform_id:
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
        if not supports_game_buttons(event) or not is_qq_group(event):
            return
        event.stop_event()
        member = event.get_sender_id()
        if is_qq_v2(event):
            data = v2_event_data(event)
            if event.message_obj.raw_message.get("t") != "INTERACTION_CREATE":
                return
            appid = data.get("application_id")
        else:
            raw = event.message_obj.raw_message
            if (
                getattr(raw, "scene", None) != "group"
                or not member
                or member != getattr(raw, "group_member_openid", None)
            ):
                return
            appid = getattr(raw, "application_id", None)
        if self._public_service.state in ("closing", "closed"):
            return
        group, hint = self._game_target(event)
        if group is None:
            if not uses_qqoffice(event) or self._qq_bind_state not in (
                "missing",
                "disabled",
                "no_instance",
                "unready",
            ):
                return
            group = self._button_notice_group(event)
            if group is None:
                return
        if appid and str(appid) != group.appid:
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
            msgs = await self._do_load_game(
                event, group, self._get_user_name(event), None
            )
        elif action == "rg2:shoot":
            msgs = await self._do_shoot_game(
                event, group, self._get_user_name(event), member
            )
        else:
            msgs = [self._do_status(group)]
        text = "\n".join(msgs)
        # 如果禁言期间新局已经开始，旧局的结果不能附带新局的按钮。
        round_changed = action == "rg2:shoot" and expected[
            "round_id"
        ] != self._qq_round_ids.get(group)
        if round_changed or not await self._send_panel(event, group, text):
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

    async def _get_group_role(self, event: AstrMessageEvent, user_id: str) -> str:
        """查询用户在群内的角色

        Returns:
            ``"owner"`` / ``"admin"`` / ``"member"``；获取失败返回 ""。
        """
        try:
            group_id = self._get_group_id(event)
            if not group_id:
                return ""
            # QQ 官机：群消息原始 payload 的 author.member_role 直接带角色
            if is_qq_v2(event):
                if self._v2_group(event) is None or user_id != event.get_sender_id():
                    return ""
                if event.message_obj.raw_message.get("t") == "INTERACTION_CREATE":
                    return ""
                author = v2_event_data(event).get("author")
                if isinstance(author, dict) and author.get("member_openid") == user_id:
                    return str(author.get("member_role") or "").lower()
                return ""
            if uses_qqoffice(event):
                raw = getattr(event.message_obj, "raw_message", None)
                raw_data = getattr(raw, "raw_data", {}) if raw else {}
                if isinstance(raw_data, dict):
                    author = raw_data.get("author", {})
                    if isinstance(author, dict):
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

    async def _is_group_admin(self, event: AstrMessageEvent) -> bool:
        """检查发送者是否是群主/管理员或 Bot 超管"""
        try:
            if is_qq_v2(event) and self._v2_group(event) is None:
                return False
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

    async def _is_user_bannable(self, event: AstrMessageEvent, user_id: str) -> bool:
        """检查用户是否可以被禁言（群主/管理员免疫）

        无法判断角色时（接口缺失/异常）默认可以禁言，避免游戏卡住。
        """
        role = await self._get_group_role(event, user_id)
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

    async def _ban_user(
        self,
        event: AstrMessageEvent,
        user_id: str,
        *,
        is_bannable: bool | None = None,
        qq_view=None,
    ) -> int:
        """禁言用户

        Args:
            event: 消息事件对象
            user_id: 要禁言的用户ID（QQ 官机为 member_openid）
            is_bannable: 预先计算的可禁言标志
            qq_view: 内置 QQ 官机的 expand 来源视图；V2 使用事件绑定的原生接口。

        Returns:
            禁言时长（秒），如果禁言失败返回 0
        """
        group_id = self._get_group_id(event)
        if not group_id:
            logger.warning("❌ 无法获取群ID，跳过禁言")
            return 0

        if is_bannable is None:
            is_bannable = await self._is_user_bannable(event, user_id)
        if not is_bannable:
            user_name = self._get_user_name(event)
            logger.info(f"⏭️ 用户 {user_name}({user_id}) 是管理员/群主，跳过禁言")
            return 0

        duration = random.randint(self.min_ban, self.max_ban)
        formatted_duration = self._format_ban_duration(duration)
        self._last_ban_error = ""

        v2 = is_qq_v2(event)
        if v2 or uses_qqoffice(event):
            if v2:
                if self._v2_group(event) is None or user_id != event.get_sender_id():
                    self._last_ban_error = "no_source"
                    return 0
            else:
                if self.qq_svc is None:
                    self._last_ban_error = "svc_missing"
                    logger.warning("官机中台未绑定，跳过禁言")
                    return 0
                if qq_view is None:
                    qq_view = self._view_for_event(event)
                if qq_view is None:
                    self._last_ban_error = "no_source"
                    logger.warning("无法绑定官机来源视图，跳过禁言（不换机器人重试）")
                    return 0
            try:
                logger.info(f"🎯 正在禁言用户 {user_id}，时长 {formatted_duration}")
                expire = (
                    datetime.datetime.now(datetime.timezone.utc)
                    + datetime.timedelta(seconds=duration)
                ).isoformat(timespec="seconds")
                if v2:
                    await event.qq.set_group_restrict_chat_setting(
                        group_id,
                        [
                            {
                                "op": "add",
                                "member_openid": user_id,
                                "mute_expire_at": expire,
                            }
                        ],
                    )
                else:
                    await qq_view.group.mute_member(group_id, user_id, expire)
                logger.info(
                    f"✅ 用户 {user_id} 在群 {group_id} 被禁言 {formatted_duration}"
                )
                return duration
            except Exception as e:
                logger.error(f"❌ QQ官机禁言用户失败: {e}", exc_info=True)
                # 区分失败原因：机器人没权限 / 对方是群主管理员（免疫）
                err = str(e)
                if v2 and getattr(e, "code", None) == "management_disabled":
                    self._last_ban_error = "management_disabled"
                elif v2 and (
                    isinstance(e, TimeoutError)
                    or getattr(e, "phase", None) == "result_unknown"
                ):
                    self._last_ban_error = "mute_unknown"
                elif "机器人不是群管理员" in err or ("机器人" in err and "权限" in err):
                    self._last_ban_error = "bot_admin"
                elif "群主" in err or "管理员" in err or "普通成员" in err:
                    self._last_ban_error = "target_immune"
                else:
                    self._last_ban_error = ""
                return 0
        try:
            if hasattr(event.bot, "set_group_ban"):
                logger.info(f"🎯 正在禁言用户 {user_id}，时长 {formatted_duration}")
                await event.bot.set_group_ban(
                    group_id=int(group_id), user_id=int(user_id), duration=duration
                )
                logger.info(
                    f"✅ 用户 {user_id} 在群 {group_id} 被禁言 {formatted_duration}"
                )
                return duration
            else:
                logger.error("❌ Bot 没有 set_group_ban 方法，无法禁言")
                logger.error("💡 提示：请检查机器人适配器是否支持禁言功能")
        except Exception as e:
            logger.error(f"❌ 禁言用户失败: {e}", exc_info=True)
            # 检查是否是权限问题
            error_msg = str(e).lower()
            if any(
                keyword in error_msg
                for keyword in ["permission", "权限", "privilege", "insufficient"]
            ):
                logger.error("🔐 权限不足：请检查机器人是否有群管理权限！")
                logger.error("💡 解决方法：将机器人设置为群管理员")

        return 0

    def _format_ban_failure(self) -> str:
        """根据最近一次禁言失败原因生成回复文案"""
        if self._last_ban_error == "mute_unknown":
            return "⚠️ 没有收到禁言确认，未重复禁言。"
        if self._last_ban_error == "management_disabled":
            return "⚠️ 禁言失败！QQ V2 适配器没有启用群管理写入。"
        if self._last_ban_error == "svc_missing":
            return "⚠️ 禁言失败！（需安装 qqoffice_expand 插件）"
        if self._last_ban_error == "no_source":
            return "⚠️ 禁言失败！（官机来源视图不可用，请稍后重试）"
        if self._last_ban_error == "target_immune":
            return "⚠️ 对方是群主/管理员，免疫禁言！"
        if self._last_ban_error == "bot_admin":
            return "⚠️ 禁言失败！（机器人需要群管理员权限）"
        return "⚠️ 禁言失败！"

    async def _send_group_text(
        self, event: AstrMessageEvent, group_id: str, text: str, qq_view=None
    ):
        """用本局的来源发送群通知，不更换机器人重试。"""
        try:
            if is_qq_v2(event):
                group = self._v2_group(event)
                if group is None or group.group_id != group_id:
                    logger.warning("QQ V2 群来源已变更，跳过群通知")
                    return
                await event.qq.send("group", group_id, text, markdown=False)
                return
            if uses_qqoffice(event):
                if qq_view is None:
                    logger.warning("官机通道无可用来源视图，跳过主动群消息")
                    return
                await qq_view.group.send(group_id, text)
                return
            if (
                event.get_message_type() != MessageType.GROUP_MESSAGE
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
    ) -> list[str]:
        """执行装填流程，返回应回复的消息列表。"""
        self._init_group(group.group_id)
        if group in self.group_games:
            return [f"💥 {user_name}，游戏还在进行中！"]

        bullet_count: int | None = None
        if requested is not None:
            max_allowed = (
                self.chamber_count - 1 if self.no_full_chamber else self.chamber_count
            )
            if 1 <= requested <= max_allowed:
                bullet_count = requested

        if bullet_count is not None:
            if not await self._is_group_admin(event):
                return [
                    f"😏 {user_name}，你又不是管理才不听你的！\n💡 请使用 /装填 进行随机装填"
                ]
            if group in self.group_games:
                return [f"💥 {user_name}，游戏还在进行中！"]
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
        self._start_timeout(event, group)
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
        return [body]

    async def _do_shoot_game(
        self,
        event: AstrMessageEvent,
        group: GameGroup,
        user_name: str,
        user_id: str,
        ai_mode: bool = False,
    ) -> list[str]:
        """执行开枪流程，返回应回复的消息列表。"""
        group_id = group.group_id
        self._init_group(group_id)
        game = self.group_games.get(group)
        if not game:
            return [f"⚠️ {user_name}，枪里没子弹！"]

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
            self._start_timeout(event, group)

        prefix = "AI: " if ai_mode else ""
        msgs: list[str] = []

        if hit:
            is_bannable = await self._is_user_bannable(event, user_id)
            if not is_bannable:
                logger.info(
                    f"⏭️ {prefix}用户 {user_name}({user_id}) 是管理员/群主，免疫中弹"
                )
                msgs.append(
                    f"💥 枪声炸响！\n😱 {user_name} 中弹倒地！\n⚠️ 管理员/群主免疫！"
                )
            else:
                ban_duration = await self._ban_user(
                    event, user_id, is_bannable=is_bannable
                )
                if ban_duration > 0:
                    ban_msg = f"🔇 禁言 {self._format_ban_duration(ban_duration)}"
                else:
                    ban_msg = self._format_ban_failure()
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
        return msgs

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
        group_id: str,
        user_name: str,
        user_id: int,
    ) -> str:
        """执行随机走火，返回回复文案。"""
        is_bannable = await self._is_user_bannable(event, user_id)
        if not is_bannable:
            logger.info(
                f"⏭️ 群 {group_id} 用户 {user_name}({user_id}) 是管理员/群主，免疫随机走火"
            )
            return f"💥 手枪走火！\n😱 {user_name} 不幸中弹！\n⚠️ 管理员/群主免疫！"
        ban_duration = await self._ban_user(event, user_id, is_bannable=is_bannable)
        if ban_duration > 0:
            ban_msg = f"🔇 禁言 {self._format_ban_duration(ban_duration)}！"
        else:
            ban_msg = self._format_ban_failure()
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
            group, hint = self._game_target(event)
            if group is None:
                yield event.plain_result(hint).use_markdown(False)
                return
            user_name = self._get_user_name(event)
            requested = self._parse_bullet_count(event.message_str or "")
            msgs = await self._do_load_game(
                event, group, user_name, requested, ai_mode=False
            )
            if await self._send_panel(event, group, "\n".join(msgs)):
                return
            for msg in msgs:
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
            group, hint = self._game_target(event)
            if group is None:
                yield event.plain_result(hint).use_markdown(False)
                return
            user_name = self._get_user_name(event)
            user_id = event.get_sender_id()
            for msg in await self._do_shoot_game(
                event, group, user_name, user_id, ai_mode=False
            ):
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
            group, hint = self._game_target(event)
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
            hint = self._qq_gate(event)
            if hint:
                yield event.plain_result(hint).use_markdown(False)
                return
            group_id = self._get_group_id(event)
            if not group_id:
                yield event.plain_result("❌ 仅限群聊使用")
                return

            # 检查群管理员权限
            if not await self._is_group_admin(event):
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
            hint = self._qq_gate(event)
            if hint:
                yield event.plain_result(hint).use_markdown(False)
                return
            group_id = self._get_group_id(event)
            if not group_id:
                yield event.plain_result("❌ 仅限群聊使用")
                return

            # 检查群管理员权限
            if not await self._is_group_admin(event):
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
            group_id = self._get_group_id(event)
            if group_id and self._check_misfire(group_id):
                hint = self._qq_gate(event)
                if hint:
                    yield event.plain_result(hint).use_markdown(False)
                    return
                user_name = self._get_user_name(event)
                user_id = event.get_sender_id()
                yield event.plain_result(
                    await self._do_misfire(event, group_id, user_name, user_id)
                ).use_markdown(False)
        except Exception as e:
            logger.error(f"随机走火监听失败: {e}")

    # ========== 辅助功能 ==========

    def _start_timeout(self, event: AstrMessageEvent, group: GameGroup):
        """超时任务固定本局所属的群和机器人身份。"""
        group_id = group.group_id
        if previous := self.timeout_tasks.get(group):
            previous.cancel()

        # 保存必要的信息用于超时回调；QQ 官机另固定同身份长期视图，
        # 超时通知不跨机器人/代次重试
        delay_view = self._delay_view_for(event)

        # 创建新的超时任务
        async def timeout_check():
            try:
                await asyncio.sleep(self.timeout)
                if group in self.group_games:
                    del self.group_games[group]

                    # 发送超时通知（跨平台）
                    try:
                        timeout_msg = self.text_manager.get_text("timeout")
                        await self._send_group_text(
                            event,
                            group_id,
                            f"⏰ {timeout_msg}\n⏱️ {self.timeout} 秒无人操作\n🏁 游戏已自动结束",
                            qq_view=delay_view,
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

    def _register_ai_trigger(self, action: str, event: AstrMessageEvent) -> str:
        """注册AI触发器等待事件

        Args:
            action: 操作类型
            event: 消息事件对象

        Returns:
            生成的唯一标识符
        """
        # 使用插件内部计数器生成一致的ID
        self.ai_trigger_counter += 1
        unique_id = f"trigger_{self.ai_trigger_counter}_{event.get_sender_id()}"

        logger.info(f"AI trigger registered: {unique_id}, action={action}")
        self.ai_trigger_queue[unique_id] = {
            "action": action,
            "event": event,
            "timestamp": datetime.datetime.now(),
        }

        return unique_id

    async def _execute_ai_trigger(self, unique_id: str):
        """执行AI触发的操作

        Args:
            unique_id: 唯一标识符
        """
        if unique_id not in self.ai_trigger_queue:
            return

        trigger_data = self.ai_trigger_queue.pop(unique_id)

        action = trigger_data["action"]
        event = trigger_data["event"]

        try:
            execution_time = datetime.datetime.now() - trigger_data["timestamp"]
            logger.info(
                f"Executing AI trigger: {unique_id}, action={action}, wait_time={execution_time.total_seconds():.1f}s"
            )

            if action == "start":
                await self.ai_start_game(event, None)
            elif action == "join":
                await self.ai_join_game(event)
            elif action == "status":
                await self.ai_check_status(event)

        except Exception as e:
            logger.error(f"AI trigger execution failed: {e}")

    @filter.on_decorating_result(priority=5)
    async def _on_decorating_result(self, event: AstrMessageEvent):
        """消息装饰钩子 - 标记AI消息即将发送

        Args:
            event: 消息事件对象
        """
        try:
            # 只记录有AI触发器待处理，但不执行
            if self.ai_trigger_queue:
                logger.info(
                    f"Decorating result, {len(self.ai_trigger_queue)} triggers pending"
                )
        except Exception as e:
            logger.error(f"Decorating result hook failed: {e}")

    @filter.after_message_sent(priority=10)
    async def _on_message_sent(self, event: AstrMessageEvent):
        """消息发送后钩子 - 执行待处理的AI触发器

        Args:
            event: 消息事件对象
        """
        try:
            # 执行最早的待处理触发器
            if self.ai_trigger_queue:
                # 获取最早的触发器
                oldest_id = min(
                    self.ai_trigger_queue.keys(),
                    key=lambda k: self.ai_trigger_queue[k]["timestamp"],
                )

                logger.info(f"Message sent, executing AI trigger: {oldest_id}")

                # 使用配置的延迟时间
                delay = self.ai_trigger_delay
                logger.info(f"Waiting {delay}s before executing")
                await asyncio.sleep(delay)
                await self._execute_ai_trigger(oldest_id)

        except Exception as e:
            logger.error(f"Message sent hook failed: {e}")

    # ========== AI工具调用方法 ==========

    async def ai_start_game(self, event: AstrMessageEvent, bullets: int | None = None):
        """AI启动游戏 - 供 AI 工具调用"""
        group, hint = self._game_target(event)
        if group is None:
            logger.warning(hint)
            return
        group_id = group.group_id
        try:
            user_name = self._get_user_name(event)
            msgs = await self._do_load_game(
                event, group, user_name, bullets, ai_mode=True
            )
            if await self._send_panel(event, group, "\n".join(msgs)):
                return
            view = self._delay_view_for(event)
            for msg in msgs:
                await self._send_group_text(event, group_id, msg, qq_view=view)
        except Exception as e:
            logger.error(f"AI启动游戏失败: {e}")
            view = self._delay_view_for(event)
            await self._send_group_text(
                event, group_id, "❌ 游戏启动失败，请重试", qq_view=view
            )

    async def ai_join_game(self, event: AstrMessageEvent):
        """AI参与游戏 - 供 AI 工具调用"""
        group, hint = self._game_target(event)
        if group is None:
            logger.warning(hint)
            return
        group_id = group.group_id
        try:
            user_name = self._get_user_name(event)
            user_id = event.get_sender_id()
            view = self._delay_view_for(event)
            for msg in await self._do_shoot_game(
                event, group, user_name, user_id, ai_mode=True
            ):
                await self._send_group_text(event, group_id, msg, qq_view=view)
        except Exception as e:
            logger.error(f"AI参与游戏失败: {e}")
            view = self._delay_view_for(event)
            await self._send_group_text(
                event, group_id, "❌ 操作失败，请重试", qq_view=view
            )

    async def ai_check_status(self, event: AstrMessageEvent):
        """AI查询游戏状态 - 供 AI 工具调用"""
        group, hint = self._game_target(event)
        if group is None:
            logger.warning(hint)
            return
        group_id = group.group_id
        try:
            view = self._delay_view_for(event)
            await self._send_group_text(
                event, group_id, self._do_status(group), qq_view=view
            )
        except Exception as e:
            logger.error(f"AI查询状态失败: {e}")
            view = self._delay_view_for(event)
            await self._send_group_text(
                event, group_id, "❌ 查询失败，请重试", qq_view=view
            )

    async def terminate(self):
        """释放依赖、游戏与超时任务，关闭本次加载的公开服务。"""
        self._public_service._set_state("closing")
        try:
            self.qq_svc = None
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
        finally:
            # 公开门面永久失效；get_status 仍可查询诊断
            self._public_service._set_state("closed")
