"""配置工具测试。"""

from __future__ import annotations

import pytest

from astrbot_plugin_grok_uuapi.config import (
    as_bool,
    as_int,
    as_string_list,
    get_config,
    normalize_base_url,
    normalize_timezone,
    resolve_secret,
)
from astrbot_plugin_grok_uuapi.errors import ConfigurationError


def test_get_config_navigates_nested_dicts_without_mutating() -> None:
    config = {"limits": {"image": {"cost": 2.0}}}
    assert get_config(config, "limits", "image", "cost") == 2.0
    assert get_config(config, "limits", "video", "cost", default=10) == 10
    assert get_config(config, "missing", default="x") == "x"
    assert config == {"limits": {"image": {"cost": 2.0}}}


def test_get_config_treats_none_as_missing() -> None:
    assert get_config({"a": None}, "a", default="fallback") == "fallback"


def test_as_bool_accepts_chinese_and_numeric_truthy() -> None:
    for value in (True, "true", "TRUE", "1", "yes", "on", "开启", 1):
        assert as_bool(value, False) is True
    for value in (False, "false", "0", "no", "off", "", 0):
        assert as_bool(value, True) is False


def test_as_bool_returns_default_for_missing_values() -> None:
    """``None`` 表示配置缺失，应回落到默认值而不是当成 False。"""

    assert as_bool(None, True) is True
    assert as_bool(None, False) is False


def test_as_int_and_float_clamp_and_swallow_bad_values() -> None:
    assert as_int("42", 0) == 42
    assert as_int("abc", 7) == 7
    assert as_int(-5, 0, minimum=0) == 0
    assert as_int(None, 3) == 3


def test_as_string_list_splits_fullwidth_commas_and_dedupes() -> None:
    assert as_string_list("10001，10002,10001") == ["10001", "10002"]
    assert as_string_list(["a", " a ", "", "b"]) == ["a", "b"]
    assert as_string_list(None) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://uuapi.shop", "https://uuapi.shop/v1"),
        ("https://uuapi.shop/v1", "https://uuapi.shop/v1"),
        ("https://uuapi.shop/v1/", "https://uuapi.shop/v1"),
        ("https://uuapi.shop/v1/chat/completions", "https://uuapi.shop/v1"),
        ("https://uuapi.shop/v1/images/generations", "https://uuapi.shop/v1"),
        ("", "https://uuapi.shop/v1"),
    ],
)
def test_normalize_base_url(raw: str, expected: str) -> None:
    assert normalize_base_url(raw) == expected


def test_normalize_base_url_rejects_bad_scheme() -> None:
    with pytest.raises(ConfigurationError):
        normalize_base_url("ftp://uuapi.shop")


def test_resolve_secret_supports_env_reference(monkeypatch) -> None:
    monkeypatch.setenv("UUAPI_TEST_KEY", "sk-from-env")
    assert resolve_secret("$UUAPI_TEST_KEY") == "sk-from-env"
    assert resolve_secret("sk-literal") == "sk-literal"


def test_resolve_secret_errors_are_user_readable(monkeypatch) -> None:
    monkeypatch.delenv("UUAPI_MISSING_KEY", raising=False)
    with pytest.raises(ConfigurationError) as excinfo:
        resolve_secret("$UUAPI_MISSING_KEY")
    assert "UUAPI_MISSING_KEY" in excinfo.value.public_message

    with pytest.raises(ConfigurationError):
        resolve_secret("")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Asia/Shanghai", 8.0),
        ("utc", 0.0),
        ("UTC+9", 9.0),
        ("UTC-5", -5.0),
        (8, 8.0),
        ("8", 8.0),
        ("", 8.0),
        ("Not/AZone", 8.0),
        (99, 14.0),
    ],
)
def test_normalize_timezone(raw: object, expected: float) -> None:
    assert normalize_timezone(raw) == expected
