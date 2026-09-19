"""配置读取与归一化工具。

AstrBot 的 ``AstrBotConfig`` 本质是嵌套 dict，这里的 helper 保证：
* 缺失字段、类型错误、空字符串都不会让插件崩溃；
* 取值永远不会修改原始配置对象；
* 所有对外可见的字符串都会做去空白处理。
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import Any

from .errors import ConfigurationError

DEFAULT_BASE_URL = "https://uuapi.shop/v1"
# 网关分组以 API Key 归属为准；模型名请用 /grok模型 命令查看你的 Key 实际可见的名称，
# 或在 WebUI 插件配置里改成列表中存在的名字。
DEFAULT_IMAGE_MODEL = "grok-imagine-image"
DEFAULT_EDIT_MODEL = "grok-imagine-edit"
DEFAULT_VIDEO_MODEL = "grok-imagine-video"
DEFAULT_CHAT_MODEL = "grok-4-fast"


def get_config(config: Any, *path: str, default: Any = None) -> Any:
    """按路径读取嵌套配置，任一层缺失即返回 ``default``。"""

    current: Any = config
    for part in path:
        if isinstance(current, Mapping):
            if part not in current:
                return default
            current = current[part]
        else:
            return default
    return default if current is None else current


def as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y", "开启", "是"}
    return bool(value)


def as_int(value: Any, default: int, *, minimum: int | None = None) -> int:
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    return result


def as_float(value: Any, default: float, *, minimum: float | None = None) -> float:
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    return result


def as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def as_string_list(value: Any) -> list[str]:
    """把 list / 逗号分隔字符串 / 单值统一成去重后的字符串列表。"""

    if value is None:
        return []
    if isinstance(value, str):
        values: Iterable[Any] = value.replace("，", ",").replace(";", ",").split(",")
    elif isinstance(value, Mapping):
        values = list(value.keys())
    elif isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
        values = value
    else:
        values = [value]

    result: list[str] = []
    for item in values:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


def normalize_base_url(value: Any, *, default: str = DEFAULT_BASE_URL) -> str:
    """归一化 API 根地址，保证带 ``/v1`` 前缀。"""

    base_url = str(value or default).strip().rstrip("/")
    if not base_url:
        base_url = default
    if not base_url.startswith(("https://", "http://")):
        raise ConfigurationError("API 地址必须以 http:// 或 https:// 开头。")
    for suffix in ("/chat/completions", "/images/generations", "/images/edits"):
        if base_url.endswith(suffix):
            base_url = base_url[: -len(suffix)]
            break
    base_url = base_url.rstrip("/")
    if not base_url.endswith("/v1"):
        base_url += "/v1"
    return base_url


def resolve_secret(value: Any, *, label: str = "API Key") -> str:
    """解析字面量密钥或 ``$ENV_NAME`` 环境变量引用。"""

    secret = str(value or "").strip()
    if secret.startswith("$") and len(secret) > 1:
        env_name = secret[1:]
        secret = str(os.environ.get(env_name, "")).strip()
        if not secret:
            raise ConfigurationError(
                f"环境变量 {env_name} 未设置，无法调用 {label}。"
            )
    if not secret:
        raise ConfigurationError(f"尚未配置 {label}，请在插件配置中填写。")
    return secret


def normalize_timezone(value: Any, *, default: float = 8.0) -> float:
    """把时区配置归一化成相对 UTC 的小时偏移（用于“每日刷新”口径）。"""

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(-12.0, min(14.0, float(value)))
    text = str(value or "").strip()
    if not text:
        return default
    lowered = text.casefold()
    aliases = {
        "asia/shanghai": 8.0,
        "asia/chongqing": 8.0,
        "asia/hong_kong": 8.0,
        "asia/taipei": 8.0,
        "utc": 0.0,
        "gmt": 0.0,
        "asia/tokyo": 9.0,
        "asia/seoul": 9.0,
        "america/new_york": -5.0,
        "europe/london": 0.0,
    }
    if lowered in aliases:
        return aliases[lowered]
    if lowered.startswith(("utc+", "utc-", "gmt+", "gmt-")):
        text = text[3:]
    try:
        return max(-12.0, min(14.0, float(text)))
    except ValueError:
        return default


def comma_ids(value: Any) -> set[str]:
    """用户/群 ID 列表归一化，兼容 ``10001,10002`` 这类写法。"""

    return set(as_string_list(value))
