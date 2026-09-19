"""插件集成测试：LLM 工具、指令、权限与成本管控的端到端行为。

用假的 AstrBot 运行时与假的 UUAPI 客户端驱动真实插件代码，
不发出任何网络请求，也不产生费用。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from astrbot_plugin_grok_uuapi.config import normalize_timezone
from astrbot_plugin_grok_uuapi.errors import APIError
from astrbot_plugin_grok_uuapi.main import GrokSuitePlugin, is_admin_event
from astrbot_plugin_grok_uuapi.storage import MediaStore
from astrbot_plugin_grok_uuapi.uuapi import ChatResult, ImageResult
from tests.astrbot_stubs import At, Image, Plain, AstrMessageEvent, Context


# ----------------------------------------------------------------------
# 测试夹具
# ----------------------------------------------------------------------
def permissive(action_cost: float = 0.0, **extra) -> dict:
    """把某个能力的所有限制显式设为「不限制」，便于逐个测试单一行为。

    插件对「配置里存在的小节」采取宽松语义（缺字段 = 不限制），
    因此测试必须显式给出小节内容，才能绕开全新安装的保守默认值。
    """

    values: dict = {
        "cost": action_cost,
        "user_cooldown": 0,
        "group_cooldown": 0,
        "user_attempts": 0,
        "user_attempt_window": 600,
        "group_attempts": 0,
        "group_attempt_window": 600,
        "user_quota": 0.0,
        "user_quota_window": 3600,
        "group_quota": 0.0,
        "group_quota_window": 3600,
        "daily_limit": 0.0,
        "monthly_limit": 0.0,
        "total_limit": 0.0,
        "user_concurrency": 0,
        "group_concurrency": 0,
        "global_concurrency": 0,
    }
    values.update(extra)
    return values


def make_config(**overrides) -> dict:
    """默认配置：管理员模式、群白名单全开、各能力不限流。

    需要验证限流时，通过 ``limits={"image": {...}}`` 覆盖对应小节即可。
    """

    config: dict = {
        "api": {
            "base_url": "https://uuapi.shop/v1",
            "api_key": "sk-test",
            "image_model": "grok-imagine-image",
            "edit_model": "grok-imagine-edit",
            "video_model": "grok-imagine-video",
            "chat_model": "grok-4-fast",
        },
        "access": {
            # 大多数测试关心的是「限流与生成链路」，因此放开权限并以普通成员
            # 身份验证；权限本身由专门的用例（admin 模式）覆盖。
            # 管理员豁免默认关闭，否则无法验证限流行为。
            "permission_mode": "everyone",
            "group_whitelist": [],
            "admin_bypass": False,
        },
        "limits": {
            "timezone_offset": "Asia/Shanghai",
            "image": permissive(1.0),
            "edit": permissive(1.5),
            "video": permissive(10.0),
            "chat": permissive(0.2),
        },
        "generation": {},
        "chat": {},
        "storage": {"cleanup_on_start": False, "retention_days": 0},
    }
    for section, values in overrides.items():
        if isinstance(values, dict) and isinstance(config.get(section), dict):
            config[section].update(values)
        else:
            config[section] = values
    return config


class FakeClient:
    """假的 UUAPI 客户端。"""

    def __init__(self, *, image_bytes: bytes = b"\x89PNG\r\n\x1a\nPAYLOAD") -> None:
        self.image_bytes = image_bytes
        self.generate_calls: list[dict] = []
        self.edit_calls: list[dict] = []
        self.video_calls: list[dict] = []
        self.chat_calls: list[dict] = []
        self.fail_with: Exception | None = None
        self.video_bytes = b"\x00\x00\x00\x18ftypmp42VIDEO"
        self.chat_reply = ChatResult(text="答案：42", sources=["https://s.example.com"])

    def _maybe_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    async def generate_image(self, *, model, prompt, size="", n=1):
        self.generate_calls.append({"model": model, "prompt": prompt, "size": size, "n": n})
        self._maybe_fail()
        return [ImageResult(self.image_bytes, "image/png")] * max(1, n)

    async def edit_image(self, *, model, prompt, sources, size="", n=1):
        self.edit_calls.append(
            {"model": model, "prompt": prompt, "sources": sources, "size": size, "n": n}
        )
        self._maybe_fail()
        return [ImageResult(self.image_bytes, "image/png")]

    async def generate_video(self, *, model, prompt, sources=None, size="", duration=0):
        self.video_calls.append(
            {"model": model, "prompt": prompt, "size": size, "duration": duration}
        )
        self._maybe_fail()
        return self.video_bytes

    async def chat(self, *, model, messages, search_mode="auto", **kwargs):
        self.chat_calls.append({"model": model, "messages": messages, "search_mode": search_mode})
        self._maybe_fail()
        return self.chat_reply

    async def probe_models(self):
        return ["grok-imagine-image", "grok-imagine-edit", "grok-imagine-video", "grok-4-fast"]

    @staticmethod
    def detect_media_type(content: bytes, fallback: str = "") -> str:
        if content[4:8] == b"ftyp":
            return "video/mp4"
        return fallback or "application/octet-stream"


def admin_mode_config(**overrides) -> dict:
    """默认配置的变体：仅管理员可用，且管理员豁免限流。"""

    config = make_config(
        access={
            "permission_mode": "admin",
            "group_whitelist": [],
            "admin_bypass": True,
        }
    )
    for section, values in overrides.items():
        if isinstance(values, dict) and isinstance(config.get(section), dict):
            config[section].update(values)
        else:
            config[section] = values
    return config


def build_plugin(
    tmp_path: Path,
    config: dict | None = None,
    client: FakeClient | None = None,
    *,
    patch_client: bool = True,
):
    """构造插件并把所有持久化路径重定向到测试临时目录。

    注意：``QuotaEngine`` 在 ``__init__`` 里就打开了数据库，
    因此必须在构造之后显式替换配额引擎，否则会写到插件源码目录，
    导致测试之间互相污染。
    """

    from astrbot_plugin_grok_uuapi.quota import QuotaEngine

    ctx = Context()
    plugin = GrokSuitePlugin(ctx, config or make_config())
    plugin.data_dir = tmp_path
    plugin.store = MediaStore(tmp_path, retention_days=0)
    plugin.store.ensure_dirs()
    plugin.quota.close()
    plugin.quota = QuotaEngine(
        tmp_path / "quota.sqlite3",
        timezone_offset=normalize_timezone(
            plugin._get("limits", "timezone_offset")
        ),
        policies=plugin._build_policies(),
    )
    fake = client or FakeClient()
    if patch_client:
        plugin._client = lambda: fake  # type: ignore[method-assign]
    return plugin, fake, ctx


def event(
    *,
    sender: str = "10001",
    group: str = "20001",
    admin: bool = True,
    message_str: str = "",
    messages=None,
) -> AstrMessageEvent:
    return AstrMessageEvent(
        sender_id=sender,
        group_id=group,
        admin=admin,
        message_str=message_str,
        messages=messages,
    )


async def drain(plugin: GrokSuitePlugin) -> None:
    """等待所有后台任务结束。"""

    tasks = [task for task in plugin.jobs._tasks if not task.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def run(coro):
    """在**同一个**事件循环里执行协程。

    后台任务是用 ``asyncio.create_task`` 创建的，而 ``asyncio.run`` 每次都会
    新建并关闭事件循环——用它会立刻取消上一个步骤里创建的任务。
    因此这里为每个测试维持一个常驻循环，由 ``event_loop`` 夹具负责清理。
    """

    loop = _LOOP[0]
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _LOOP[0] = loop
    return loop.run_until_complete(coro)


_LOOP: list = [None]


@pytest.fixture(autouse=True)
def persistent_loop():
    """为每个测试提供独立的常驻事件循环，结束后取消残留任务。

    命名为 ``persistent_loop`` 而不是 ``event_loop``：后者是 pytest-asyncio 的
    保留名，在本项目未安装该插件时会造成混淆。
    """

    loop = asyncio.new_event_loop()
    _LOOP[0] = loop
    try:
        yield loop
    finally:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()
        _LOOP[0] = None


def run_command(generator) -> list:
    """把指令（异步生成器）产出的所有结果收集成列表。"""

    async def consume() -> list:
        return [item async for item in generator]

    return run(consume())


def texts(results) -> list[str]:
    out = []
    for result in results:
        for part in getattr(result, "chain", []):
            if isinstance(part, Plain):
                out.append(part.text)
    return out


# ----------------------------------------------------------------------
# 注册与元数据
# ----------------------------------------------------------------------
def test_llm_tools_are_registered(tmp_path: Path) -> None:
    """需求：让 LLM 能直接调用插件功能。"""

    names = {
        GrokSuitePlugin.tool_generate_image._llm_tool_name,
        GrokSuitePlugin.tool_generate_video._llm_tool_name,
        GrokSuitePlugin.tool_chat._llm_tool_name,
        GrokSuitePlugin.tool_quota_status._llm_tool_name,
    }
    assert names == {
        "grok_generate_image",
        "grok_generate_video",
        "grok_chat",
        "grok_quota_status",
    }


def test_llm_tool_docstrings_have_args_sections() -> None:
    """AstrBot 从 docstring 的 Args 段生成参数 schema，缺失会导致参数被丢弃。"""

    for name in (
        "tool_generate_image",
        "tool_generate_video",
        "tool_chat",
        "tool_quota_status",
    ):
        doc = getattr(GrokSuitePlugin, name).__doc__ or ""
        assert "Args:" in doc, f"{name} 缺少 Args 段"

    image_doc = GrokSuitePlugin.tool_generate_image.__doc__ or ""
    for param in ("prompt(string)", "size(string)", "count(number)"):
        assert param in image_doc


def test_commands_are_registered(tmp_path: Path) -> None:
    for name in ("cmd_image", "cmd_video", "cmd_chat", "cmd_quota", "cmd_help"):
        assert getattr(GrokSuitePlugin, name)._command_name


# ----------------------------------------------------------------------
# 权限
# ----------------------------------------------------------------------
def test_admin_only_blocks_ordinary_member(tmp_path: Path) -> None:
    plugin, fake, _ = build_plugin(tmp_path, admin_mode_config())
    try:
        result = run(
            plugin.tool_generate_image(event(admin=False), prompt="一只猫")
        )
        assert "仅对管理员开放" in result
        assert fake.generate_calls == []
    finally:
        run(plugin.terminate())


def test_admin_is_allowed(tmp_path: Path) -> None:
    plugin, fake, _ = build_plugin(tmp_path, admin_mode_config())
    try:
        result = run(plugin.tool_generate_image(event(admin=True), prompt="一只猫"))
        assert "已受理" in result
        run(drain(plugin))
        assert len(fake.generate_calls) == 1
    finally:
        run(plugin.terminate())


def test_admin_bypass_skips_quota_but_not_global_concurrency(tmp_path: Path) -> None:
    """管理员豁免配额与冷却，但全局并发上限依然生效。"""

    config = make_config(
        access={"permission_mode": "admin", "admin_bypass": True},
        limits={
            "image": {
                "cost": 1.0,
                "user_cooldown": 9999,
                "user_quota": 1.0,
                # 并发上限放到 2，让「豁免」这一点可以被单独观察到。
                "global_concurrency": 2,
            }
        },
    )
    plugin, fake, _ = build_plugin(tmp_path, config)
    try:
        # 冷却（9999 秒）与成功配额（1 点）都被豁免：两个任务同时受理。
        first = run(plugin.tool_generate_image(event(admin=True), prompt="第一张"))
        second = run(plugin.tool_generate_image(event(admin=True), prompt="第二张"))
        assert "已受理" in first, first
        assert "已受理" in second, second
        run(drain(plugin))
        assert len(fake.generate_calls) == 2
    finally:
        run(plugin.terminate())

    # 并发上限收紧到 1 时，第二个在途任务被拒——上限对管理员同样生效。
    strict_dir = tmp_path / "strict"
    strict_dir.mkdir(parents=True, exist_ok=True)
    config_strict = make_config(
        access={"permission_mode": "admin", "admin_bypass": True},
        limits={"image": {"global_concurrency": 1, "user_cooldown": 0}},
    )
    plugin2, _, _ = build_plugin(strict_dir, config_strict)
    try:
        assert "已受理" in run(
            plugin2.tool_generate_image(event(admin=True), prompt="占位")
        )
        blocked = run(plugin2.tool_generate_image(event(admin=True), prompt="再占"))
        assert "❌" in blocked or "⏳" in blocked
        assert "上限" in blocked
        run(drain(plugin2))
    finally:
        run(plugin2.terminate())


def test_member_mode_allows_group_members(tmp_path: Path) -> None:
    config = make_config(access={"permission_mode": "member", "group_whitelist": []})
    plugin, fake, _ = build_plugin(tmp_path, config)
    try:
        result = run(plugin.tool_generate_image(event(admin=False), prompt="一只猫"))
        assert "已受理" in result
        run(drain(plugin))
        assert len(fake.generate_calls) == 1
    finally:
        run(plugin.terminate())


def test_group_whitelist_blocks_unlisted_group(tmp_path: Path) -> None:
    config = make_config(
        access={"permission_mode": "member", "group_whitelist": ["20001"]}
    )
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        allowed = run(
            plugin.tool_generate_image(event(admin=False, group="20001"), prompt="猫")
        )
        assert "已受理" in allowed
        denied = run(
            plugin.tool_generate_image(event(admin=False, group="29999"), prompt="猫")
        )
        assert "白名单" in denied
        run(drain(plugin))
    finally:
        run(plugin.terminate())


def test_empty_whitelist_allows_every_group(tmp_path: Path) -> None:
    """需求：群白名单默认全开。"""

    config = make_config(access={"permission_mode": "member", "group_whitelist": []})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        for group in ("20001", "29999", "38888"):
            result = run(
                plugin.tool_generate_image(
                    event(admin=False, group=group), prompt=f"猫{group}"
                )
            )
            assert "已受理" in result
        run(drain(plugin))
    finally:
        run(plugin.terminate())


def test_missing_api_key_is_reported_not_crashed(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(
        tmp_path, make_config(api={"api_key": ""}), patch_client=False
    )
    try:
        # 不替换 _client，才能真正走到密钥解析那条路径。
        result = run(plugin.tool_generate_image(event(), prompt="猫"))
        assert "API Key" in result
    finally:
        run(plugin.terminate())


def test_env_reference_key_is_resolved(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("UUAPI_TEST_KEY", "sk-env")
    plugin, _, _ = build_plugin(
        tmp_path,
        make_config(api={"api_key": "$UUAPI_TEST_KEY"}),
        patch_client=False,
    )
    try:
        assert plugin._client().api_key == "sk-env"
    finally:
        run(plugin.terminate())


def test_is_admin_event_handles_missing_and_role_style() -> None:
    class NoAdmin:
        pass

    class RoleAdmin:
        role = "admin"

    assert is_admin_event(NoAdmin()) is False
    assert is_admin_event(RoleAdmin()) is True
    assert is_admin_event(event(admin=True)) is True


# ----------------------------------------------------------------------
# 生图
# ----------------------------------------------------------------------
def test_generate_image_runs_in_background_and_delivers(tmp_path: Path) -> None:
    plugin, fake, ctx = build_plugin(tmp_path)
    try:
        result = run(plugin.tool_generate_image(event(), prompt="一只戴帽子的猫", size="1:1"))
        # 工具立即返回受理结果，图片尚未生成。
        assert "已受理" in result
        assert "P-" in result
        assert ctx.sent == []

        run(drain(plugin))
        assert fake.generate_calls[0]["prompt"] == "一只戴帽子的猫"
        assert fake.generate_calls[0]["size"] == "1024x1024"
        # 完成后主动推送图片。
        assert len(ctx.sent) == 1
        _, chain = ctx.sent[0]
        assert any(isinstance(part, Image) for part in chain.chain)
        assert any(isinstance(part, At) for part in chain.chain)
        assert any(
            isinstance(part, Plain) and "已生成" in part.text for part in chain.chain
        )
        # 生成结果已落盘到插件数据目录。
        assert list((tmp_path / "images").rglob("*.png"))
    finally:
        run(plugin.terminate())


def test_image_with_attachment_uses_edit_endpoint(tmp_path: Path) -> None:
    source = tmp_path / "src.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\nSRC")
    plugin, fake, _ = build_plugin(tmp_path)
    try:
        result = run(
            plugin.tool_generate_image(
                event(messages=[Image(path=str(source))]),
                prompt="把背景换成森林",
            )
        )
        assert "已受理" in result
        run(drain(plugin))
        assert fake.edit_calls and not fake.generate_calls
        assert fake.edit_calls[0]["sources"][0][1] == b"\x89PNG\r\n\x1a\nSRC"
    finally:
        run(plugin.terminate())


def test_count_is_clamped(tmp_path: Path) -> None:
    plugin, fake, _ = build_plugin(tmp_path)
    try:
        run(plugin.tool_generate_image(event(), prompt="猫", count=99))
        run(drain(plugin))
        assert fake.generate_calls[0]["n"] == 10
    finally:
        run(plugin.terminate())


# ----------------------------------------------------------------------
# 成本管控
# ----------------------------------------------------------------------
def test_quota_denial_is_returned_to_the_llm(tmp_path: Path) -> None:
    config = make_config(limits={"image": {"user_quota": 1.0, "cost": 1.0}})
    plugin, fake, _ = build_plugin(tmp_path, config)
    try:
        first = run(plugin.tool_generate_image(event(), prompt="第一张"))
        assert "已受理" in first
        run(drain(plugin))

        second = run(plugin.tool_generate_image(event(), prompt="第二张"))
        assert "❌" in second
        assert "额度" in second
        run(drain(plugin))
        # 被拒绝的请求不会真的调接口。
        assert len(fake.generate_calls) == 1
    finally:
        run(plugin.terminate())


def test_user_cooldown_is_enforced(tmp_path: Path) -> None:
    config = make_config(limits={"image": {"user_cooldown": 600}})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        assert "已受理" in run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
        denied = run(plugin.tool_generate_image(event(), prompt="猫"))
        assert "冷却" in denied
    finally:
        run(plugin.terminate())


def test_daily_limit_blocks_everyone(tmp_path: Path) -> None:
    config = make_config(limits={"daily_limit": 1.0, "image": {"cost": 1.0}})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        assert "已受理" in run(
            plugin.tool_generate_image(event(sender="1", group="g1"), prompt="猫")
        )
        run(drain(plugin))
        denied = run(
            plugin.tool_generate_image(event(sender="2", group="g2"), prompt="猫")
        )
        assert "今日额度" in denied
    finally:
        run(plugin.terminate())


def test_failed_generation_does_not_consume_quota(tmp_path: Path) -> None:
    """失败不计费：账号成本只在真正拿到结果时才计算。"""

    client = FakeClient()
    client.fail_with = APIError("上游炸了")
    config = make_config(limits={"image": {"user_quota": 1.0, "cost": 1.0}})
    plugin, _, ctx = build_plugin(tmp_path, config, client)
    try:
        assert "已受理" in run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
        # 用户收到了失败通知……
        failure_text = "".join(
            part.text
            for _, chain in ctx.sent
            for part in chain.chain
            if isinstance(part, Plain)
        )
        assert "上游炸了" in failure_text
        # ……但配额没有被消耗，所以还能再试。
        client.fail_with = None
        assert "已受理" in run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
    finally:
        run(plugin.terminate())


def test_group_cooldown_is_shared(tmp_path: Path) -> None:
    config = make_config(limits={"image": {"group_cooldown": 600}})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        assert "已受理" in run(
            plugin.tool_generate_image(event(sender="1", group="g1"), prompt="猫")
        )
        run(drain(plugin))
        denied = run(
            plugin.tool_generate_image(event(sender="2", group="g1"), prompt="猫")
        )
        assert "本群" in denied and "冷却" in denied
    finally:
        run(plugin.terminate())


def test_concurrency_limit_blocks_second_task(tmp_path: Path) -> None:
    config = make_config(
        limits={"image": {"user_concurrency": 1, "group_concurrency": 1, "global_concurrency": 1}}
    )
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        # 不 drain：第一个任务仍在途。
        assert "已受理" in run(plugin.tool_generate_image(event(), prompt="第一"))
        second = run(plugin.tool_generate_image(event(), prompt="第二"))
        # 后台任务池或配额引擎任一先拦下都算正确。
        assert "❌" in second or "⏳" in second
        run(drain(plugin))
    finally:
        run(plugin.terminate())


def test_video_costs_more_points_than_image(tmp_path: Path) -> None:
    config = make_config(
        limits={
            "image": {"cost": 1.0},
            "video": {"cost": 10.0},
            "daily_limit": 12.0,
        }
    )
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        assert "已受理" in run(plugin.tool_generate_video(event(), prompt="猫在跑"))
        run(drain(plugin))
        # 已消耗 10 点，只剩 2 点，图片（1 点）还能用，视频（10 点）不能。
        assert "已受理" in run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
        denied = run(plugin.tool_generate_video(event(), prompt="再来一个"))
        assert "今日额度" in denied
    finally:
        run(plugin.terminate())


def test_quota_status_tool_reports_usage(tmp_path: Path) -> None:
    config = make_config(limits={"image": {"user_quota": 5.0, "cost": 1.0}})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
        status = run(plugin.tool_quota_status(event()))
        assert "文生图" in status
        assert "1/5" in status or "已用 1" in status
    finally:
        run(plugin.terminate())


# ----------------------------------------------------------------------
# 视频与对话
# ----------------------------------------------------------------------
def test_video_generation_delivers_video(tmp_path: Path) -> None:
    plugin, fake, ctx = build_plugin(tmp_path)
    try:
        result = run(
            plugin.tool_generate_video(event(), prompt="猫在跑", size="16:9", duration="10")
        )
        assert "已受理" in result
        assert "视频" in result
        run(drain(plugin))
        assert fake.video_calls[0]["duration"] == 10
        assert fake.video_calls[0]["size"] == "1280x720"
        assert list((tmp_path / "videos").rglob("*.mp4"))
        assert len(ctx.sent) == 1
    finally:
        run(plugin.terminate())


def test_chat_returns_text_synchronously(tmp_path: Path) -> None:
    plugin, fake, _ = build_plugin(tmp_path)
    try:
        result = run(plugin.tool_chat(event(), prompt="生命的意义是什么"))
        assert result == "答案：42"
        assert fake.chat_calls[0]["model"] == "grok-4-fast"
        assert fake.chat_calls[0]["messages"][-1]["content"] == "生命的意义是什么"
    finally:
        run(plugin.terminate())


def test_chat_appends_sources_when_enabled(tmp_path: Path) -> None:
    config = make_config(chat={"show_sources": True})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        result = run(plugin.tool_chat(event(), prompt="今天新闻"))
        assert "参考来源" in result
        assert "https://s.example.com" in result
    finally:
        run(plugin.terminate())


def test_chat_truncates_long_replies(tmp_path: Path) -> None:
    client = FakeClient()
    client.chat_reply = ChatResult(text="x" * 5000)
    config = make_config(chat={"max_reply_chars": 100})
    plugin, _, _ = build_plugin(tmp_path, config, client)
    try:
        result = run(plugin.tool_chat(event(), prompt="长回答"))
        assert len(result) < 200
        assert "截断" in result
    finally:
        run(plugin.terminate())


# ----------------------------------------------------------------------
# 指令
# ----------------------------------------------------------------------
def test_image_command_parses_count_and_size(tmp_path: Path) -> None:
    plugin, fake, _ = build_plugin(tmp_path)
    try:
        messages = texts(
            run_command(plugin.cmd_image(event(message_str="/grok生图 2 3:2 日落海滩")))
        )
        assert any("已受理" in message for message in messages)
        run(drain(plugin))
        assert fake.generate_calls[0]["n"] == 2
        assert fake.generate_calls[0]["size"] == "1536x1024"
        assert fake.generate_calls[0]["prompt"] == "日落海滩"
    finally:
        run(plugin.terminate())


def test_video_command_parses_duration(tmp_path: Path) -> None:
    plugin, fake, _ = build_plugin(tmp_path)
    try:
        run_command(plugin.cmd_video(event(message_str="/grok视频 10 夜晚海边")))
        run(drain(plugin))
        assert fake.video_calls[0]["duration"] == 10
        assert fake.video_calls[0]["prompt"] == "夜晚海边"
    finally:
        run(plugin.terminate())


def test_chat_command(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    try:
        messages = texts(run_command(plugin.cmd_chat(event(message_str="/grok 你好"))))
        assert messages == ["答案：42"]
    finally:
        run(plugin.terminate())


def test_chat_command_without_prompt_shows_usage(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    try:
        messages = texts(run_command(plugin.cmd_chat(event(message_str="/grok"))))
        assert any("用法" in message for message in messages)
    finally:
        run(plugin.terminate())


def test_commands_stop_event_propagation(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    try:
        ev = event(message_str="/grok 你好")
        run_command(plugin.cmd_chat(ev))
        assert ev.stopped is True
    finally:
        run(plugin.terminate())


def test_help_command_lists_features(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    try:
        messages = texts(run_command(plugin.cmd_help(event())))
        joined = "\n".join(messages)
        for fragment in ("grok生图", "grok视频", "grok额度", "grok模型"):
            assert fragment in joined
    finally:
        run(plugin.terminate())


def test_help_command_denied_for_member_in_admin_mode(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path, admin_mode_config())
    try:
        # admin_bypass 开启时管理员始终可用；这里验证的是普通成员被拒。
        messages = texts(run_command(plugin.cmd_help(event(admin=False))))
        assert any("仅对管理员开放" in message for message in messages)
    finally:
        run(plugin.terminate())


def test_quota_command_allowed_for_everyone(tmp_path: Path) -> None:
    """用户需要知道自己为什么用不了。"""

    plugin, _, _ = build_plugin(tmp_path)
    try:
        messages = texts(run_command(plugin.cmd_quota(event(admin=False))))
        assert any("额度" in message for message in messages)
    finally:
        run(plugin.terminate())


def test_reset_requires_admin_and_clears_quota(tmp_path: Path) -> None:
    config = make_config(limits={"image": {"user_quota": 1.0, "cost": 1.0}})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
        assert "❌" in run(plugin.tool_generate_image(event(), prompt="猫"))

        denied = texts(run_command(plugin.cmd_reset(event(admin=False, message_str="/grok重置 all"))))
        assert any("管理员" in message for message in denied)

        done = texts(run_command(plugin.cmd_reset(event(admin=True, message_str="/grok重置 all"))))
        assert any("已清空" in message for message in done)
        assert "已受理" in run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
    finally:
        run(plugin.terminate())


def test_models_command_reports_visible_models(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    try:
        messages = texts(run_command(plugin.cmd_models(event())))
        joined = "\n".join(messages)
        assert "grok-imagine-image" in joined
        assert "4 个模型" in joined or "可见" in joined
    finally:
        run(plugin.terminate())


# ----------------------------------------------------------------------
# 生命周期与健壮性
# ----------------------------------------------------------------------
def test_initialize_and_terminate(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    run(plugin.initialize())
    run(plugin.terminate())


def test_terminate_cancels_pending_jobs(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    run(plugin.tool_generate_image(event(), prompt="猫"))
    run(plugin.terminate())
    assert plugin.jobs.active_count == 0


def test_deliver_falls_back_to_plain_text_when_send_fails(tmp_path: Path) -> None:
    plugin, _, ctx = build_plugin(tmp_path)
    calls = {"count": 0}

    async def flaky(umo, chain):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("platform rejected rich media")
        ctx.sent.append((umo, chain))

    plugin.context.send_message = flaky  # type: ignore[assignment]
    try:
        run(plugin.tool_generate_image(event(), prompt="猫"))
        run(drain(plugin))
        # 第一次失败后仍然把结果送达（退回到纯文本或逐文件发送）。
        assert ctx.sent
    finally:
        run(plugin.terminate())


def test_media_store_cleanup_removes_old_files(tmp_path: Path) -> None:
    plugin, _, _ = build_plugin(tmp_path)
    try:
        stale = tmp_path / "images" / "old.png"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_bytes(b"\x89PNG\r\n\x1a\n")
        import os
        import time

        old = time.time() - 86400 * 30
        os.utime(stale, (old, old))
        plugin.store.retention_days = 7
        removed = plugin.store.cleanup()
        assert removed == 1
        assert not stale.exists()
    finally:
        run(plugin.terminate())


def test_job_ids_are_unique_per_request(tmp_path: Path) -> None:
    config = make_config(limits={"image": {"cost": 0.0, "daily_limit": 0.0}})
    plugin, _, _ = build_plugin(tmp_path, config)
    try:
        first = run(plugin.tool_generate_image(event(), prompt="猫"))
        second = run(plugin.tool_generate_image(event(sender="10002"), prompt="狗"))
        run(drain(plugin))
        assert first != second
        assert "任务" in first and "任务" in second
    finally:
        run(plugin.terminate())
