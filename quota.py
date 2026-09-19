"""配额、冷却与并发控制。

设计目标（对应“管控成本”需求）：

* **调用频率**：按人、按群各有一条滑动窗口（例如 10 分钟 3 次）。窗口限次在
  请求受理前判定，审核拒绝、上游失败同样计入，避免用失败刷接口。
* **成功配额**：按人、按群各有一条窗口内的累计消耗上限，只有真正拿到结果
  （图片/视频/回答）才计费；失败或拒绝会把预留位释放。
* **冷却时间**：按人、按群各有最短调用间隔，群内所有人共享。
* **每日总次数**：以 ``day`` 维度统计的全局消耗上限，配合 ``timezone_offset``
  在指定时区的零点刷新。
* **每月总次数**：以 ``month`` 维度统计，进一步兜底月度成本。
* **累计总次数 / 总消耗**：以 ``total`` 维度统计，作为最终硬上限（0=不限）。
* **并发任务数**：按人、按群、全局三个层级的在途任务上限，纯内存计数。

费用采用「点数」模型：不同能力可以配置不同权重（例如生视频比生图贵），
因此 ``cost`` 既代表次数也代表相对成本。

数据落在 AstrBot 插件数据目录下的 SQLite，重载插件或重启 AstrBot 都不会重置。

并发说明：所有“检查 + 写入”都在同一个 SQLite 事务内完成，因此两个同时到达的
请求不可能一起越过最后一个名额。进程内额外用一把 ``asyncio.Lock`` 串行化写入，
避免 SQLite 写锁争用。
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .errors import QuotaDenied

STATUS_RESERVED = "reserved"
STATUS_SUCCESS = "success"
STATUS_VOID = "void"

SCOPE_USER = "user"
SCOPE_GROUP = "group"
SCOPE_GLOBAL = "global"

WINDOW_DAY = "day"
WINDOW_MONTH = "month"
WINDOW_TOTAL = "total"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    scope    TEXT    NOT NULL,
    subject  TEXT    NOT NULL,
    action   TEXT    NOT NULL,
    cost     REAL    NOT NULL,
    status   TEXT    NOT NULL,
    reason   TEXT    NOT NULL DEFAULT '',
    day      TEXT    NOT NULL,
    month    TEXT    NOT NULL,
    ts       REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quota_lookup
    ON quota_events (scope, subject, action, status, day);
CREATE INDEX IF NOT EXISTS idx_quota_window
    ON quota_events (scope, subject, status, ts);
CREATE INDEX IF NOT EXISTS idx_quota_month
    ON quota_events (month, status);
"""


def _clamp_limit(value: float) -> float:
    """把配置里的负数视为 0（0 = 不限制）。"""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return max(0.0, number)


@dataclass(frozen=True, slots=True)
class AttemptCap:
    """调用次数上限。

    ``limit<=0`` 表示不限制；``window_seconds<=0`` 表示不限时间窗
    （等价于「累计最多 limit 次」）。只要设了正数 limit 就会生效，
    避免出现「设了次数上限但因为窗口为 0 而永远拦不住」的陷阱。
    """

    limit: int
    window_seconds: float

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def since(self, now: float, *, day: str | None = None) -> float | None:
        """返回窗口起点；``None`` 表示累计口径。"""

        if self.window_seconds > 0:
            return now - self.window_seconds
        return None


@dataclass(frozen=True, slots=True)
class SuccessCap:
    """累计消耗上限。语义同 :class:`AttemptCap`。"""

    limit: float
    window_seconds: float

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def since(self, now: float, *, day: str | None = None) -> float | None:
        if self.window_seconds > 0:
            return now - self.window_seconds
        return None


@dataclass(frozen=True, slots=True)
class ActionPolicy:
    """单个能力的成本与限额策略。"""

    cost: float = 1.0
    user_cooldown: float = 0.0
    group_cooldown: float = 0.0
    user_attempts: AttemptCap | None = None
    group_attempts: AttemptCap | None = None
    user_success: SuccessCap | None = None
    group_success: SuccessCap | None = None
    daily_limit: float = 0.0
    monthly_limit: float = 0.0
    total_limit: float = 0.0
    user_concurrency: int = 0
    group_concurrency: int = 0
    global_concurrency: int = 0


