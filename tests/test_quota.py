"""配额、冷却与每日刷新的核心行为测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from astrbot_plugin_grok_uuapi.errors import QuotaDenied
from astrbot_plugin_grok_uuapi.quota import (
    ActionPolicy,
    AttemptCap,
    QuotaEngine,
    SuccessCap,
)


class FakeClock:
    """可手动推进的时钟，用于验证窗口与跨天刷新。"""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_engine(
    tmp_path: Path,
    *,
    clock: FakeClock | None = None,
    policies: dict[str, ActionPolicy] | None = None,
    tz: float = 8.0,
) -> QuotaEngine:
    return QuotaEngine(
        tmp_path / "quota.sqlite3",
        timezone_offset=tz,
        policies=policies
        or {"image": ActionPolicy(cost=1.0, user_cooldown=0, group_cooldown=0)},
        clock=clock or FakeClock(),
    )


# ----------------------------------------------------------------------
# 冷却
# ----------------------------------------------------------------------
def test_user_cooldown_blocks_immediate_second_call(tmp_path: Path) -> None:
    clock = FakeClock()
    engine = make_engine(
        tmp_path, clock=clock, policies={"image": ActionPolicy(user_cooldown=60)}
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u1", "g1")
        assert excinfo.value.reason == "user_cooldown"
        assert 0 < excinfo.value.retry_after <= 60
        clock.advance(61)
        async with engine.session("image", "u1", "g1"):
            pass

    asyncio.run(scenario())
    engine.close()


def test_group_cooldown_is_shared_by_all_members(tmp_path: Path) -> None:
    clock = FakeClock()
    engine = make_engine(
        tmp_path, clock=clock, policies={"image": ActionPolicy(group_cooldown=30)}
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        # 另一个用户，但同一个群 -> 被群冷却拦住。
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u2", "g1")
        assert excinfo.value.reason == "group_cooldown"
        # 另一个群的用户可以正常调用。
        async with engine.session("image", "u2", "g2"):
            pass

    asyncio.run(scenario())
    engine.close()


def test_private_chat_skips_group_limits(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path,
        policies={
            "image": ActionPolicy(
                group_cooldown=999,
                group_attempts=AttemptCap(limit=1, window_seconds=3600),
                group_success=SuccessCap(limit=1, window_seconds=3600),
            )
        },
    )

    async def scenario() -> None:
        for _ in range(3):
            async with engine.session("image", "u1", ""):
                pass

    asyncio.run(scenario())
    engine.close()


# ----------------------------------------------------------------------
# 调用次数窗口
# ----------------------------------------------------------------------
def test_attempt_window_counts_failures_too(tmp_path: Path) -> None:
    """失败与拒绝也要计入调用次数，否则可以用失败刷接口。"""

    clock = FakeClock()
    engine = make_engine(
        tmp_path,
        clock=clock,
        policies={
            "image": ActionPolicy(
                user_attempts=AttemptCap(limit=2, window_seconds=600)
            )
        },
    )

    async def scenario() -> None:
        # 一次成功 + 一次失败（void），第三次应被拒。
        async with engine.session("image", "u1", "g1"):
            pass
        reservation = await engine.reserve("image", "u1", "g1")
        await engine.void(reservation, reason="upstream_error")
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u1", "g1")
        assert excinfo.value.reason == "user_attempt_window"
        clock.advance(601)
        async with engine.session("image", "u1", "g1"):
            pass

    asyncio.run(scenario())
    engine.close()


def test_group_attempt_window(tmp_path: Path) -> None:
    clock = FakeClock()
    engine = make_engine(
        tmp_path,
        clock=clock,
        policies={
            "image": ActionPolicy(
                group_attempts=AttemptCap(limit=2, window_seconds=600)
            )
        },
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        async with engine.session("image", "u2", "g1"):
            pass
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u3", "g1")
        assert excinfo.value.reason == "group_attempt_window"

    asyncio.run(scenario())
    engine.close()


# ----------------------------------------------------------------------
# 成功配额
# ----------------------------------------------------------------------
def test_success_quota_only_charges_successful_calls(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path,
        policies={
            "image": ActionPolicy(
                cost=1.0, user_success=SuccessCap(limit=2, window_seconds=3600)
            )
        },
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        # 失败调用释放预留位，不成配额。
        reservation = await engine.reserve("image", "u1", "g1")
        await engine.void(reservation, reason="upstream_error")
        snap = engine.snapshot("image", "u1", "g1")
        assert snap.user_used == 1.0

        async with engine.session("image", "u1", "g1"):
            pass
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u1", "g1")
        assert excinfo.value.reason == "user_success_window"

    asyncio.run(scenario())
    engine.close()


def test_cost_weighting_makes_video_more_expensive(tmp_path: Path) -> None:
    """点数模型：一次视频相当于若干张图，用于管控成本。"""

    engine = make_engine(
        tmp_path,
        policies={
            "image": ActionPolicy(cost=1.0, user_success=SuccessCap(10, 3600)),
            "video": ActionPolicy(cost=10.0, user_success=SuccessCap(10, 3600)),
        },
    )

    async def scenario() -> None:
        async with engine.session("video", "u1", "g1"):
            pass
        snap = engine.snapshot("video", "u1", "g1")
        assert snap.user_used == 10.0
        # 视频配额已被一次用满。
        with pytest.raises(QuotaDenied):
            await engine.reserve("video", "u1", "g1")
        # 图片配额是完全独立的一条链，仍然可用。
        async with engine.session("image", "u1", "g1"):
            pass

    asyncio.run(scenario())
    engine.close()


# ----------------------------------------------------------------------
# 每日 / 每月刷新
# ----------------------------------------------------------------------
def test_daily_limit_refreshes_at_local_midnight(tmp_path: Path) -> None:
    # 固定到 UTC+8 的 2024-01-01 23:30（= UTC 2024-01-01 15:30）
    clock = FakeClock(start=1_704_123_000.0)
    engine = make_engine(
        tmp_path,
        clock=clock,
        tz=8.0,
        policies={"image": ActionPolicy(cost=5.0, daily_limit=5.0)},
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u1", "g1")
        assert excinfo.value.reason == "daily_limit"

        # 推进到次日（本地时间已经跨天）。
        clock.advance(2 * 3600)
        async with engine.session("image", "u1", "g1"):
            pass

    asyncio.run(scenario())
    engine.close()


def test_daily_limit_uses_configured_timezone(tmp_path: Path) -> None:
    """同一时刻在不同时区可能属于不同的一天。"""

    instant = 1_704_123_000.0  # UTC+8 的 2024-01-01 23:30 == UTC 的 15:30
    policies = {"image": ActionPolicy(cost=1.0, daily_limit=1.0)}

    def run(tz: float) -> bool:
        clock = FakeClock(instant)
        engine = QuotaEngine(
            tmp_path / f"q{tz}.sqlite3",
            timezone_offset=tz,
            policies=policies,
            clock=clock,
        )

        async def scenario() -> bool:
            async with engine.session("image", "u1", "g1"):
                pass
            clock.advance(2 * 3600)  # +2h => UTC+8 已跨天，UTC 尚未跨天
            try:
                await engine.reserve("image", "u1", "g1")
            except QuotaDenied:
                return False
            return True

        try:
            return asyncio.run(scenario())
        finally:
            engine.close()

    # UTC+8 跨天 -> 允许；UTC 同一天 -> 拒绝。
    assert run(8.0) is True
    assert run(0.0) is False


def test_monthly_limit(tmp_path: Path) -> None:
    clock = FakeClock(start=1_704_123_000.0)
    engine = make_engine(
        tmp_path,
        clock=clock,
        tz=8.0,
        policies={"image": ActionPolicy(cost=3.0, monthly_limit=5.0)},
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u1", "g1")
        assert excinfo.value.reason == "monthly_limit"

    asyncio.run(scenario())
    engine.close()


def test_total_limit_is_never_reset(tmp_path: Path) -> None:
    clock = FakeClock()
    engine = make_engine(
        tmp_path,
        clock=clock,
        policies={"image": ActionPolicy(cost=1.0, total_limit=2.0)},
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        clock.advance(86400 * 40)
        async with engine.session("image", "u1", "g2"):
            pass
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u2", "g3")
        assert excinfo.value.reason == "total_limit"

    asyncio.run(scenario())
    engine.close()


def test_zero_limits_mean_unlimited(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path,
        policies={
            "image": ActionPolicy(
                cost=1.0,
                user_cooldown=0,
                user_attempts=AttemptCap(0, 600),
                user_success=SuccessCap(0, 3600),
                daily_limit=0.0,
                monthly_limit=0.0,
                total_limit=0.0,
                user_concurrency=0,
                group_concurrency=0,
                global_concurrency=0,
            )
        },
    )

    async def scenario() -> None:
        for _ in range(25):
            async with engine.session("image", "u1", "g1"):
                pass

    asyncio.run(scenario())
    engine.close()


# ----------------------------------------------------------------------
# 并发
# ----------------------------------------------------------------------
def test_concurrency_limit_rejects_second_inflight_task(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path,
        policies={"image": ActionPolicy(user_concurrency=1, group_concurrency=1)},
    )

    async def scenario() -> None:
        first = await engine.reserve("image", "u1", "g1")
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u1", "g1")
        assert excinfo.value.reason == "concurrency"
        await engine.commit(first)
        # 释放后可以再次受理。
        second = await engine.reserve("image", "u1", "g1")
        await engine.commit(second)

    asyncio.run(scenario())
    engine.close()


def test_global_concurrency_spans_users_and_groups(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path,
        policies={"image": ActionPolicy(global_concurrency=1)},
    )

    async def scenario() -> None:
        first = await engine.reserve("image", "u1", "g1")
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u2", "g2")
        assert excinfo.value.reason == "concurrency"
        await engine.void(first)

    asyncio.run(scenario())
    engine.close()


def test_exception_inside_session_releases_reservation(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path, policies={"image": ActionPolicy(user_concurrency=1, cost=1.0)}
    )

    async def scenario() -> None:
        with pytest.raises(RuntimeError):
            async with engine.session("image", "u1", "g1"):
                raise RuntimeError("boom")
        # 预留位已经释放，且没有计入成功配额。
        assert engine.snapshot("image", "u1", "g1").user_used == 0.0
        async with engine.session("image", "u1", "g1"):
            pass

    asyncio.run(scenario())
    engine.close()


# ----------------------------------------------------------------------
# 持久化、重置与清理
# ----------------------------------------------------------------------
def test_quota_survives_reopen(tmp_path: Path) -> None:
    db = tmp_path / "quota.sqlite3"
    policies = {"image": ActionPolicy(cost=1.0, total_limit=2.0)}

    async def first() -> None:
        engine = QuotaEngine(db, policies=policies, clock=FakeClock())
        try:
            async with engine.session("image", "u1", "g1"):
                pass
        finally:
            engine.close()

    asyncio.run(first())

    async def second() -> None:
        engine = QuotaEngine(db, policies=policies, clock=FakeClock())
        try:
            assert engine.snapshot("image", "u1", "g1").total_used == 1.0
            async with engine.session("image", "u1", "g1"):
                pass
            with pytest.raises(QuotaDenied):
                await engine.reserve("image", "u1", "g1")
        finally:
            engine.close()

    asyncio.run(second())


def test_reset_clears_records(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path, policies={"image": ActionPolicy(cost=1.0, daily_limit=1.0)}
    )

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        with pytest.raises(QuotaDenied):
            await engine.reserve("image", "u1", "g1")
        removed = engine.reset()
        assert removed > 0
        async with engine.session("image", "u1", "g1"):
            pass

    asyncio.run(scenario())
    engine.close()


def test_bypass_skips_all_limits(tmp_path: Path) -> None:
    engine = QuotaEngine(
        tmp_path / "quota.sqlite3",
        policies={"image": ActionPolicy(cost=1.0, user_cooldown=999, total_limit=1.0)},
        bypass=lambda: True,
        clock=FakeClock(),
    )

    async def scenario() -> None:
        for _ in range(5):
            async with engine.session("image", "u1", "g1"):
                pass

    asyncio.run(scenario())
    engine.close()


def test_record_rejection_consumes_attempt_budget(tmp_path: Path) -> None:
    engine = make_engine(
        tmp_path,
        policies={
            "image": ActionPolicy(user_attempts=AttemptCap(1, 600), cost=1.0)
        },
    )

    async def scenario() -> None:
        engine.record_rejection("image", "u1", "g1", reason="moderation")
        with pytest.raises(QuotaDenied) as excinfo:
            await engine.reserve("image", "u1", "g1")
        assert excinfo.value.reason == "user_attempt_window"
        # 被拒的调用不消耗成功配额。
        assert engine.snapshot("image", "u1", "g1").user_used == 0.0

    asyncio.run(scenario())
    engine.close()


def test_recent_events_and_purge(tmp_path: Path) -> None:
    clock = FakeClock()
    engine = make_engine(tmp_path, clock=clock, policies={"image": ActionPolicy()})

    async def scenario() -> None:
        async with engine.session("image", "u1", "g1"):
            pass
        # 一条失败记录，用于验证清理确实生效。
        failed = await engine.reserve("image", "u2", "g2")
        await engine.void(failed, reason="upstream_error")

        events = engine.recent_events(limit=10)
        assert events and events[0]["action"] == "image"

        clock.advance(86400 * 100)
        # 清理 30 天前的非成功记录。
        removed = engine.purge_before(clock.now - 86400 * 30)
        assert removed > 0
        # 全局限额按所有成功消耗累计，因此 u2 看到的 total_used 也是 1.0；
        # 关键在于成功记录没有被清理掉，长期统计不丢。
        assert engine.snapshot("image", "u1", "g1").daily_limit == 0.0
        assert engine.snapshot("image", "u1", "g1").total_used == 1.0
        assert engine.snapshot("image", "u2", "g2").total_used == 1.0
        # 失败记录已被清除，只剩成功记录。
        assert all(row["status"] == "success" for row in engine.recent_events(limit=10))

    asyncio.run(scenario())
    engine.close()
