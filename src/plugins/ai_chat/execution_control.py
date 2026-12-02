"""Execution fences shared by tools, models and delivery workers."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable

from .billing_context import drain


async def guarded_wait(awaitable, current, *, timeout=45, interval=0.2):
    task = asyncio.create_task(awaitable)
    try:
        async with asyncio.timeout(timeout):
            while True:
                await current()
                done, _ = await asyncio.wait({task}, timeout=interval)
                if done:
                    result = task.result()
                    await current()
                    return result
    finally:
        if not task.done():
            task.cancel()
            # A current/timeout failure may already be draining the cancelled
            # model when its outer worker is cancelled. Never forward that
            # second cancellation into the same socket/known-usage cleanup.
            with suppress(asyncio.CancelledError):
                await drain(task)


@dataclass(frozen=True)
class Work:
    endpoint: str
    generation: int
    kind: str
    job_id: int | None


class ConversationTasks:
    def __init__(self):
        self.active = {}

    @contextmanager
    def track(self, endpoint, generation, *, kind='turn', job_id=None):
        task = asyncio.current_task()
        previous = self.active.get(task)
        self.active[task] = Work(endpoint,generation,kind,job_id)
        try:
            yield
        finally:
            if previous is None:
                self.active.pop(task,None)
            else:
                self.active[task] = previous

    def interrupt(self, endpoint, *, before_generation=None, kind=None):
        for task,work in tuple(self.active.items()):
            if (work.endpoint==endpoint and (kind is None or work.kind==kind)
                    and (before_generation is None or work.generation<before_generation)
                    and not task.cancelling()):
                task.cancel()

    def cancel_jobs(self, jobs):
        for task,work in tuple(self.active.items()):
            if work.job_id in jobs and not task.cancelling():
                task.cancel()


class MigrationDenied(ValueError):
    def __init__(self, reason="migration_unavailable"):
        super().__init__(reason)


@dataclass(frozen=True)
class JobFence:
    job_id: int
    owner: str
    attempt: int
    check: Callable[[], bool]
    lease_generation: int | None = None
    transaction_guard: Callable[[Any], None] | None = None

    def assert_owned(self) -> None:
        if not self.check():
            raise LeaseLost("Worker no longer owns its job lease")


class LeaseLost(BaseException):
    """Must escape ordinary model/tool retry handlers."""


class RouteAuthorityLost(BaseException):
    """A captured source route was frozen or changed; never retry a model call."""


@dataclass(frozen=True, repr=False)
class RouteFence:
    check: Callable[[], bool]
    transaction_guard: Callable[[Any], None] | None = None

    def assert_current(self) -> None:
        try:
            current = self.check()
        except Exception:
            raise RouteAuthorityLost("source_route_unavailable") from None
        if current is not True:
            raise RouteAuthorityLost("source_route_unavailable")


active_job_fence: ContextVar[JobFence | None] = ContextVar("subagent_job_fence", default=None)
active_route_fence: ContextVar[RouteFence | None] = ContextVar("source_route_fence", default=None)
active_task_id: ContextVar[int | None] = ContextVar("subagent_task_id", default=None)
active_model_policy: ContextVar[dict[str, Any]] = ContextVar("subagent_model_policy", default={})


def assert_job_owned(*, transaction_cursor=None) -> None:
    route = active_route_fence.get()
    if route is not None:
        if transaction_cursor is not None and route.transaction_guard is not None:
            route.transaction_guard(transaction_cursor)
        else:
            route.assert_current()
    fence = active_job_fence.get()
    if fence:
        if transaction_cursor is not None and fence.transaction_guard is not None:
            fence.transaction_guard(transaction_cursor)
        else:
            fence.assert_owned()