@dataclass(slots=True)
class Reservation:
    """一次已受理的调用；必须 ``commit()`` 或 ``void()`` 收尾。

    一次受理会同时写入 global / user / group 三行记录，因此这里保存全部行 ID，
    收尾时必须整体改状态，否则用户与群的配额会永远停留在「预留」。
    """

    event_ids: tuple[int, ...]
    action: str
    cost: float
    user_id: str
    group_id: str
    action_policy: ActionPolicy

    @property
    def event_id(self) -> int:
        """兼容单行读取：返回 global 行的 ID。"""

        return self.event_ids[0] if self.event_ids else 0


@dataclass(slots=True)
class UsageSnapshot:
    """用于 ``/grok额度`` 展示的只读快照。"""

    action: str
    cost: float
    user_attempts_used: int = 0
    user_attempts_limit: int = 0
    user_attempts_window: float = 0.0
    group_attempts_used: int = 0
    group_attempts_limit: int = 0
    group_attempts_window: float = 0.0
    user_used: float = 0.0
    user_limit: float = 0.0
    user_window: float = 0.0
    group_used: float = 0.0
    group_limit: float = 0.0
    group_window: float = 0.0
    daily_used: float = 0.0
    daily_limit: float = 0.0
    monthly_used: float = 0.0
    monthly_limit: float = 0.0
    total_used: float = 0.0
    total_limit: float = 0.0
    user_cooldown_left: float = 0.0
    group_cooldown_left: float = 0.0


