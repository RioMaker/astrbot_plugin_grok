"""AstrBot 测试替身。

真实插件运行在 AstrBot 运行时里，单元测试不需要拉起整个框架，
但 ``main.py`` 会在 import 阶段引用 ``astrbot.api.*``，因此这里提供最小可用的替身。

所有替身类都定义在模块层级，方便测试直接 import 复用；
:func:`install` 把它们注册进 ``sys.modules``。
"""

from __future__ import annotations

import sys
import types
from typing import Any


# ----------------------------------------------------------------------
# 消息组件
# ----------------------------------------------------------------------
class Plain:
    def __init__(self, text: str = "") -> None:
        self.text = text

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"Plain({self.text!r})"


class At:
    def __init__(self, qq: Any = "") -> None:
        self.qq = str(qq)


class _FileComponent:
    def __init__(self, path: str = "") -> None:
        self.path = path

    @classmethod
    def fromFileSystem(cls, path: str = "", **kwargs: Any):
        return cls(path)

    @classmethod
    def fromURL(cls, url: str = "", **kwargs: Any):
        return cls(url)


class Image(_FileComponent):
    def __init__(self, path: str = "", url: str = "") -> None:
        super().__init__(path or url)

    async def convert_to_file_path(self) -> str:
        return self.path


class Video(_FileComponent):
    pass


class Reply:
    def __init__(self, chain: Any = None) -> None:
        self.chain = list(chain or [])


class MessageChain:
    def __init__(self) -> None:
        self.chain: list[Any] = []

    def message(self, text: str) -> MessageChain:
        self.chain.append(Plain(text))
        return self

    def file_image(self, path: str) -> MessageChain:
        self.chain.append(Image(path))
        return self


# ----------------------------------------------------------------------
# AstrBot API 替身
# ----------------------------------------------------------------------
class AstrBotConfig(dict):
    def save_config(self) -> None:  # pragma: no cover
        pass


class FakeLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _record(self, level: str, message: str, *args: Any) -> None:
        try:
            text = message % args if args else message
        except Exception:  # pragma: no cover
            text = str(message)
        self.records.append((level, text))

    def info(self, message: str, *args: Any) -> None:
        self._record("info", message, *args)

    def warning(self, message: str, *args: Any) -> None:
        self._record("warning", message, *args)

    def error(self, message: str, *args: Any) -> None:
        self._record("error", message, *args)

    def exception(self, message: str, *args: Any) -> None:
        self._record("exception", message, *args)

    def debug(self, message: str, *args: Any) -> None:
        self._record("debug", message, *args)


class FilterDecorators:
    """把装饰器变成透明包装，同时记录工具/指令名以便断言。"""

    def __init__(self) -> None:
        self.tools: list[str] = []
        self.commands: list[str] = []

    def llm_tool(self, name: str | None = None):
        def decorator(func):
            func._llm_tool_name = name or func.__name__
            self.tools.append(func._llm_tool_name)
            return func

        return decorator

    def command(self, name: str | None = None, alias: Any = None):
        def decorator(func):
            func._command_name = name or func.__name__
            self.commands.append(func._command_name)
            return func

        return decorator

    def permission_type(self, *args: Any, **kwargs: Any):
        def decorator(func):
            return func

        return decorator


FILTER = FilterDecorators()


class AstrMessageEvent:
    def __init__(
        self,
        *,
        sender_id: str = "10001",
        group_id: str = "",
        platform: str = "aiocqhttp",
        admin: bool = False,
        message_str: str = "",
        messages: Any = None,
        unified_msg_origin: str = "",
    ) -> None:
        self._sender_id = sender_id
        self._group_id = group_id
        self._platform = platform
        self._admin = admin
        self._message_str = message_str
        self.message_obj = types.SimpleNamespace(
            message=list(messages or []), group_id=group_id, self_id="1"
        )
        self.unified_msg_origin = unified_msg_origin or (
            f"{platform}:{'group' if group_id else 'friend'}:{group_id or sender_id}"
        )
        self.stopped = False
        self.sent: list[Any] = []
        self.results: list[Any] = []

    # --- 事件接口 ---
    def get_sender_id(self) -> str:
        return self._sender_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_platform_name(self) -> str:
        return self._platform

    def get_message_str(self) -> str:
        return self._message_str

    def get_messages(self) -> list[Any]:
        return list(self.message_obj.message)

    def is_admin(self) -> bool:
        return self._admin

    def stop_event(self) -> None:
        self.stopped = True

    def plain_result(self, text: str) -> Any:
        result = types.SimpleNamespace(chain=[Plain(text)], text=text)
        self.results.append(result)
        return result

    def chain_result(self, chain: Any) -> Any:
        result = types.SimpleNamespace(chain=list(chain))
        self.results.append(result)
        return result

    async def send(self, payload: Any) -> None:
        self.sent.append(payload)


class Context:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    async def send_message(self, umo: str, chain: Any) -> None:
        self.sent.append((umo, chain))

    def get_config(self) -> dict:
        return {}


class Star:
    def __init__(self, context: Any = None, config: Any = None) -> None:
        self.context = context
        self.name = "astrbot_plugin_grok_uuapi"


# ----------------------------------------------------------------------
# 注册
# ----------------------------------------------------------------------
def install() -> None:
    """把替身模块注册进 ``sys.modules``（幂等）。"""

    if getattr(sys.modules.get("astrbot"), "__test_stub__", False):
        return

    astrbot = types.ModuleType("astrbot")
    astrbot.__test_stub__ = True  # type: ignore[attr-defined]

    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = AstrBotConfig  # type: ignore[attr-defined]
    api.logger = FakeLogger()  # type: ignore[attr-defined]

    event_module = types.ModuleType("astrbot.api.event")
    event_module.filter = FILTER  # type: ignore[attr-defined]
    event_module.MessageChain = MessageChain  # type: ignore[attr-defined]
    event_module.AstrMessageEvent = AstrMessageEvent  # type: ignore[attr-defined]

    components = types.ModuleType("astrbot.api.message_components")
    for name, value in (
        ("Plain", Plain),
        ("At", At),
        ("Image", Image),
        ("Video", Video),
        ("Reply", Reply),
        ("MessageChain", MessageChain),
    ):
        setattr(components, name, value)

    star = types.ModuleType("astrbot.api.star")
    star.Context = Context  # type: ignore[attr-defined]
    star.Star = Star  # type: ignore[attr-defined]

    astrbot.api = api  # type: ignore[attr-defined]

    for name, module in (
        ("astrbot", astrbot),
        ("astrbot.api", api),
        ("astrbot.api.event", event_module),
        ("astrbot.api.message_components", components),
        ("astrbot.api.star", star),
    ):
        sys.modules[name] = module
