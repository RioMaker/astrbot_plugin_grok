"""Grok AI 全能助手（UUAPI 版）——AstrBot 插件入口。

能力：文生图、图生图、图生视频、Grok 对话（可选联网），
全部通过 UUAPI（OpenAI 兼容网关）调用，并可通过 LLM Tool 被聊天模型直接调用。

设计要点：

* **权限**：默认仅管理员可用（``access.permission_mode``），群白名单留空 = 全开。
* **成本管控**：按人/群分别配置调用次数窗口、成功配额窗口、冷却时间，
  另加每日/每月/累计总次数与并发上限（见 ``quota.py``）。
* **异步生成**：图片与视频都在后台完成，工具调用立即返回受理结果，
  避免 AstrBot 默认 60 秒工具超时把长任务打断。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # AstrBot 运行时
    from astrbot.api import AstrBotConfig, logger
    from astrbot.api.event import AstrMessageEvent, MessageChain, filter
    from astrbot.api.star import Context, Star
except ImportError:  # pragma: no cover - 仅便于在无 AstrBot 环境下静态检查
    AstrBotConfig = dict  # type: ignore[assignment,misc]
    Context = object  # type: ignore[assignment,misc]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None, config: Any = None) -> None:
            self.context = context

    class AstrMessageEvent:  # type: ignore[no-redef]
        pass

    class MessageChain:  # type: ignore[no-redef]
        pass

    filter = None  # type: ignore[assignment]
    logger = None  # type: ignore[assignment]

import importlib

try:
    _comp = importlib.import_module("astrbot.api.message_components")
except ImportError:  # pragma: no cover - 组件模块缺失时降级为纯文本
    _comp = None

from .config import (
    DEFAULT_BASE_URL,
    DEFAULT_CHAT_MODEL,
    DEFAULT_EDIT_MODEL,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_VIDEO_MODEL,
    as_bool,
    as_float,
    as_int,
    as_str,
    get_config,
    normalize_base_url,
    normalize_timezone,
    resolve_secret,
)
from .errors import ConfigurationError, GrokSuiteError, MediaError, QuotaDenied
from .jobs import JobSpec, MediaJobManager
from .media import (
    DEFAULT_IMAGE_SIZE,
    DEFAULT_VIDEO_SIZE,
    collect_sources,
    event_plain_text,
    find_count,
    find_duration,
    find_size,
    parse_size,
)
from .permissions import MODE_ADMIN, AccessDecision, AccessPolicy
from .quota import (
    ActionPolicy,
    AttemptCap,
    QuotaEngine,
    Reservation,
    SuccessCap,
)
from .storage import MediaStore
from .uuapi import UUAPIClient

PLUGIN_NAME = "astrbot_plugin_grok_uuapi"

#: 成本动作标识
ACTION_IMAGE = "image"
ACTION_EDIT = "edit"
ACTION_VIDEO = "video"
ACTION_CHAT = "chat"
ACTION_LABELS = {
    ACTION_IMAGE: "文生图",
    ACTION_EDIT: "图生图",
    ACTION_VIDEO: "生视频",
    ACTION_CHAT: "对话",
}
ALL_ACTIONS = (ACTION_IMAGE, ACTION_EDIT, ACTION_VIDEO, ACTION_CHAT)


def _component(name: str) -> Any:
    """按需解析消息组件类。

    使用延迟导入而不是模块级导入：这样组件模块缺失（或测试替身注入较晚）时
    插件仍能加载，只是无法发送富媒体，而不会在 import 阶段整体失败。
    """

    module = _comp if _comp is not None else _components_module()
    return getattr(module, name, None) if module is not None else None


def _components_module() -> Any:
    """惰性导入消息组件模块，失败时返回 ``None``。"""

    global _comp
    if _comp is None:
        try:
            _comp = importlib.import_module("astrbot.api.message_components")
        except ImportError:
            return None
    return _comp


def _sha(text: str, length: int = 10) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:length]


# ----------------------------------------------------------------------
# 事件快照
# ----------------------------------------------------------------------
@dataclass(slots=True)
class FrozenEvent:
    """平台无关的事件快照。

    后台任务在原始事件生命周期结束后仍要发送结果，因此把发送通道、
    发起人和会话来源在受理时冻结下来。
    """

    user_id: str
    group_id: str
    platform: str
    unified_msg_origin: str
    sender_id: str
    is_admin: bool

    @classmethod
    def capture(cls, event: Any) -> FrozenEvent:
        platform = "unknown"
        getter = getattr(event, "get_platform_name", None)
        if callable(getter):
            with contextlib.suppress(Exception):
                platform = str(getter() or "unknown")
        sender_raw = ""
        sender_getter = getattr(event, "get_sender_id", None)
        if callable(sender_getter):
            with contextlib.suppress(Exception):
                sender_raw = str(sender_getter() or "")
        group_raw = ""
        group_getter = getattr(event, "get_group_id", None)
        if callable(group_getter):
            with contextlib.suppress(Exception):
                group_raw = str(group_getter() or "")
        return cls(
            user_id=f"{platform}:{sender_raw}" if sender_raw else f"{platform}:unknown",
            group_id=f"{platform}:{group_raw}" if group_raw else "",
            platform=platform,
            unified_msg_origin=str(getattr(event, "unified_msg_origin", "") or ""),
            sender_id=sender_raw,
            is_admin=is_admin_event(event),
        )


def is_admin_event(event: Any) -> bool:
    """尽力判断发起人是否为 AstrBot 管理员。

    AstrBot 的权限装饰器只对 ``@filter.command`` 生效，LLM Tool 没有对应装饰器，
    因此必须在处理函数内部自行判断。这里对多种可能的实现都做兼容。
    """

    checker = getattr(event, "is_admin", None)
    if callable(checker):
        with contextlib.suppress(Exception):
            return bool(checker())
    role = getattr(event, "role", None)
    if isinstance(role, str) and role.strip():
        return role.strip().casefold() in {"admin", "owner", "administrator"}
    return False


@dataclass(slots=True)
class PendingJob:
    """一次后台生成的可变状态。"""

    spec: JobSpec
    action: str
    plan: dict[str, Any] = field(default_factory=dict)


class GrokSuitePlugin(Star):
    """Grok AI 全能助手（UUAPI）。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config: dict[str, Any] = dict(config or {})
        self.plugin_dir = Path(__file__).resolve().parent
        self.data_dir = self._resolve_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.store = MediaStore(
            self.data_dir,
            retention_days=self._int("storage", "retention_days", default=7, minimum=0),
        )
        self.store.ensure_dirs()
        self.quota = QuotaEngine(
            self.data_dir / "quota.sqlite3",
            timezone_offset=normalize_timezone(self._get("limits", "timezone_offset")),
            policies=self._build_policies(),
            bypass=lambda: False,
        )
        self.jobs = MediaJobManager(limit_getter=self._global_concurrency)
        self._started_at = time.time()
        self._counter = 0

    # ------------------------------------------------------------------
    # 初始化辅助
    # ------------------------------------------------------------------
    def _resolve_data_dir(self) -> Path:
        for module_name, attr in (
            ("astrbot.core.utils.astrbot_plugin_data_path", "get_astrbot_plugin_data_path"),
            ("astrbot.core.utils.astrbot_path", "get_astrbot_plugin_data_path"),
            ("astrbot.core.utils.astrbot_path", "get_astrbot_data_path"),
        ):
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                continue
            getter = getattr(module, attr, None)
            if not callable(getter):
                continue
            try:
                base = Path(str(getter()))
            except Exception:
                continue
            if attr == "get_astrbot_data_path":
                return base / "plugin_data" / PLUGIN_NAME
            return base / PLUGIN_NAME
        return self.plugin_dir / "data"

    def _get(self, *path: str, default: Any = None) -> Any:
        return get_config(self.config, *path, default=default)

    def _bool(self, *path: str, default: bool = False) -> bool:
        return as_bool(self._get(*path, default=default), default)

    def _int(self, *path: str, default: int, minimum: int | None = None) -> int:
        return as_int(self._get(*path, default=default), default, minimum=minimum)

    def _float(self, *path: str, default: float, minimum: float | None = None) -> float:
        return as_float(self._get(*path, default=default), default, minimum=minimum)

    def _str(self, *path: str, default: str = "") -> str:
        return as_str(self._get(*path, default=default), default)

    def _build_policies(self) -> dict[str, ActionPolicy]:
        """从配置构建限流策略。

        关键约定：**如果用户已经在界面上编辑过某个能力的限额小节，就以该小节
        的内容为准，缺什么字段就用宽松默认值（0 = 不限制）**；只有当整个小节
        完全不存在（全新安装）时才套用 WebUI schema 里的保守默认值。

        这样既能让 WebUI 生成安全的首装配置，又不会出现"用户明明把冷却改成 0，
        却因为另一个字段缺失而被插件内部默认值拦住"的情况。
        """

        # 全新安装（limits 小节完全不存在）时的保守默认值。
        fallback: dict[str, dict[str, float]] = {
            ACTION_IMAGE: {
                "cost": 1.0,
                "user_cooldown": 30,
                "group_cooldown": 10,
                "user_attempts": 5,
                "user_attempt_window": 600,
                "group_attempts": 20,
                "group_attempt_window": 600,
                "user_quota": 5.0,
                "user_quota_window": 3600,
                "group_quota": 20.0,
                "group_quota_window": 3600,
                "daily_limit": 200.0,
                "monthly_limit": 3000.0,
                "total_limit": 0.0,
                "user_concurrency": 1,
                "group_concurrency": 2,
                "global_concurrency": 3,
            },
            ACTION_EDIT: {
                "cost": 1.5,
                "user_cooldown": 45,
                "group_cooldown": 15,
                "user_attempts": 3,
                "user_attempt_window": 600,
                "group_attempts": 10,
                "group_attempt_window": 600,
                "user_quota": 5.0,
                "user_quota_window": 3600,
                "group_quota": 15.0,
                "group_quota_window": 3600,
                "daily_limit": 100.0,
                "monthly_limit": 1500.0,
                "total_limit": 0.0,
                "user_concurrency": 1,
                "group_concurrency": 1,
                "global_concurrency": 3,
            },
            ACTION_VIDEO: {
                "cost": 10.0,
                "user_cooldown": 300,
                "group_cooldown": 120,
                "user_attempts": 2,
                "user_attempt_window": 3600,
                "group_attempts": 5,
                "group_attempt_window": 3600,
                "user_quota": 20.0,
                "user_quota_window": 86400,
                "group_quota": 50.0,
                "group_quota_window": 86400,
                "daily_limit": 60.0,
                "monthly_limit": 600.0,
                "total_limit": 0.0,
                "user_concurrency": 1,
                "group_concurrency": 1,
                "global_concurrency": 1,
            },
            ACTION_CHAT: {
                "cost": 0.2,
                "user_cooldown": 5,
                "group_cooldown": 3,
                "user_attempts": 30,
                "user_attempt_window": 600,
                "group_attempts": 100,
                "group_attempt_window": 600,
                "user_quota": 20.0,
                "user_quota_window": 3600,
                "group_quota": 60.0,
                "group_quota_window": 3600,
                "daily_limit": 100.0,
                "monthly_limit": 2000.0,
                "total_limit": 0.0,
                "user_concurrency": 0,
                "group_concurrency": 0,
                "global_concurrency": 0,
            },
        }
        permissive = {key: 0.0 for key in fallback[ACTION_IMAGE]}
        permissive["cost"] = 0.0

        shared_daily = self._float("limits", "daily_limit", default=200.0, minimum=0.0)
        shared_monthly = self._float(
            "limits", "monthly_limit", default=3000.0, minimum=0.0
        )
        shared_total = self._float("limits", "total_limit", default=0.0, minimum=0.0)

        policies: dict[str, ActionPolicy] = {}
        for action in ALL_ACTIONS:
            base = ("limits", action)
            section = self._get("limits", action)
            fresh = not isinstance(section, dict)
            defaults = fallback[action] if fresh else permissive

            def number(key: str, *, cost: bool = False) -> float:
                value = self._float(*base, key, default=defaults[key], minimum=0.0)
                if cost and value <= 0:
                    return 1.0
                return value

            policies[action] = ActionPolicy(
                cost=number("cost", cost=True),
                user_cooldown=number("user_cooldown"),
                group_cooldown=number("group_cooldown"),
                user_attempts=AttemptCap(
                    limit=int(number("user_attempts")),
                    window_seconds=number("user_attempt_window"),
                ),
                group_attempts=AttemptCap(
                    limit=int(number("group_attempts")),
                    window_seconds=number("group_attempt_window"),
                ),
                user_success=SuccessCap(
                    limit=number("user_quota"),
                    window_seconds=number("user_quota_window"),
                ),
                group_success=SuccessCap(
                    limit=number("group_quota"),
                    window_seconds=number("group_quota_window"),
                ),
                # 每日/每月/累计上限是「全局总成本」口径，统一取 limits 下的共享值，
                # 避免每个能力各有一套日限额互相叠加、让人算不清总账。
                daily_limit=shared_daily,
                monthly_limit=shared_monthly,
                total_limit=shared_total,
                user_concurrency=int(number("user_concurrency")),
                group_concurrency=int(number("group_concurrency")),
                global_concurrency=int(number("global_concurrency")),
            )
        return policies

    # ------------------------------------------------------------------
    # AstrBot 生命周期
    # ------------------------------------------------------------------
    async def initialize(self) -> None:
        if self._bool("storage", "cleanup_on_start", default=True):
            await asyncio.to_thread(self.store.cleanup)
        cutoff = time.time() - self._int(
            "storage", "event_retention_days", default=60, minimum=1
        ) * 86400
        with contextlib.suppress(Exception):
            removed = self.quota.purge_before(cutoff)
            if removed:
                self._log("info", "已清理 %d 条过期配额记录。", removed)
        self._log(
            "info",
            "Grok 助手已加载：数据目录 %s，权限模式 %s，群白名单 %s 个。",
            self.data_dir,
            self._str("access", "permission_mode", default=MODE_ADMIN),
            len(self._string_list("access", "group_whitelist")),
        )

    async def terminate(self) -> None:
        await self.jobs.shutdown()
        self.quota.close()

    @staticmethod
    def _log(level: str, message: str, *args: object) -> None:
        if logger is None:
            return
        getattr(logger, level, logger.info)(f"[grok_uuapi] {message}", *args)

    def _string_list(self, *path: str) -> list[str]:
        from .config import as_string_list

        return as_string_list(self._get(*path, default=[]))

    # ------------------------------------------------------------------
    # 客户端
    # ------------------------------------------------------------------
    def _client(self) -> UUAPIClient:
        base_url = normalize_base_url(
            self._get("api", "base_url", default=DEFAULT_BASE_URL)
        )
        api_key = resolve_secret(self._get("api", "api_key", default=""), label="UUAPI API Key")
        extra_headers: dict[str, str] = {}
        raw_headers = self._str("api", "extra_headers", default="")
        if raw_headers:
            import json

            with contextlib.suppress(json.JSONDecodeError, TypeError):
                parsed = json.loads(raw_headers)
                if isinstance(parsed, dict):
                    extra_headers = {str(k): str(v) for k, v in parsed.items()}
        return UUAPIClient(
            base_url=base_url,
            api_key=api_key,
            user_agent=self._str("api", "user_agent", default=f"{PLUGIN_NAME}/1.0.1"),
            image_timeout=self._float("api", "image_timeout", default=180.0, minimum=15.0),
            video_timeout=self._float("api", "video_timeout", default=600.0, minimum=30.0),
            chat_timeout=self._float("api", "chat_timeout", default=90.0, minimum=10.0),
            max_media_mb=self._int("api", "max_media_mb", default=60, minimum=1),
            edit_image_field=self._str("api", "edit_image_field", default="image"),
            extra_headers=extra_headers,
        )

    def _model(self, action: str) -> str:
        key = {
            ACTION_IMAGE: "image_model",
            ACTION_EDIT: "edit_model",
            ACTION_VIDEO: "video_model",
            ACTION_CHAT: "chat_model",
        }[action]
        defaults = {
            ACTION_IMAGE: DEFAULT_IMAGE_MODEL,
            ACTION_EDIT: DEFAULT_EDIT_MODEL,
            ACTION_VIDEO: DEFAULT_VIDEO_MODEL,
            ACTION_CHAT: DEFAULT_CHAT_MODEL,
        }
        return self._str("api", key, default=defaults[action])

    # ------------------------------------------------------------------
    # 准入
    # ------------------------------------------------------------------
    def _access(self, event: Any, *, is_admin: bool | None = None) -> AccessDecision:
        admin = is_admin_event(event) if is_admin is None else is_admin
        policy = AccessPolicy.from_config(
            self.config,
            is_admin=admin,
            mode=self._str("access", "permission_mode", default=MODE_ADMIN),
            group_whitelist=self._get("access", "group_whitelist", default=[]),
            group_blacklist=self._get("access", "group_blacklist", default=[]),
            user_whitelist=self._get("access", "user_whitelist", default=[]),
            user_blacklist=self._get("access", "user_blacklist", default=[]),
            admin_bypass=self._bool("access", "admin_bypass", default=True),
            allow_private=self._bool("access", "allow_private", default=True),
        )
        sender = ""
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            with contextlib.suppress(Exception):
                sender = str(getter() or "")
        group = ""
        group_getter = getattr(event, "get_group_id", None)
        if callable(group_getter):
            with contextlib.suppress(Exception):
                group = str(group_getter() or "")
        return policy.evaluate(sender, group)

    def _quota_bypass(self, event: Any, *, is_admin: bool | None = None) -> bool:
        """管理员是否跳过限流。

        注意语义：管理员跳过的是「配额与冷却」，**全局并发上限依然生效**——
        并发上限保护的是上游和内存，不应该被任何人绕过。
        因此这里不禁用整个引擎的 check，而是让配额上限对该次请求视为 0。
        """

        admin = is_admin_event(event) if is_admin is None else is_admin
        return admin and self._bool("access", "admin_bypass", default=True)

    def _check_quota(self, action: str, frozen: FrozenEvent, *, bypass: bool) -> None:
        """按请求计算生效策略后再校验限流。

        管理员走 ``check_concurrency_only``：只保留全局并发上限，
        跳过配额、冷却与窗口限制。
        """

        if bypass:
            self.quota.check_concurrency_only(action, frozen.user_id, frozen.group_id)
        else:
            self.quota.check(action, frozen.user_id, frozen.group_id)

    def _global_concurrency(self) -> int:
        """当前生效的全局并发上限。

        各能力可以各自配置，实际生效值取它们之中最严格的一个（忽略 0=不限）。
        全部为 0 时返回 0，表示不限制。
        """

        limits = [
            policy.global_concurrency
            for policy in self.quota.policies.values()
            if policy.global_concurrency > 0
        ]
        return min(limits) if limits else 0

    def _config_error(self) -> str:
        """返回配置错误的提示文案；配置正常时返回空串。"""

        try:
            self._client()
        except ConfigurationError as exc:
            return exc.public_message
        return ""

    def _check_quota(self, action: str, frozen: FrozenEvent, *, bypass: bool) -> None:
        """校验限流。

        管理员走 :meth:`QuotaEngine.check_concurrency_only`：只保留全局并发上限，
        跳过配额、冷却与窗口限制——并发保护的是上游与内存，不应被任何身份绕过。
        """

        if bypass:
            self.quota.check_concurrency_only(action, frozen.user_id, frozen.group_id)
        else:
            self.quota.check(action, frozen.user_id, frozen.group_id)

    def _precheck(self, event: Any, action: str) -> tuple[FrozenEvent | None, str]:
        """工具/指令的统一预检：配置、权限、白名单、配额。"""

        message = self._config_error()
        if message:
            return None, message
        decision = self._access(event)
        if not decision.allowed:
            return None, decision.message
        frozen = FrozenEvent.capture(event)
        try:
            self._check_quota(
                action,
                frozen,
                bypass=self._quota_bypass(event, is_admin=frozen.is_admin),
            )
        except QuotaDenied as exc:
            return None, exc.public_message
        return frozen, ""

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------
    def _build_chain(self, *, mention: str, text: str, paths: list[Path]) -> Any:
        """组装一条消息链（``MessageChain`` 或组件列表）。

        返回 ``MessageChain`` 以便直接交给 ``context.send_message``；
        若组件模块不可用则退化成纯文本字符串。
        """

        parts: list[Any] = []
        at_cls = _component("At")
        if mention and at_cls is not None:
            with contextlib.suppress(Exception):
                parts.append(at_cls(qq=mention))
        plain_cls = _component("Plain")
        if text:
            if plain_cls is None:  # pragma: no cover - 组件缺失时降级
                return text
            parts.append(plain_cls(text))
        image_cls = _component("Image")
        video_cls = _component("Video")
        for path in paths:
            is_video = path.suffix.casefold() in {".mp4", ".webm", ".mov", ".m4v"}
            try:
                if is_video and video_cls is not None:
                    parts.append(video_cls.fromFileSystem(path=str(path)))
                elif not is_video and image_cls is not None:
                    parts.append(image_cls.fromFileSystem(str(path)))
            except Exception:
                self._log("warning", "无法把 %s 组装成消息组件。", path.name)
        try:
            message = MessageChain()
            for part in parts:
                message.chain.append(part)
            return message
        except Exception:  # pragma: no cover - MessageChain 不可用时退回列表
            return parts

    async def _deliver(
        self,
        spec: JobSpec,
        *,
        text: str,
        paths: list[Path] | None = None,
        mention: bool = True,
    ) -> bool:
        """向受理时记录的会话来源发送结果。返回是否发送成功。"""

        files = [Path(p) for p in (paths or []) if Path(p).is_file()]
        chain = self._build_chain(
            mention=spec.user_id.split(":")[-1] if mention else "",
            text=text,
            paths=files,
        )
        sender = getattr(self.context, "send_message", None)
        if not callable(sender):
            self._log("warning", "当前 AstrBot 上下文不支持主动发送。")
            return False
        if spec.unified_msg_origin and await self._send_with(
            sender, spec.unified_msg_origin, chain, files
        ):
            return True
        # 部分适配器的 unified_msg_origin 平台名与 metadata 平台名不一致，
        # 用平台名重试一次。
        umo = spec.unified_msg_origin or ""
        platform, _, rest = umo.partition(":")
        message_type, _, session_id = rest.partition(":")
        if platform and message_type and session_id:
            alt = f"{spec.platform}:{message_type}:{session_id}"
            if alt != umo and await self._send_with(sender, alt, chain, files):
                return True
        # 最后的兜底：至少把文字送达。
        if umo and text and await self._send_with(sender, umo, text, []):
            return True
        self._log(
            "warning", "任务 %s 的结果未能发送到 %s。", spec.job_id, spec.unified_msg_origin
        )
        return False

    @staticmethod
    async def _send_with(
        sender: Any, umo: str, chain: Any, files: list[Path]
    ) -> bool:
        """发送一条消息链；富媒体失败时退回逐文件发送。"""

        try:
            await sender(umo, chain)
            return True
        except Exception:
            if not files:
                return False
        image_cls = _component("Image")
        video_cls = _component("Video")
        for path in files:
            is_video = path.suffix.casefold() in {".mp4", ".webm", ".mov", ".m4v"}
            try:
                if is_video and video_cls is not None:
                    message = MessageChain()
                    message.chain.append(video_cls.fromFileSystem(path=str(path)))
                    await sender(umo, message)
                elif not is_video and image_cls is not None:
                    await sender(umo, MessageChain().file_image(str(path)))
                else:
                    return False
            except Exception:
                return False
        return True

    # ------------------------------------------------------------------
    # 后台生成
    # ------------------------------------------------------------------
    def _new_job(self, frozen: FrozenEvent, action: str) -> JobSpec:
        self._counter += 1
        return JobSpec(
            job_id=f"{action}-{int(time.time()):d}-{self._counter:03d}",
            user_id=frozen.user_id,
            group_id=frozen.group_id,
            unified_msg_origin=frozen.unified_msg_origin,
            action=action,
            prompt="",
        )

    def _start_media_job(
        self,
        frozen: FrozenEvent,
        item: PendingJob,
    ) -> str:
        self.jobs.spawn(item.spec, self._run_media_job)
        return item.spec.job_id

    def _refresh_policies(self) -> None:
        """把最新配置同步进配额引擎（重载配置后即时生效）。"""

        self.quota.reconfigure(
            timezone_offset=normalize_timezone(self._get("limits", "timezone_offset")),
            policies=self._build_policies(),
        )

    async def _reserve(
        self, spec: JobSpec, action: str, *, skip_limits: bool = False
    ) -> Reservation | None:
        """占位并计费。被拒时通过会话通知用户并返回 ``None``。"""

        try:
            self._refresh_policies()
            return await self.quota.reserve(
                action, spec.user_id, spec.group_id, skip_limits=skip_limits
            )
        except QuotaDenied as exc:
            await self._deliver(spec, text=f"❌ {exc.public_message}", mention=True)
            return None

    async def _run_media_job(self, spec: JobSpec) -> None:
        """后台生成主流程：预占额度 -> 调接口 -> 落盘 -> 发送。"""

        action = spec.action
        reservation = await self._reserve(
            spec, action, skip_limits=bool(spec.extra.get("skip_limits"))
        )
        if reservation is None:
            return
        started = time.monotonic()
        committed = False
        try:
            client = self._client()
            prompt = str(spec.extra.get("prompt") or spec.prompt)
            sources = list(spec.extra.get("sources") or [])
            size = str(spec.extra.get("size") or "")
            count = int(spec.extra.get("count") or 1)
            duration = int(spec.extra.get("duration") or 0)

            if action == ACTION_VIDEO:
                content = await client.generate_video(
                    model=self._model(ACTION_VIDEO),
                    prompt=prompt,
                    sources=sources,
                    size=size or DEFAULT_VIDEO_SIZE,
                    duration=duration,
                )
                media_type = client.detect_media_type(content, "video/mp4")
                path = await asyncio.to_thread(
                    self.store.save,
                    content,
                    media_type,
                    stem=f"video_{spec.job_id}",
                )
                paths = [path]
            else:
                if action == ACTION_EDIT and sources:
                    results = await client.edit_image(
                        model=self._model(ACTION_EDIT),
                        prompt=prompt,
                        sources=sources,
                        size=size,
                        n=count,
                    )
                else:
                    results = await client.generate_image(
                        model=self._model(ACTION_IMAGE),
                        prompt=prompt,
                        size=size or DEFAULT_IMAGE_SIZE,
                        n=count,
                    )
                paths = []
                for index, result in enumerate(results, start=1):
                    saved = await asyncio.to_thread(
                        self.store.save,
                        result.content,
                        result.media_type,
                        stem=f"{spec.job_id}_{index}",
                    )
                    paths.append(saved)

            # 上游成功即计费：先提交配额，再尝试发送。
            await self.quota.commit(reservation)
            committed = True

            elapsed = time.monotonic() - started
            backend = "视频" if action == ACTION_VIDEO else "图片"
            caption = (
                f"✅ {backend}已生成（任务 {spec.job_id}）\n"
                f"模型：{self._model(action)}｜尺寸：{size or '默认'}｜"
                f"耗时：{elapsed:.1f} 秒"
            )
            delivered = await self._deliver(spec, text=caption, paths=paths)
            if not delivered:
                self._log(
                    "warning",
                    "任务 %s 已生成但发送失败（%s）。",
                    spec.job_id,
                    spec.unified_msg_origin,
                )
        except asyncio.CancelledError:
            if not committed:
                await self.quota.void(reservation, reason="cancelled")
            raise
        except GrokSuiteError as exc:
            if not committed:
                await self.quota.void(reservation, reason="upstream_error")
            self._log("warning", "任务 %s 失败：%s（%s）", spec.job_id, exc.public_message, exc.detail)
            await self._deliver(spec, text=f"❌ {exc.public_message}")
        except Exception:
            if not committed:
                await self.quota.void(reservation, reason="unexpected")
            self._log("exception", "任务 %s 出现未预期异常。", spec.job_id)
            await self._deliver(spec, text="❌ 生成过程中出现内部错误，请查看 AstrBot 日志。")

    # ------------------------------------------------------------------
    # 生成入口（命令与工具共用）
    # ------------------------------------------------------------------
    async def _submit_image(
        self,
        event: Any,
        *,
        prompt: str,
        size: str = "",
        count: int = 1,
        source: str,
    ) -> str:
        action = ACTION_IMAGE
        # 先做权限与配置预检，避免为无权用户白白读取并上传图片。
        message = self._config_error()
        if message:
            return f"❌ {message}"
        decision = self._access(event)
        if not decision.allowed:
            return f"❌ {decision.message}"
        sources: list[tuple[str, bytes, str]] = []
        if self._bool("generation", "enable_image_edit", default=True):
            try:
                sources = await collect_sources(
                    event,
                    max_images=self._int("generation", "max_reference_images", default=2, minimum=0),
                    max_bytes=self._int("generation", "max_image_size_mb", default=12, minimum=1)
                    * 1024
                    * 1024,
                )
            except MediaError as exc:
                return f"❌ {exc.public_message}"
        if sources:
            action = ACTION_EDIT

        frozen, denial = self._precheck(event, action)
        if frozen is None:
            return f"❌ {denial}" if denial else "❌ 当前无法使用该功能。"
        if not prompt.strip():
            return "请提供需要生成的画面描述。"

        spec = self._new_job(frozen, action)
        spec.prompt = prompt
        spec.extra = {
            "prompt": prompt,
            "sources": sources,
            "size": size,
            "count": max(1, min(10, count)),
            "skip_limits": self._quota_bypass(event, is_admin=frozen.is_admin),
        }
        self._refresh_policies()
        if not self.jobs.can_accept():
            return "⏳ 当前后台生成任务已满，请稍后再试。"
        self._start_media_job(frozen, PendingJob(spec=spec, action=action))
        label = ACTION_LABELS[action]
        minutes = self._int("generation", "expected_minutes", default=2, minimum=1)
        return (
            f"✅ 已受理{label}请求（任务 {spec.job_id}）。\n"
            f"提示词指纹：P-{_sha(prompt)}\n"
            f"正在后台生成，预计约 {minutes} 分钟；完成后会自动把图片发到本会话。"
        )

    async def _submit_video(
        self,
        event: Any,
        *,
        prompt: str,
        size: str = "",
        duration: int = 0,
    ) -> str:
        sources: list[tuple[str, bytes, str]] = []
        try:
            sources = await collect_sources(
                event,
                max_images=self._int("generation", "max_reference_images", default=1, minimum=0),
                max_bytes=self._int("generation", "max_image_size_mb", default=12, minimum=1)
                * 1024
                * 1024,
            )
        except MediaError as exc:
            return f"❌ {exc.public_message}"

        frozen, denial = self._precheck(event, ACTION_VIDEO)
        if frozen is None:
            return f"❌ {denial}" if denial else "❌ 当前无法使用该功能。"
        if not prompt.strip():
            return "请提供视频画面的描述。"

        spec = self._new_job(frozen, ACTION_VIDEO)
        spec.prompt = prompt
        spec.extra = {
            "prompt": prompt,
            "sources": sources,
            "size": size
            or self._str(
                "generation", "default_video_size", default=DEFAULT_VIDEO_SIZE
            ),
            "duration": duration
            or self._int(
                "generation", "default_video_duration", default=6, minimum=0
            ),
            "skip_limits": self._quota_bypass(event, is_admin=frozen.is_admin),
        }
        self._refresh_policies()
        if not self.jobs.can_accept():
            return "⏳ 当前后台生成任务已满，请稍后再试。"
        self._start_media_job(frozen, PendingJob(spec=spec, action=ACTION_VIDEO))

        minutes = self._int("generation", "expected_video_minutes", default=5, minimum=1)
        return (
            f"✅ 已受理生视频请求（任务 {spec.job_id}）。\n"
            f"提示词指纹：P-{_sha(prompt)}\n"
            f"视频生成较慢，预计约 {minutes} 分钟；完成后会自动发到本会话。"
        )

    async def _submit_chat(self, event: Any, *, prompt: str) -> str:
        frozen, denial = self._precheck(event, ACTION_CHAT)
        if frozen is None:
            return f"❌ {denial}" if denial else "❌ 当前无法使用该功能。"
        if not prompt.strip():
            return "请提供需要提问的内容。"

        messages: list[dict[str, object]] = []
        system_prompt = self._str("chat", "system_prompt", default="")
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        extra_body: dict[str, object] = {}
        raw_extra = self._str("chat", "extra_body", default="")
        if raw_extra:
            import json

            with contextlib.suppress(json.JSONDecodeError, TypeError):
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra_body = parsed

        reservation = await self._reserve(
            frozen,
            ACTION_CHAT,
            skip_limits=self._quota_bypass(event, is_admin=frozen.is_admin),
        )
        if reservation is None:
            return "❌ 当前对话额度不足，请稍后再试。"
        committed = False
        try:
            client = self._client()
            result = await client.chat(
                model=self._model(ACTION_CHAT),
                messages=messages,
                search_mode=self._str("chat", "search_mode", default="auto"),
                temperature=self._float("chat", "temperature", default=0.6, minimum=0.0),
                max_tokens=self._int("chat", "max_tokens", default=0, minimum=0),
                extra_body=extra_body,
            )
            await self.quota.commit(reservation)
            committed = True
        except GrokSuiteError as exc:
            await self.quota.void(reservation, reason="upstream_error")
            return f"❌ {exc.public_message}"
        except Exception:
            await self.quota.void(reservation, reason="unexpected")
            self._log("exception", "对话请求出现未预期异常。")
            return "❌ 对话请求出现内部错误，请查看日志。"

        text = result.text.strip()
        if self._bool("chat", "show_reasoning", default=False) and result.reasoning.strip():
            text = f"{text}\n\n---\n**思考过程**\n{result.reasoning.strip()}"
        if self._bool("chat", "show_sources", default=False) and result.sources:
            limit = self._int("chat", "max_sources", default=5, minimum=1)
            lines = "\n".join(f"- {url}" for url in result.sources[:limit])
            text = f"{text}\n\n**参考来源**\n{lines}"
        max_chars = self._int("chat", "max_reply_chars", default=3000, minimum=100)
        if len(text) > max_chars:
            text = text[:max_chars] + "\n……（内容过长已截断）"
        return text

    # ------------------------------------------------------------------
    # 指令
    # ------------------------------------------------------------------
    @filter.command("grok生图", alias={"grok绘图", "grok画图"})
    async def cmd_image(self, event: AstrMessageEvent):
        """生成图片：/grok生图 [数量] [尺寸] 提示词（可附带参考图）

        这是异步生成器：AstrBot 会逐个消费 yield 出来的结果。
        """
        event.stop_event()
        raw = self._command_tail(event, "grok生图", "grok绘图", "grok画图")
        text, count = find_count(raw, default=1, maximum=10)
        text, size = find_size(
            text,
            default=self._str(
                "generation", "default_image_size", default=DEFAULT_IMAGE_SIZE
            ),
        )
        message = await self._submit_image(
            event, prompt=text, size=size, count=count, source="command"
        )
        yield event.plain_result(message)

    @filter.command("grok视频", alias={"grok生视频"})
    async def cmd_video(self, event: AstrMessageEvent):
        """生成视频：/grok视频 [时长] [尺寸] 提示词（可附带参考图）"""
        event.stop_event()
        raw = self._command_tail(event, "grok视频", "grok生视频")
        allowed = self._duration_options()
        text, duration = find_duration(raw, default=0, allowed=allowed)
        text, size = find_size(
            text,
            default=self._str(
                "generation", "default_video_size", default=DEFAULT_VIDEO_SIZE
            ),
        )
        message = await self._submit_video(
            event, prompt=text, size=size, duration=duration
        )
        yield event.plain_result(message)

    @filter.command("grok", alias={"grok对话"})
    async def cmd_chat(self, event: AstrMessageEvent):
        """与 Grok 对话：/grok 内容（auto 模式自动判断是否联网）"""
        event.stop_event()
        prompt = self._command_tail(event, "grok", "grok对话")
        if not prompt:
            yield event.plain_result("用法：/grok 你的问题")
            return
        answer = await self._submit_chat(event, prompt=prompt)
        yield event.plain_result(answer)

    @filter.command("grok额度", alias={"grok配额", "grok状态"})
    async def cmd_quota(self, event: AstrMessageEvent):
        """查看个人与当前群的额度、冷却与并发占用。"""
        event.stop_event()
        # 额度查询永远允许：用户需要知道自己为什么用不了。
        frozen = FrozenEvent.capture(event)
        lines = ["📊 **Grok 助手额度**", ""]
        for action in ALL_ACTIONS:
            lines.extend(self._describe_action(action, frozen))
        if frozen.is_admin:
            lines.extend(self._describe_global())
        lines.append("")
        lines.append(f"并发任务：{self.jobs.active_count}/{self.jobs.max_concurrent}")
        yield event.plain_result("\n".join(lines))

    @filter.command("grok模型", alias={"grok诊断"})
    async def cmd_models(self, event: AstrMessageEvent):
        """查询当前 Key 实际可见的模型列表（用于核对模型名与分组）。"""
        event.stop_event()
        decision = self._access(event)
        if not decision.allowed:
            yield event.plain_result(f"❌ {decision.message}")
            return
        message = self._config_error()
        if message:
            yield event.plain_result(f"❌ {message}")
            return
        try:
            client = self._client()
            models = await client.probe_models()
        except GrokSuiteError as exc:
            yield event.plain_result(f"❌ {exc.public_message}")
            return
        if not models:
            yield event.plain_result(
                "⚠️ 无法从 /models 获取模型列表（部分网关未开放）。\n"
                f"当前配置：文生图 {self._model(ACTION_IMAGE)}｜图生图 {self._model(ACTION_EDIT)}｜"
                f"视频 {self._model(ACTION_VIDEO)}｜对话 {self._model(ACTION_CHAT)}\n"
                "请到 UUAPI 后台查看「图片分组」中开通的模型名，再填入插件配置。"
            )
            return
        wanted = {self._model(action) for action in ALL_ACTIONS}
        lines = [f"✅ 当前 Key 可见 {len(models)} 个模型：", ""]
        for name in models[:60]:
            mark = "✔" if name in wanted else "　"
            lines.append(f"{mark} {name}")
        missing = wanted - set(models)
        if missing:
            lines.append("")
            lines.append("⚠️ 以下配置的模型不在可见列表中，请改名或申请分组权限：")
            lines.extend(f"　- {name}" for name in sorted(missing))
        yield event.plain_result("\n".join(lines))

    @filter.command("grok帮助", alias={"grok菜单"})
    async def cmd_help(self, event: AstrMessageEvent):
        """查看 Grok 助手使用说明。"""
        event.stop_event()
        decision = self._access(event)
        if not decision.allowed:
            yield event.plain_result(f"❌ {decision.message}")
            return
        mode = self._str("access", "permission_mode", default=MODE_ADMIN)
        mode_label = {"admin": "仅管理员", "member": "群成员", "everyone": "所有人"}.get(
            mode, mode
        )
        yield event.plain_result(
            "🤖 **Grok AI 助手（UUAPI）**\n"
            f"当前权限：{mode_label}\n\n"
            "**指令**\n"
            "/grok生图 [数量] [尺寸] 提示词　生成图片（附带图片则改为图生图）\n"
            "/grok视频 [时长] [尺寸] 提示词　生成视频（可附带图片）\n"
            "/grok 内容　与 Grok 对话（auto 自动联网）\n"
            "/grok额度　查看额度、冷却与并发\n"
            "/grok模型　查看当前 Key 可见模型\n"
            "/grok帮助　显示本说明\n\n"
            "**参数**\n"
            "尺寸：1:1 / 2:3 / 3:2 / 9:16 / 16:9 或 1024x1024 / 1024x1792 / 1280x720 等\n"
            "数量：1-10（仅生图）　时长：6/10/15 秒（仅视频）\n\n"
            "正常聊天时也可以直接让 AI 调用这些能力。"
        )

    @filter.command("grok重置")
    async def cmd_reset(self, event: AstrMessageEvent):
        """【管理员】清零配额记录：/grok重置 [QQ号|群号]"""
        event.stop_event()
        if not is_admin_event(event):
            yield event.plain_result("❌ 只有 AstrBot 管理员可以重置配额。")
            return
        raw = self._command_tail(event, "grok重置")
        parts = raw.split()
        target = parts[0] if parts else ""
        if not target:
            yield event.plain_result(
                "用法：/grok重置 all　清空全部记录\n"
                "　　　/grok重置 <QQ号>　清空该用户记录\n"
                "　　　/grok重置 <群号>　清空该群记录"
            )
            return
        if target.casefold() == "all":
            removed = self.quota.reset()
            yield event.plain_result(f"✅ 已清空全部配额记录（{removed} 条）。")
            return
        removed = self.quota.reset(subject=target)
        yield event.plain_result(
            f"✅ 已清空 `{target}` 的配额记录（{removed} 条）。"
            if removed
            else f"未找到 `{target}` 的配额记录。"
        )

    # ------------------------------------------------------------------
    # 指令辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _command_tail(event: Any, *names: str) -> str:
        text = event_plain_text(event).strip()
        if not text:
            return ""
        normalized = text.lstrip("/／")
        for name in names:
            for prefix in (name, f"/{name}"):
                if normalized.startswith(prefix):
                    return normalized[len(prefix) :].strip()
        parts = normalized.split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    def _duration_options(self) -> tuple[int, ...]:
        from .config import as_string_list

        raw = as_string_list(
            self._get("generation", "video_durations", default=[6, 10, 15])
        )
        values: list[int] = []
        for item in raw:
            with contextlib.suppress(ValueError):
                value = int(str(item).strip())
                if value > 0:
                    values.append(value)
        return tuple(values) or (6, 10, 15)

    # ------------------------------------------------------------------
    # 状态展示
    # ------------------------------------------------------------------
    @staticmethod
    def _window_label(seconds: float) -> str:
        """把窗口长度渲染成人类可读后缀；0 表示累计（不限窗口）。"""

        if seconds <= 0:
            return "（累计）"
        if seconds >= 3600 and seconds % 3600 == 0:
            return f" / {seconds / 3600:.0f} 小时"
        if seconds >= 60:
            return f" / {seconds / 60:.0f} 分钟"
        return f" / {seconds:.0f} 秒"

    def _describe_action(self, action: str, frozen: FrozenEvent) -> list[str]:
        snap = self.quota.snapshot(action, frozen.user_id, frozen.group_id)
        label = ACTION_LABELS[action]
        lines = [f"**{label}**（单次消耗 {snap.cost:g} 点）"]
        if snap.user_attempts_limit:
            lines.append(
                f"　你：{snap.user_attempts_used}/{snap.user_attempts_limit} 次"
                f"{self._window_label(snap.user_attempts_window)}"
            )
        if snap.user_limit:
            lines.append(
                f"　你：已用 {snap.user_used:g}/{snap.user_limit:g} 点"
                f"{self._window_label(snap.user_window)}"
            )
        if snap.group_attempts_limit:
            lines.append(
                f"　本群：{snap.group_attempts_used}/{snap.group_attempts_limit} 次"
                f"{self._window_label(snap.group_attempts_window)}"
            )
        if snap.group_limit:
            lines.append(
                f"　本群：已用 {snap.group_used:g}/{snap.group_limit:g} 点"
                f"{self._window_label(snap.group_window)}"
            )
        if snap.daily_limit:
            lines.append(f"　今日总用量：{snap.daily_used:g}/{snap.daily_limit:g} 点")
        elif snap.daily_used:
            lines.append(f"　今日总用量：{snap.daily_used:g} 点（未设上限）")
        if snap.user_cooldown_left > 0:
            lines.append(f"　⏳ 你的冷却剩余 {snap.user_cooldown_left:.0f} 秒")
        if snap.group_cooldown_left > 0:
            lines.append(f"　⏳ 本群冷却剩余 {snap.group_cooldown_left:.0f} 秒")
        if len(lines) == 1:
            lines.append("　未设置限制")
        return lines

    def _describe_global(self) -> list[str]:
        """管理员可见的全局成本总览（所有能力合计口径）。"""

        snap = self.quota.snapshot(ACTION_IMAGE, "", "")
        lines = ["", "**全局成本（所有能力合计）**"]
        if snap.daily_limit:
            lines.append(f"　今日：{snap.daily_used:g}/{snap.daily_limit:g} 点")
        else:
            lines.append(f"　今日：{snap.daily_used:g} 点（未设上限）")
        if snap.monthly_limit:
            lines.append(f"　本月：{snap.monthly_used:g}/{snap.monthly_limit:g} 点")
        else:
            lines.append(f"　本月：{snap.monthly_used:g} 点（未设上限）")
        if snap.total_limit:
            lines.append(f"　累计：{snap.total_used:g}/{snap.total_limit:g} 点")
        else:
            lines.append(f"　累计：{snap.total_used:g} 点")
        limit = self._global_concurrency()
        lines.append(
            f"　后台并发：{self.jobs.active_count}/{limit} "
            f"（{'不限制' if limit <= 0 else '全局上限'}）"
        )
        lines.append(
            f"　配额库大小：{self.quota.db_size_bytes() / 1024:.1f} KB"
        )
        lines.append(f"　媒体目录占用：{self.store.total_bytes() / 1024 / 1024:.1f} MB")
        lines.append(f"　运行时长：{(time.time() - self._started_at) / 60:.1f} 分钟")
        return lines

    # ==================================================================
    # LLM Tool：让聊天模型直接调用本插件
    # ==================================================================
    @filter.llm_tool(name="grok_generate_image")
    async def tool_generate_image(
        self,
        event: AstrMessageEvent,
        prompt: str,
        size: str = "",
        count: int = 1,
    ) -> str:
        """生成图片（文生图/图生图），通过 UUAPI 的 Grok 图像模型完成。

        仅当用户明确要求画图、生成图片、改图、修图、换风格时才调用本工具。
        调用前请先把用户需求整理成一句完整、可直接生图的提示词：
        保留主体、动作、构图、风格、光线、颜色、文字等要求，去掉「帮我画一张」
        这类对话包装。
        如果用户本次消息附带或引用了图片，插件会自动把图片作为参考图走图生图，
        无需你在参数里传图片；此时请在 prompt 中说明参考图的用途
        （例如「保持参考图的人物外观，把背景换成森林」）。
        本工具是异步的：返回「已受理」只代表后台开始生成，图片尚未完成，
        不要告诉用户图片已经好了；生成完成后插件会自动把图片发到当前会话。
        如果返回以「❌」开头，说明被权限、白名单或额度拒绝，请原样转述给用户。

        Args:
            prompt(string): 完整、可直接生图的画面描述，不要直接复制用户原话。
            size(string): 可选尺寸。支持 1:1、2:3、3:2、9:16、16:9 或 1024x1024、1024x1792、1792x1024、1280x720、720x1280；留空使用默认值。
            count(number): 可选生成数量，1 到 10，默认 1。
        """
        size_value = parse_size(size, default="") if size else ""
        return await self._submit_image(
            event,
            prompt=str(prompt or ""),
            size=size_value,
            count=as_int(count, 1, minimum=1),
            source="LLM",
        )

    @filter.llm_tool(name="grok_generate_video")
    async def tool_generate_video(
        self,
        event: AstrMessageEvent,
        prompt: str,
        size: str = "",
        duration: str = "",
    ) -> str:
        """生成视频（文生视频/图生视频），通过 UUAPI 的 Grok 视频模型完成。

        仅当用户明确要求生成视频、让图片动起来、做一段动画时才调用。
        调用前请把用户需求整理成完整的视频画面描述。
        若用户消息附带或引用了图片，插件会自动把图片作为首帧/参考图，无需传图片参数。
        本工具是异步的：返回「已受理」只代表后台开始生成，视频尚未完成，
        不要声称视频已经生成好；完成后插件会自动把视频发到当前会话。

        Args:
            prompt(string): 完整的视频画面描述，包含主体、动作、镜头与氛围。
            size(string): 可选尺寸，如 1:1、3:2、16:9 或 1280x720、720x1280；留空使用默认值。
            duration(string): 可选时长（秒），一般可取 6、10、15；留空使用默认值。
        """
        duration_value = 0
        if str(duration or "").strip():
            with contextlib.suppress(ValueError):
                duration_value = int(str(duration).strip().rstrip("sS秒"))
        return await self._submit_video(
            event,
            prompt=str(prompt or ""),
            size=parse_size(size, default="") if size else "",
            duration=duration_value,
        )

    @filter.llm_tool(name="grok_chat")
    async def tool_chat(
        self,
        event: AstrMessageEvent,
        prompt: str,
    ) -> str:
        """向 Grok 提问，支持自动联网搜索，并直接返回答案文本。

        当你需要更强的实时信息、联网搜索、或者用户明确要求「问问 Grok」
        「用 Grok 查一下」时调用本工具。默认 auto 模式：Grok 会自行判断
        是否需要联网。本工具会同步返回答案，请把答案用自己的话回复给用户；
        返回内容以「❌」开头时表示被拒绝或出错，请原样转述。

        Args:
            prompt(string): 要问 Grok 的问题或任务描述，可以包含上下文。
        """
        return await self._submit_chat(event, prompt=str(prompt or ""))

    @filter.llm_tool(name="grok_quota_status")
    async def tool_quota_status(self, event: AstrMessageEvent) -> str:
        """查询当前用户与当前群的 Grok 额度、冷却与并发占用。

        当用户询问「我还能画几张」「额度还剩多少」「为什么用不了」
        「冷却还有多久」时调用本工具。不要凭上下文猜测额度。
        本工具只读，不会消耗额度。

        Args:
            无参数。
        """
        frozen = FrozenEvent.capture(event)
        lines = ["Grok 助手额度状态："]
        for action in ALL_ACTIONS:
            lines.extend(self._describe_action(action, frozen))
        lines.append(f"并发后台任务：{self.jobs.active_count}/{self.jobs.max_concurrent}")
        decision = self._access(event)
        if not decision.allowed:
            lines.append(f"当前无使用权限：{decision.message}")
        return "\n".join(lines)


__all__ = ["GrokSuitePlugin", "FrozenEvent", "is_admin_event", "PLUGIN_NAME"]
