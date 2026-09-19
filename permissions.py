"""访问控制：群白名单、用户名单与管理员门槛。

“指令权限目前暂时只对管理员开放”由 :data:`MODE_ADMIN` 实现，并且是默认值。
群白名单语义与需求一致：**留空 = 全开**（不限制任何群）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config import as_bool, as_str, comma_ids

MODE_ADMIN = "admin"
MODE_MEMBER = "member"
MODE_EVERYONE = "everyone"

PERMISSION_MODES = (MODE_ADMIN, MODE_MEMBER, MODE_EVERYONE)

_GROUP_DENIED = "本群未在插件白名单中，暂不可使用该功能。"
_USER_DENIED = "你不在该功能的允许名单中。"
_USER_BLOCKED = "你已被禁止使用该功能。"
_ADMIN_ONLY = "该功能当前仅对管理员开放。"
_PRIVATE_DENIED = "该功能当前未开放私聊使用。"


@dataclass(frozen=True, slots=True)
class AccessDecision:
    allowed: bool
    message: str = ""
    reason: str = ""

    def __bool__(self) -> bool:
        return self.allowed


@dataclass(frozen=True, slots=True)
class AccessPolicy:
    """一次请求的准入条件快照。"""

    mode: str = MODE_ADMIN
    is_admin: bool = False
    admin_bypass: bool = True
    group_whitelist: frozenset[str] = frozenset()
    group_blacklist: frozenset[str] = frozenset()
    user_whitelist: frozenset[str] = frozenset()
    user_blacklist: frozenset[str] = frozenset()
    allow_private: bool = True

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        is_admin: bool,
        mode: str,
        group_whitelist: Any = None,
        group_blacklist: Any = None,
        user_whitelist: Any = None,
        user_blacklist: Any = None,
        admin_bypass: bool = True,
        allow_private: bool = True,
    ) -> AccessPolicy:
        normalized = as_str(mode, MODE_ADMIN).casefold()
        if normalized not in PERMISSION_MODES:
            normalized = MODE_ADMIN
        return cls(
            mode=normalized,
            is_admin=bool(is_admin),
            admin_bypass=as_bool(admin_bypass, True),
            group_whitelist=frozenset(comma_ids(group_whitelist)),
            group_blacklist=frozenset(comma_ids(group_blacklist)),
            user_whitelist=frozenset(comma_ids(user_whitelist)),
            user_blacklist=frozenset(comma_ids(user_blacklist)),
            allow_private=as_bool(allow_private, True),
        )

    # ------------------------------------------------------------------
    def _group_ok(self, group_id: str) -> AccessDecision:
        if not group_id:
            return AccessDecision(
                self.allow_private, "" if self.allow_private else _PRIVATE_DENIED,
                "" if self.allow_private else "private_disabled",
            )
        if group_id in self.group_blacklist:
            return AccessDecision(False, _GROUP_DENIED, "group_blacklist")
        if self.group_whitelist and group_id not in self.group_whitelist:
            return AccessDecision(False, _GROUP_DENIED, "group_not_whitelisted")
        return AccessDecision(True)

    def _user_ok(self, user_id: str) -> AccessDecision:
        if not user_id:
            return AccessDecision(False, _USER_DENIED, "no_user")
        if user_id in self.user_blacklist:
            return AccessDecision(False, _USER_BLOCKED, "user_blacklist")
        if self.user_whitelist and user_id not in self.user_whitelist:
            return AccessDecision(False, _USER_DENIED, "user_not_whitelisted")
        return AccessDecision(True)

    def evaluate(self, user_id: str, group_id: str) -> AccessDecision:
        """判定一次请求是否放行，返回首个拒绝原因。"""

        if self.is_admin and self.admin_bypass:
            return AccessDecision(True)

        group_decision = self._group_ok(group_id)
        if not group_decision.allowed:
            return group_decision

        if self.mode == MODE_ADMIN:
            return AccessDecision(False, _ADMIN_ONLY, "admin_only")

        user_decision = self._user_ok(user_id)
        if not user_decision.allowed:
            return user_decision

        # member 模式：群内普通成员可用，但私聊仍需显式允许。
        if self.mode == MODE_MEMBER and not group_id and not self.allow_private:
            return AccessDecision(False, _PRIVATE_DENIED, "private_disabled")
        return AccessDecision(True)

    def __call__(self, user_id: str, group_id: str) -> AccessDecision:
        return self.evaluate(user_id, group_id)