class ActionConcurrency:
    """内存并发计数器：按人、按群、全局三层在途任务限制。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str], int] = {}
        self._totals: dict[str, int] = {}

    def _key(self, scope: str, subject: str) -> tuple[str, str]:
        return (scope, subject)

    def snapshot(self) -> dict[tuple[str, str], int]:
        with self._lock:
            return dict(self._counts)

    def global_in_use(self) -> int:
        with self._lock:
            return self._totals.get(SCOPE_GLOBAL, 0)

    def global_limit_reached(self, policy: ActionPolicy) -> bool:
        if policy.global_concurrency <= 0:
            return False
        return self.global_in_use() >= policy.global_concurrency

    def try_acquire(self, policy: ActionPolicy, user_id: str, group_id: str) -> str:
        """尝试占用一个并发位；失败时返回中文拒绝原因，成功返回空串。"""

        limits = (
            (SCOPE_GLOBAL, "", policy.global_concurrency, "全局"),
            (SCOPE_USER, user_id, policy.user_concurrency, "你的"),
            (SCOPE_GROUP, group_id, policy.group_concurrency, "本群"),
        )
        with self._lock:
            for scope, subject, limit, label in limits:
                if scope == SCOPE_GLOBAL:
                    used = self._totals.get(scope, 0)
                else:
                    if not subject:
                        continue
                    used = self._counts.get(self._key(scope, subject), 0)
                if limit > 0 and used >= limit:
                    return f"{label}同时进行的任务已达上限（{limit}），请等当前任务结束后再试。"
            for scope, subject, limit, _label in limits:
                if limit <= 0:
                    continue
                if scope == SCOPE_GLOBAL:
                    self._totals[scope] = self._totals.get(scope, 0) + 1
                elif subject:
                    key = self._key(scope, subject)
                    self._counts[key] = self._counts.get(key, 0) + 1
        return ""

    def release(self, policy: ActionPolicy, user_id: str, group_id: str) -> None:
        with self._lock:
            if policy.global_concurrency > 0:
                self._totals[SCOPE_GLOBAL] = max(
                    0, self._totals.get(SCOPE_GLOBAL, 0) - 1
                )
            for scope, subject, limit in (
                (SCOPE_USER, user_id, policy.user_concurrency),
                (SCOPE_GROUP, group_id, policy.group_concurrency),
            ):
                if limit <= 0 or not subject:
                    continue
                key = self._key(scope, subject)
                self._counts[key] = max(0, self._counts.get(key, 0) - 1)


def _local_now(offset_hours: float, *, now: float | None = None) -> datetime:
    stamp = time.time() if now is None else now
    tz = timezone(timedelta(hours=offset_hours))
    return datetime.fromtimestamp(stamp, tz=tz)


def _window_key(offset_hours: float, window: str, *, now: float | None = None) -> str:
    local = _local_now(offset_hours, now=now)
    if window == WINDOW_MONTH:
        return local.strftime("%Y-%m")
    if window == WINDOW_TOTAL:
        return "total"
    return local.strftime("%Y-%m-%d")


def _format_wait(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds >= 60:
        minutes, rest = divmod(int(round(seconds)), 60)
        if minutes >= 60:
            hours, minutes = divmod(minutes, 60)
            return f"{hours} 小时 {minutes} 分钟"
        if rest and minutes < 5:
            return f"{minutes} 分 {rest} 秒"
        return f"{minutes} 分钟"
    if seconds >= 1:
        return f"{int(round(seconds))} 秒"
    return "不到 1 秒"


class QuotaEngine:
    """SQLite 支撑的配额/冷却/并发引擎。"""

    def __init__(
        self,
        db_path: Path,
        *,
        timezone_offset: float = 8.0,
        policies: dict[str, ActionPolicy] | None = None,
        bypass: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = Path(db_path)
        self.timezone_offset = float(timezone_offset)
        self.policies: dict[str, ActionPolicy] = dict(policies or {})
        self.bypass = bypass or (lambda: False)
        self._clock = clock
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self.concurrency = ActionConcurrency()
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.close()

    def reconfigure(
        self,
        *,
        timezone_offset: float | None = None,
        policies: dict[str, ActionPolicy] | None = None,
    ) -> None:
        """插件重载/配置变更后刷新策略，不丢历史数据。"""

        if timezone_offset is not None:
            self.timezone_offset = float(timezone_offset)
        if policies is not None:
            self.policies = dict(policies)

    def policy_for(self, action: str) -> ActionPolicy:
        return self.policies.get(action, ActionPolicy())

    def check_concurrency_only(
        self, action: str, user_id: str, group_id: str
    ) -> None:
        """只校验全局并发上限，跳过配额与冷却。

        用于「管理员跳过限流」：并发上限保护的是上游服务和内存，
        不应该被任何身份绕过，但配额属于成本控制，管理员可以豁免。
        占用与释放仍由 :meth:`reserve` / :meth:`commit` 正常处理。
        """

        if self.bypass():
            return
        policy = self.policy_for(action)
        if self.concurrency.global_limit_reached(policy):
            raise self._deny(
                f"全局同时进行的任务已达上限（{policy.global_concurrency}），请稍后再试。",
                reason="global_concurrency",
            )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _day(self) -> str:
        return _window_key(self.timezone_offset, WINDOW_DAY, now=self._clock())

    def _month(self) -> str:
        return _window_key(self.timezone_offset, WINDOW_MONTH, now=self._clock())

    def _spent(
        self,
        scope: str,
        subject: str,
        action: str | None,
        *,
        since: float | None = None,
        day: str | None = None,
        month: str | None = None,
        total: bool = False,
    ) -> float:
        clauses = ["status = ?", "scope = ?"]
        params: list[object] = [STATUS_SUCCESS, scope]
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if total:
            pass
        elif day is not None:
            clauses.append("day = ?")
            params.append(day)
        elif month is not None:
            clauses.append("month = ?")
            params.append(month)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since)
        sql = f"SELECT COALESCE(SUM(cost), 0) AS total FROM quota_events WHERE {' AND '.join(clauses)}"  # noqa: E501
        row = self._conn.execute(sql, params).fetchone()
        return float(row["total"] or 0.0)

    def _attempts(
        self,
        scope: str,
        subject: str,
        action: str,
        *,
        since: float | None = None,
        day: str | None = None,
    ) -> int:
        clauses = ["scope = ?", "action = ?"]
        params: list[object] = [scope, action]
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        if day is not None:
            clauses.append("day = ?")
            params.append(day)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since)
        sql = f"SELECT COUNT(*) AS n FROM quota_events WHERE {' AND '.join(clauses)}"  # noqa: E501
        row = self._conn.execute(sql, params).fetchone()
        return int(row["n"] or 0)

    def _last_ts(self, scope: str, subject: str, action: str) -> float:
        if not subject:
            return 0.0
        row = self._conn.execute(
            "SELECT MAX(ts) AS last FROM quota_events "
            "WHERE scope = ? AND subject = ? AND action = ?",
            (scope, subject, action),
        ).fetchone()
        return float(row["last"] or 0.0) if row else 0.0

    def _cooldown_left(self, scope: str, subject: str, action: str, cooldown: float) -> float:
        if cooldown <= 0 or not subject:
            return 0.0
        last = self._last_ts(scope, subject, action)
        if last <= 0:
            return 0.0
        return max(0.0, cooldown - (self._clock() - last))

    def _insert(
        self,
        *,
        scope: str,
        subject: str,
        action: str,
        cost: float,
        status: str,
        reason: str = "",
    ) -> int:
        cursor = self._conn.execute(
            "INSERT INTO quota_events "
            "(scope, subject, action, cost, status, reason, day, month, ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                scope,
                subject,
                action,
                float(cost),
                status,
                reason,
                self._day(),
                self._month(),
                self._clock(),
            ),
        )
        return int(cursor.lastrowid or 0)

    # ------------------------------------------------------------------
    # 预检与受理
    # ------------------------------------------------------------------
    def _deny(self, message: str, *, reason: str, retry_after: float = 0.0) -> QuotaDenied:
        return QuotaDenied(message, reason=reason, retry_after=retry_after)

    def check(self, action: str, user_id: str, group_id: str) -> None:
        """只做校验，不写入。通过返回 ``None``，否则抛 :class:`QuotaDenied`。"""

        if self.bypass():
            return
        policy = self.policy_for(action)
        now = self._clock()

        group_left = self._cooldown_left(
            SCOPE_GROUP, group_id, action, policy.group_cooldown
        )
        if group_left > 0:
            raise self._deny(
                f"本群该功能冷却中，请在约 {_format_wait(group_left)} 后再试。",
                reason="group_cooldown",
                retry_after=group_left,
            )
        user_left = self._cooldown_left(
            SCOPE_USER, user_id, action, policy.user_cooldown
        )
        if user_left > 0:
            raise self._deny(
                f"你的冷却时间未结束，请在约 {_format_wait(user_left)} 后再试。",
                reason="user_cooldown",
                retry_after=user_left,
            )

        if policy.user_attempts and policy.user_attempts.enabled:
            used = self._attempts(
                SCOPE_USER,
                user_id,
                action,
                since=policy.user_attempts.since(now),
            )
            if used >= policy.user_attempts.limit:
                scope_desc = (
                    _format_wait(policy.user_attempts.window_seconds)
                    if policy.user_attempts.window_seconds > 0
                    else "累计"
                )
                raise self._deny(
                    f"你在{scope_desc}范围已达调用上限（{policy.user_attempts.limit} 次），"
                    "请稍后再试。",
                    reason="user_attempt_window",
                    retry_after=policy.user_attempts.window_seconds,
                )
        if group_id and policy.group_attempts and policy.group_attempts.enabled:
            used = self._attempts(
                SCOPE_GROUP,
                group_id,
                action,
                since=policy.group_attempts.since(now),
            )
            if used >= policy.group_attempts.limit:
                scope_desc = (
                    _format_wait(policy.group_attempts.window_seconds)
                    if policy.group_attempts.window_seconds > 0
                    else "累计"
                )
                raise self._deny(
                    f"本群在{scope_desc}范围已达调用上限（{policy.group_attempts.limit} 次），"
                    "请稍后再试。",
                    reason="group_attempt_window",
                    retry_after=policy.group_attempts.window_seconds,
                )

        if policy.user_success and policy.user_success.enabled:
            used = self._spent(
                SCOPE_USER,
                user_id,
                action,
                since=policy.user_success.since(now),
            )
            if used + policy.cost > policy.user_success.limit + 1e-9:
                scope_desc = (
                    _format_wait(policy.user_success.window_seconds)
                    if policy.user_success.window_seconds > 0
                    else "累计"
                )
                raise self._deny(
                    f"你在{scope_desc}范围的额度已用完"
                    f"（已用 {used:g}/{policy.user_success.limit:g}），请稍后再试。",
                    reason="user_success_window",
                    retry_after=policy.user_success.window_seconds,
                )
        if group_id and policy.group_success and policy.group_success.enabled:
            used = self._spent(
                SCOPE_GROUP,
                group_id,
                action,
                since=policy.group_success.since(now),
            )
            if used + policy.cost > policy.group_success.limit + 1e-9:
                scope_desc = (
                    _format_wait(policy.group_success.window_seconds)
                    if policy.group_success.window_seconds > 0
                    else "累计"
                )
                raise self._deny(
                    f"本群在{scope_desc}范围的额度已用完"
                    f"（已用 {used:g}/{policy.group_success.limit:g}）。",
                    reason="group_success_window",
                    retry_after=policy.group_success.window_seconds,
                )

        daily_limit = _clamp_limit(policy.daily_limit)
        if daily_limit > 0:
            used = self._spent(SCOPE_GLOBAL, "", None, day=self._day())
            if used + policy.cost > daily_limit + 1e-9:
                raise self._deny(
                    f"今日额度已用完（已用 {used:g}/{daily_limit:g}），"
                    "请在每日刷新后重试。",
                    reason="daily_limit",
                )
        monthly_limit = _clamp_limit(policy.monthly_limit)
        if monthly_limit > 0:
            used = self._spent(SCOPE_GLOBAL, "", None, month=self._month())
            if used + policy.cost > monthly_limit + 1e-9:
                raise self._deny(
                    f"本月额度已用完（已用 {used:g}/{monthly_limit:g}），请下月再试。",
                    reason="monthly_limit",
                )
        total_limit = _clamp_limit(policy.total_limit)
        if total_limit > 0:
            used = self._spent(SCOPE_GLOBAL, "", None, total=True)
            if used + policy.cost > total_limit + 1e-9:
                raise self._deny(
                    f"累计额度已用完（已用 {used:g}/{total_limit:g}），请联系管理员。",
                    reason="total_limit",
                )

    def record_rejection(
        self, action: str, user_id: str, group_id: str, *, reason: str
    ) -> None:
        """记录一次未进入生成的尝试（例如内容被拒）。

        这类记录会占用“调用频率”和“冷却”，但因为是 ``void`` 状态，
        不消耗成功配额——用户并没有拿到结果，不应该被计费。
        """

        try:
            self._conn.execute("BEGIN IMMEDIATE")
            self._insert(
                scope=SCOPE_GLOBAL,
                subject="",
                action=action,
                cost=0.0,
                status=STATUS_VOID,
                reason=reason,
            )
            if user_id:
                self._insert(
                    scope=SCOPE_USER,
                    subject=user_id,
                    action=action,
                    cost=0.0,
                    status=STATUS_VOID,
                    reason=reason,
                )
            if group_id:
                self._insert(
                    scope=SCOPE_GROUP,
                    subject=group_id,
                    action=action,
                    cost=0.0,
                    status=STATUS_VOID,
                    reason=reason,
                )
            self._conn.commit()
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                self._conn.rollback()

    async def reserve(
        self, action: str, user_id: str, group_id: str, *, skip_limits: bool = False
    ) -> Reservation:
        """校验限流并占位。失败抛 :class:`QuotaDenied`。

        ``skip_limits=True`` 用于管理员豁免：跳过配额、冷却与窗口限制，
        但**仍然占用并发位**，因此全局并发上限对任何人都生效。

        成功后必须调用 :meth:`commit` 或 :meth:`void`；推荐使用
        :meth:`session` 上下文管理器。
        """

        policy = self.policy_for(action)
        denial = self.concurrency.try_acquire(policy, user_id, group_id)
        if denial:
            raise self._deny(denial, reason="concurrency")
        try:
            async with self._lock:
                if not skip_limits and not self.bypass():
                    self.check(action, user_id, group_id)
                self._conn.execute("BEGIN IMMEDIATE")
                event_ids = [
                    self._insert(
                        scope=SCOPE_GLOBAL,
                        subject="",
                        action=action,
                        cost=policy.cost,
                        status=STATUS_RESERVED,
                    )
                ]
                if user_id:
                    event_ids.append(
                        self._insert(
                            scope=SCOPE_USER,
                            subject=user_id,
                            action=action,
                            cost=policy.cost,
                            status=STATUS_RESERVED,
                        )
                    )
                if group_id:
                    event_ids.append(
                        self._insert(
                            scope=SCOPE_GROUP,
                            subject=group_id,
                            action=action,
                            cost=policy.cost,
                            status=STATUS_RESERVED,
                        )
                    )
                self._conn.commit()
        except BaseException:
            self.concurrency.release(policy, user_id, group_id)
            raise
        return Reservation(
            event_ids=tuple(event_ids),
            action=action,
            cost=policy.cost,
            user_id=user_id,
            group_id=group_id,
            action_policy=policy,
        )

    def _set_status(
        self, event_ids: tuple[int, ...], status: str, *, reason: str = ""
    ) -> None:
        if not event_ids:
            return
        placeholders = ",".join("?" for _ in event_ids)
        self._conn.execute(
            f"UPDATE quota_events SET status = ?, reason = ? WHERE id IN ({placeholders})",  # noqa: E501
            (status, reason, *event_ids),
        )

    async def commit(self, reservation: Reservation, *, reason: str = "") -> None:
        """确认调用成功：把预留位转成真实消耗。"""

        async with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._set_status(reservation.event_ids, STATUS_SUCCESS, reason=reason)
                self._conn.commit()
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()
        self.concurrency.release(
            reservation.action_policy, reservation.user_id, reservation.group_id
        )

    async def void(self, reservation: Reservation, *, reason: str = "") -> None:
        """调用失败或取消：释放预留位，不计入成功配额，但保留调用频率记录。"""

        async with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._set_status(reservation.event_ids, STATUS_VOID, reason=reason)
                self._conn.commit()
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()
        self.concurrency.release(
            reservation.action_policy, reservation.user_id, reservation.group_id
        )

    @contextlib.asynccontextmanager
    async def session(self, action: str, user_id: str, group_id: str):
        """``async with`` 形式的受理：正常结束按成功计费，异常自动释放。"""

        reservation = await self.reserve(action, user_id, group_id)
        try:
            yield reservation
        except BaseException:
            await self.void(reservation, reason="exception")
            raise
        else:
            await self.commit(reservation)

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    def snapshot(self, action: str, user_id: str, group_id: str) -> UsageSnapshot:
        """汇总当前用量。

        用量始终计算（这些都是一次聚合查询，很便宜）；只有「上限」字段在未配置
        时为 0。这样 ``/grok额度`` 即使没设上限也能显示已用点数，便于评估成本。
        """

        policy = self.policy_for(action)
        now = self._clock()
        snap = UsageSnapshot(action=action, cost=policy.cost)

        if policy.user_attempts:
            snap.user_attempts_limit = policy.user_attempts.limit
            snap.user_attempts_window = policy.user_attempts.window_seconds
            if policy.user_attempts.enabled and user_id:
                snap.user_attempts_used = self._attempts(
                    SCOPE_USER,
                    user_id,
                    action,
                    since=policy.user_attempts.since(now),
                )
        if policy.group_attempts:
            snap.group_attempts_limit = policy.group_attempts.limit
            snap.group_attempts_window = policy.group_attempts.window_seconds
            if policy.group_attempts.enabled and group_id:
                snap.group_attempts_used = self._attempts(
                    SCOPE_GROUP,
                    group_id,
                    action,
                    since=policy.group_attempts.since(now),
                )
        if policy.user_success:
            snap.user_limit = policy.user_success.limit
            snap.user_window = policy.user_success.window_seconds
            if policy.user_success.enabled and user_id:
                snap.user_used = self._spent(
                    SCOPE_USER,
                    user_id,
                    action,
                    since=policy.user_success.since(now),
                )
        if policy.group_success:
            snap.group_limit = policy.group_success.limit
            snap.group_window = policy.group_success.window_seconds
            if policy.group_success.enabled and group_id:
                snap.group_used = self._spent(
                    SCOPE_GROUP,
                    group_id,
                    action,
                    since=policy.group_success.since(now),
                )

        snap.daily_limit = _clamp_limit(policy.daily_limit)
        snap.daily_used = self._spent(SCOPE_GLOBAL, "", None, day=self._day())
        snap.monthly_limit = _clamp_limit(policy.monthly_limit)
        snap.monthly_used = self._spent(SCOPE_GLOBAL, "", None, month=self._month())
        snap.total_limit = _clamp_limit(policy.total_limit)
        snap.total_used = self._spent(SCOPE_GLOBAL, "", None, total=True)

        snap.user_cooldown_left = self._cooldown_left(
            SCOPE_USER, user_id, action, policy.user_cooldown
        )
        snap.group_cooldown_left = self._cooldown_left(
            SCOPE_GROUP, group_id, action, policy.group_cooldown
        )
        return snap

    def recent_events(
        self, *, limit: int = 20, scope: str | None = None, subject: str | None = None
    ) -> list[dict[str, object]]:
        clauses: list[str] = []
        params: list[object] = []
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self._conn.execute(
            f"SELECT * FROM quota_events {where} ORDER BY id DESC LIMIT ?", params
        ).fetchall()
        return [dict(row) for row in rows]

    def reset(self, *, scope: str | None = None, subject: str | None = None) -> int:
        """管理员手动清零：可按范围/对象清除记录，返回删除行数。"""

        clauses: list[str] = []
        params: list[object] = []
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = self._conn.execute(f"DELETE FROM quota_events {where}", params)
        self._conn.commit()
        return int(cursor.rowcount or 0)

    def purge_before(self, cutoff: float) -> int:
        """清理过老的记录，避免库无限增长。"""

        cursor = self._conn.execute(
            "DELETE FROM quota_events WHERE ts < ? AND status != ?",
            (float(cutoff), STATUS_SUCCESS),
        )
        self._conn.commit()
        return int(cursor.rowcount or 0)

    def db_size_bytes(self) -> int:
        with contextlib.suppress(OSError):
            return self.db_path.stat().st_size
        return 0

