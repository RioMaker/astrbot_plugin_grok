"""权限、群白名单与管理员门槛测试。"""

from __future__ import annotations

from astrbot_plugin_grok_uuapi.permissions import (
    MODE_ADMIN,
    MODE_EVERYONE,
    MODE_MEMBER,
    AccessPolicy,
)


def _policy(**kwargs) -> AccessPolicy:
    base = {"mode": MODE_ADMIN, "is_admin": False}
    base.update(kwargs)
    return AccessPolicy(**base)


def test_admin_only_by_default() -> None:
    """需求：指令权限默认只对管理员开放。"""

    policy = _policy()
    assert policy.evaluate("10001", "20001").allowed is False
    assert policy.evaluate("10001", "20001").reason == "admin_only"


def test_admin_allowed_in_admin_mode_and_can_bypass() -> None:
    policy = _policy(is_admin=True)
    assert policy.evaluate("10001", "20001").allowed is True
    # 管理员绕过时，即使群不在白名单也放行。
    restricted = _policy(is_admin=True, group_whitelist=frozenset({"99999"}))
    assert restricted.evaluate("10001", "20001").allowed is True


def test_empty_group_whitelist_means_all_groups_open() -> None:
    """需求：群白名单默认全开。"""

    policy = _policy(mode=MODE_MEMBER)
    assert policy.group_whitelist == frozenset()
    assert policy.evaluate("10001", "20001").allowed is True
    assert policy.evaluate("10001", "88888").allowed is True


def test_group_whitelist_blocks_unlisted_groups() -> None:
    policy = _policy(mode=MODE_MEMBER, group_whitelist=frozenset({"20001"}))
    assert policy.evaluate("10001", "20001").allowed is True
    denied = policy.evaluate("10001", "29999")
    assert denied.allowed is False
    assert denied.reason == "group_not_whitelisted"
    # 私聊不受群白名单限制。
    assert policy.evaluate("10001", "").allowed is True


def test_group_blacklist_beats_whitelist() -> None:
    policy = _policy(
        mode=MODE_EVERYONE,
        group_whitelist=frozenset({"20001"}),
        group_blacklist=frozenset({"20001"}),
    )
    denied = policy.evaluate("10001", "20001")
    assert denied.allowed is False
    assert denied.reason == "group_blacklist"


def test_user_lists() -> None:
    member = _policy(mode=MODE_MEMBER)
    assert member.evaluate("10001", "20001").allowed is True

    whitelisted = _policy(mode=MODE_MEMBER, user_whitelist=frozenset({"10001"}))
    assert whitelisted.evaluate("10001", "20001").allowed is True
    assert whitelisted.evaluate("10002", "20001").allowed is False

    blocked = _policy(mode=MODE_EVERYONE, user_blacklist=frozenset({"10001"}))
    denied = blocked.evaluate("10001", "20001")
    assert denied.allowed is False
    assert denied.reason == "user_blacklist"


def test_private_can_be_disabled() -> None:
    policy = _policy(mode=MODE_EVERYONE, allow_private=False)
    denied = policy.evaluate("10001", "")
    assert denied.allowed is False
    assert denied.reason == "private_disabled"
    assert policy.evaluate("10001", "20001").allowed is True


def test_from_config_parses_whitelist_strings_and_unknown_mode() -> None:
    policy = AccessPolicy.from_config(
        {},
        is_admin=False,
        mode="nonsense",
        group_whitelist="20001，20002",
        group_blacklist=["20003"],
        user_whitelist="10001",
        user_blacklist=None,
        admin_bypass=True,
    )
    # 非法模式回落到「仅管理员」。
    assert policy.mode == MODE_ADMIN
    assert policy.group_whitelist == frozenset({"20001", "20002"})
    assert policy.group_blacklist == frozenset({"20003"})
    assert policy.user_whitelist == frozenset({"10001"})


def test_admin_bypass_can_be_turned_off() -> None:
    policy = _policy(
        mode=MODE_MEMBER,
        is_admin=True,
        admin_bypass=False,
        group_whitelist=frozenset({"20001"}),
    )
    denied = policy.evaluate("10001", "29999")
    assert denied.allowed is False
    assert denied.reason == "group_not_whitelisted"
    assert policy.evaluate("10001", "20001").allowed is True
