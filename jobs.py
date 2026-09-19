"""后台任务池。

图片、尤其是视频的生成时间远超 AstrBot 工具调用的默认超时，
因此插件采用「立即受理 + 后台生成 + 完成后回推」的模式：

* LLM 工具调用会立刻拿到受理结果，不会被 60 秒超时打断；
* 生成完成后通过保存好的 ``unified_msg_origin`` 主动发送结果；
* 任务异常不会静默丢失，会记录日志并通过回调告知用户。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .errors import GrokSuiteError

logger = logging.getLogger("astrbot_plugin_grok_uuapi")


@dataclass(slots=True)
class JobSpec:
    """一次后台生成的完整上下文快照。

    在受理时就冻结发起人、会话来源和参数，避免群聊里连续请求互相串用。
    """

    job_id: str
    user_id: str
    group_id: str
    unified_msg_origin: str
    action: str
    prompt: str
    source: str = "LLM"
    extra: dict[str, object] = field(default_factory=dict)


class MediaJobManager:
    """有上限的并发后台任务管理器，支持优雅关闭。

    并发上限既可以固定传入，也可以通过 ``limit_getter`` 动态读取
    （这样改配置后立即生效，不需要重载插件）。
    """

    def __init__(
        self,
        *,
        max_concurrent: int = 3,
        limit_getter: Callable[[], int] | None = None,
    ) -> None:
        self._fixed_limit = max(1, int(max_concurrent))
        self._limit_getter = limit_getter
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False

    @property
    def active_count(self) -> int:
        return len(self._tasks)

    @property
    def max_concurrent(self) -> int:
        """当前生效的并发上限；``0`` 表示不限制。"""

        if self._limit_getter is not None:
            try:
                return max(0, int(self._limit_getter()))
            except Exception:  # noqa: BLE001 - 读配置失败时退回固定值
                return self._fixed_limit
        return self._fixed_limit

    def can_accept(self) -> bool:
        if self._closing:
            return False
        limit = self.max_concurrent
        return limit <= 0 or len(self._tasks) < limit

    def spawn(
        self,
        spec: JobSpec,
        work: Callable[[JobSpec], Awaitable[None]],
        *,
        on_error: Callable[[JobSpec, BaseException], Awaitable[None]] | None = None,
    ) -> asyncio.Task[None]:
        """启动一个后台任务。调用方需保证任务确实会被创建（已检查容量）。"""

        task = asyncio.create_task(self._run(spec, work, on_error), name=spec.job_id)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run(
        self,
        spec: JobSpec,
        work: Callable[[JobSpec], Awaitable[None]],
        on_error: Callable[[JobSpec, BaseException], Awaitable[None]] | None,
    ) -> None:
        try:
            await work(spec)
        except asyncio.CancelledError:
            logger.info("后台任务 %s 已取消。", spec.job_id)
            raise
        except GrokSuiteError as exc:
            logger.warning("后台任务 %s 失败：%s（%s）", spec.job_id, exc.public_message, exc.detail)
            await self._notify_error(spec, on_error, exc)
        except Exception as exc:  # noqa: BLE001 - 后台任务必须兜底
            logger.exception("后台任务 %s 出现未预期异常。", spec.job_id)
            await self._notify_error(spec, on_error, exc)

    @staticmethod
    async def _notify_error(
        spec: JobSpec,
        on_error: Callable[[JobSpec, BaseException], Awaitable[None]] | None,
        exc: BaseException,
    ) -> None:
        if on_error is None:
            return
        try:
            await on_error(spec, exc)
        except Exception:  # noqa: BLE001
            logger.exception("后台任务 %s 的错误回调本身出错。", spec.job_id)

    async def shutdown(self, *, timeout: float = 20.0) -> None:
        """停止受理并等待在途任务收尾（插件重载/卸载时调用）。"""

        self._closing = True
        pending = [task for task in self._tasks if not task.done()]
        if not pending:
            return
        logger.info("等待 %d 个后台生成任务结束……", len(pending))
        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        for task in still_pending:
            task.cancel()
        if still_pending:
            with contextlib.suppress(Exception):
                await asyncio.wait(still_pending, timeout=5.0)
        logger.info("后台任务收尾完成（完成 %d，取消 %d）。", len(done), len(still_pending))
