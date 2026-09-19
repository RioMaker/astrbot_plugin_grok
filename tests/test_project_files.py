"""项目文件一致性检查：schema、metadata、依赖与安全约定。"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FILES = (
    "main.py",
    "metadata.yaml",
    "_conf_schema.json",
    "requirements.txt",
    "README.md",
)


def test_required_files_exist() -> None:
    for name in REQUIRED_FILES:
        assert (ROOT / name).is_file(), f"缺少 {name}"


def test_schema_is_valid_json_with_types() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    assert isinstance(schema, dict) and schema

    allowed = {
        "string",
        "text",
        "int",
        "float",
        "bool",
        "object",
        "list",
        "dict",
        "template_list",
        "file",
    }

    def walk(node: dict, path: str) -> None:
        for key, value in node.items():
            assert isinstance(value, dict), f"{path}{key} 必须是对象"
            assert "type" in value, f"{path}{key} 缺少 type"
            assert value["type"] in allowed, f"{path}{key} 类型非法：{value['type']}"
            if value["type"] == "object":
                assert "items" in value, f"{path}{key} 为 object 时必须提供 items"
                walk(value["items"], f"{path}{key}.")

    walk(schema, "")


def test_schema_covers_every_documented_section() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    for section in ("api", "access", "limits", "generation", "chat", "storage"):
        assert section in schema, f"配置缺少 {section} 小节"


def test_limits_are_global_not_per_action() -> None:
    """每日/每月/累计是全局总账口径，不应再出现在每个能力下面重复设一遍。"""

    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    limits = schema["limits"]["items"]
    for key in ("daily_limit", "monthly_limit", "total_limit"):
        assert key in limits, f"limits 缺少全局 {key}"
    for action in ("image", "edit", "video", "chat"):
        items = limits[action]["items"]
        for key in ("daily_limit", "monthly_limit", "total_limit"):
            assert key not in items, f"limits.{action} 不应再定义 {key}"
        assert "cost" in items
        assert "user_cooldown" in items and "group_cooldown" in items


def test_admin_only_is_the_default_permission_mode() -> None:
    """需求：指令权限默认只对管理员开放。"""

    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    mode = schema["access"]["items"]["permission_mode"]
    assert mode["default"] == "admin"
    assert "admin" in mode["options"]


def test_group_whitelist_defaults_to_open() -> None:
    """需求：群白名单默认全开。"""

    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    whitelist = schema["access"]["items"]["group_whitelist"]
    assert whitelist["default"] == []
    assert whitelist["type"] == "list"


def test_metadata_has_market_required_fields() -> None:
    text = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    for field in ("name:", "desc:", "version:", "author:", "repo:"):
        assert field in text, f"metadata.yaml 缺少 {field}"
    assert "name: astrbot_plugin_grok_uuapi" in text
    # 版本号不应带 v 前缀。
    for line in text.splitlines():
        if line.startswith("version:"):
            assert "v" not in line.split(":", 1)[1]
    assert "astrbot_version:" in text


def test_requirements_uses_async_http_client() -> None:
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "httpx" in text
    # 官方开发原则：不使用阻塞式 requests。
    assert "requests" not in text


def test_llm_tools_are_registered_in_main() -> None:
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    for tool in (
        "grok_generate_image",
        "grok_generate_video",
        "grok_chat",
        "grok_quota_status",
    ):
        assert f'@filter.llm_tool(name="{tool}")' in source, f"未注册工具 {tool}"


def test_commands_are_declared() -> None:
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    for command in ("grok生图", "grok视频", "grok", "grok额度", "grok帮助", "grok重置"):
        assert f'@filter.command("{command}"' in source, f"缺少指令 {command}"


def test_background_tasks_use_create_task() -> None:
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    jobs_source = (ROOT / "jobs.py").read_text(encoding="utf-8")
    assert "asyncio.create_task(" in jobs_source
    assert "MediaJobManager" in source


def test_api_key_is_never_logged() -> None:
    """日志里不得出现密钥本身。"""

    for name in ("main.py", "uuapi.py", "config.py"):
        source = (ROOT / name).read_text(encoding="utf-8")
        for line in source.splitlines():
            if "logger" in line or "_log(" in line:
                assert "api_key" not in line, f"{name} 可能在日志中输出密钥：{line.strip()}"


def test_data_written_under_plugin_data_dir() -> None:
    """持久化不得写入插件源码目录。"""

    source = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "get_astrbot_plugin_data_path" in source
    assert "plugin_data" in source


def test_gitignore_excludes_secrets_and_databases() -> None:
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("*.key", "*.sqlite3", "__pycache__/"):
        assert pattern in text, f".gitignore 缺少 {pattern}"


def test_readme_documents_core_features() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for fragment in (
        "群白名单",
        "冷却",
        "每日",
        "grok_generate_image",
        "/grok生图",
        "uuapi.shop",
    ):
        assert fragment in text, f"README 未说明 {fragment}"


def test_no_placeholder_or_debug_leftovers() -> None:
    """防止把调试语句提交进仓库。"""

    for path in ROOT.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "breakpoint()" not in source
        assert "pdb.set_trace" not in source
