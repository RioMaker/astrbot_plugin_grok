"""生成结果的落盘与清理。

大文件一律写入 AstrBot 的插件数据目录（``data/plugin_data/<插件名>/``），
绝不写进插件源码目录，避免插件更新或重装时丢失数据。
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from pathlib import Path

logger = logging.getLogger("astrbot_plugin_grok_uuapi")

_SAFE_RE = re.compile(r"[^0-9A-Za-z._\u4e00-\u9fff-]+")

EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}


def safe_stem(value: str, *, limit: int = 48, fallback: str = "media") -> str:
    cleaned = _SAFE_RE.sub("_", str(value or "")).strip(" ._")
    return cleaned[:limit] or fallback


def extension_for(media_type: str, *, fallback: str = ".bin") -> str:
    return EXTENSIONS.get((media_type or "").split(";", 1)[0].strip().casefold(), fallback)


class MediaStore:
    """按天分目录保存生成结果，并按保留期清理。"""

    def __init__(self, root: Path, *, retention_days: int = 7) -> None:
        self.root = Path(root)
        self.retention_days = max(0, int(retention_days))
        self.images_dir = self.root / "images"
        self.videos_dir = self.root / "videos"

    def ensure_dirs(self) -> None:
        for directory in (self.images_dir, self.videos_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def _target_dir(self, media_type: str) -> Path:
        day = time.strftime("%Y%m%d")
        kind = "videos" if (media_type or "").startswith("video/") else "images"
        directory = self.root / kind / day
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def save(
        self,
        content: bytes,
        media_type: str,
        *,
        stem: str,
    ) -> Path:
        """保存媒体内容，返回绝对路径。文件名带时间戳与任务标识，避免覆盖。"""

        directory = self._target_dir(media_type)
        suffix = extension_for(media_type)
        filename = f"{time.strftime('%H%M%S')}_{int(time.time() * 1000) % 1000:03d}_{safe_stem(stem)}{suffix}"  # noqa: E501
        path = directory / filename
        path.write_bytes(content)
        return path

    def cleanup(self, *, now: float | None = None) -> int:
        """删除超过保留期的文件。``retention_days<=0`` 表示不清理。"""

        if self.retention_days <= 0 or not self.root.exists():
            return 0
        cutoff = (time.time() if now is None else now) - self.retention_days * 86400
        removed = 0
        for path in self.root.rglob("*"):
            if not path.is_file():
                continue
            with contextlib.suppress(OSError):
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
        if removed:
            logger.info("已清理 %d 个过期媒体文件。", removed)
        return removed

    def total_bytes(self) -> int:
        total = 0
        if not self.root.exists():
            return 0
        for path in self.root.rglob("*"):
            if path.is_file():
                with contextlib.suppress(OSError):
                    total += path.stat().st_size
        return total
