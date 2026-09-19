"""把 AstrBot 事件里的图片取出，并解析数量/尺寸/时长等指令参数。"""

from __future__ import annotations

import base64
import contextlib
import re
from pathlib import Path
from typing import Any

from .errors import MediaError

#: 像素尺寸（两条边都必须是 16 的倍数，且总像素不少于 655360）
VALID_SIZES = (
    "1024x1024",
    "1024x1792",
    "1792x1024",
    "1280x720",
    "720x1280",
    "1024x1536",
    "1536x1024",
)

#: 比例 -> 像素，覆盖 grok2api 文档中的比例写法
RATIO_SIZES = {
    "1:1": "1024x1024",
    "2:3": "1024x1536",
    "3:2": "1536x1024",
    "9:16": "720x1280",
    "16:9": "1280x720",
}

DEFAULT_IMAGE_SIZE = "1024x1024"
DEFAULT_VIDEO_SIZE = "1280x720"

_PIXEL_RE = re.compile(r"^(\d{2,5})[xX*](\d{2,5})$")
_RATIO_RE = re.compile(r"^(\d{1,2}):(\d{1,2})$")


# ----------------------------------------------------------------------
# 参数解析
# ----------------------------------------------------------------------
def parse_size(token: str, *, default: str) -> str:
    """把 ``1:1`` / ``9:16`` / ``1024x1024`` 归一化成像素尺寸。"""

    text = str(token or "").strip()
    if not text:
        return default
    ratio = _RATIO_RE.match(text)
    if ratio:
        key = f"{int(ratio.group(1))}:{int(ratio.group(2))}"
        return RATIO_SIZES.get(key, default)
    pixel = _PIXEL_RE.match(text)
    if pixel:
        return f"{int(pixel.group(1))}x{int(pixel.group(2))}".lower()
    return default


def find_size(text: str, *, default: str) -> tuple[str, str]:
    """从文本里摘出第一个尺寸参数，返回 ``(剩余文本, 尺寸)``。"""

    if not text:
        return "", default
    parts = text.split()
    for index, part in enumerate(parts):
        if _RATIO_RE.match(part) or _PIXEL_RE.match(part):
            size = parse_size(part, default=default)
            remaining = " ".join(parts[:index] + parts[index + 1 :]).strip()
            return remaining, size
    return text.strip(), default


def find_count(text: str, *, default: int = 1, maximum: int = 10) -> tuple[str, int]:
    """摘出形如 ``4`` 的数量参数（仅接受独立数字，且不超过 ``maximum``）。"""

    if not text:
        return "", default
    parts = text.split()
    for index, part in enumerate(parts):
        if part.isdigit():
            value = int(part)
            if 1 <= value <= maximum:
                remaining = " ".join(parts[:index] + parts[index + 1 :]).strip()
                return remaining, value
    return text.strip(), default


def find_duration(text: str, *, default: int = 6, allowed: tuple[int, ...] = (6, 10, 15)) -> tuple[str, int]:
    """摘出视频时长参数（只接受配置允许的秒数）。"""

    if not text:
        return "", default
    parts = text.split()
    for index, part in enumerate(parts):
        token = part.rstrip("sS秒")
        if token.isdigit() and int(token) in allowed:
            remaining = " ".join(parts[:index] + parts[index + 1 :]).strip()
            return remaining, int(token)
    return text.strip(), default


# ----------------------------------------------------------------------
# 事件图片
# ----------------------------------------------------------------------
def _raw_get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def event_chain(event: Any) -> tuple[Any, ...]:
    """尽力取得当前事件的完整消息链。"""

    getter = getattr(event, "get_messages", None)
    if callable(getter):
        try:
            chain = getter()
        except Exception:
            chain = None
        if chain:
            return tuple(chain)
    message_obj = getattr(event, "message_obj", None)
    chain = _raw_get(message_obj, "message", ())
    return tuple(chain or ())


def _is_component(segment: Any, name: str) -> bool:
    return type(segment).__name__.casefold() == name.casefold()


def event_images(event: Any, *, include_reply: bool = True) -> tuple[Any, ...]:
    """收集消息链里的图片组件；``include_reply`` 时也包含被引用消息中的图片。"""

    found: list[Any] = []
    for segment in event_chain(event):
        if _is_component(segment, "image"):
            found.append(segment)
            continue
        if include_reply and _is_component(segment, "reply"):
            for quoted in getattr(segment, "chain", None) or ():
                if _is_component(quoted, "image"):
                    found.append(quoted)
    return tuple(found)


def event_plain_text(event: Any) -> str:
    """把消息链里的纯文本拼起来（用于命令解析）。"""

    getter = getattr(event, "get_message_str", None)
    if callable(getter):
        with contextlib.suppress(Exception):
            text = getter()
            if text:
                return str(text)
    chunks: list[str] = []
    for segment in event_chain(event):
        if _is_component(segment, "plain"):
            chunks.append(str(_raw_get(segment, "text", "") or ""))
    return "".join(chunks)


async def image_bytes(component: Any, *, max_bytes: int) -> tuple[bytes, str]:
    """把 AstrBot 的 Image 组件读成 ``(bytes, media_type)``。

    兼容不同适配器：优先 ``convert_to_file_path``，其次 ``convert_to_base64``。
    """

    path_value: Path | None = None
    converter = getattr(component, "convert_to_file_path", None)
    if callable(converter):
        with contextlib.suppress(Exception):
            resolved = await converter()
            if resolved:
                candidate = Path(str(resolved))
                if candidate.is_file():
                    path_value = candidate

    content: bytes = b""
    if path_value is not None:
        try:
            if path_value.stat().st_size > max_bytes:
                raise MediaError(
                    f"图片文件超过 {max_bytes // (1024 * 1024)} MB 限制，请压缩后再试。"
                )
            content = path_value.read_bytes()
        except MediaError:
            raise
        except OSError as exc:
            raise MediaError("无法读取消息中的图片文件。", detail=str(exc)) from exc

    if not content:
        base64_getter = getattr(component, "convert_to_base64", None)
        if callable(base64_getter):
            try:
                encoded = await base64_getter()
            except Exception as exc:
                raise MediaError(
                    "当前平台无法读取这张图片，请重新发送后再试。", detail=str(exc)
                ) from exc
            text = str(encoded or "")
            if text.startswith("data:"):
                _, _, text = text.partition(",")
            if text:
                try:
                    content = base64.b64decode(text, validate=False)
                except (ValueError, TypeError) as exc:
                    raise MediaError("消息中的图片 Base64 数据无效。") from exc

    if not content:
        raise MediaError("当前平台无法读取消息中的图片，请重新发送后再试。")
    if len(content) > max_bytes:
        raise MediaError(
            f"图片超过 {max_bytes // (1024 * 1024)} MB 限制，请压缩后再试。"
        )
    return content, detect_image_type(content)


async def collect_sources(
    event: Any, *, max_images: int, max_bytes: int
) -> list[tuple[str, bytes, str]]:
    """把事件里的图片读成可上传的 ``(filename, bytes, media_type)`` 列表。"""

    components = event_images(event)
    if not components:
        return []
    selected = components[: max(0, max_images)]
    sources: list[tuple[str, bytes, str]] = []
    for index, component in enumerate(selected, start=1):
        content, media_type = await image_bytes(component, max_bytes=max_bytes)
        suffix = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(media_type, ".png")
        sources.append((f"reference_{index:02d}{suffix}", content, media_type))
    return sources


def detect_image_type(content: bytes) -> str:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"GIF8"):
        return "image/gif"
    raise MediaError("只支持 PNG、JPEG、WebP、GIF 格式的图片。")


