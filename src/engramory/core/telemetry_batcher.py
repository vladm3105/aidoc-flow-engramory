"""Async bounded retrieval telemetry batcher (PLAN-027 Phase 3 / G12).

Decouples read-path ``memory_retrievals`` and ``memory_usage_stats`` writes from
``memory_search()`` latency by minting RFC 9562 UUIDv7 retrieval IDs in-process
and flushing batches asynchronously, with deterministic flush-before-feedback
consistency for ``memory_feedback()``.

Strictly Python stdlib only (no vendor imports).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Mapping, Sequence
from typing import Any

logger = logging.getLogger(__name__)


def uuidv7() -> str:
    """Generate a RFC 9562 UUIDv7 string using millisecond timestamp + CSPRNG."""
    ts_ms = (time.time_ns() // 1_000_000) & ((1 << 48) - 1)
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    value = (ts_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    hex_str = f"{value:032x}"
    return f"{hex_str[0:8]}-{hex_str[8:12]}-{hex_str[12:16]}-{hex_str[16:20]}-{hex_str[20:32]}"


class RetrievalTelemetryBatcher:
    """Bounded async batcher for read-path retrieval telemetry writes."""

    def __init__(
        self,
        repo: Any,
        *,
        batch_size: int = 64,
        flush_interval_sec: float = 2.0,
        max_buffer: int = 4096,
    ) -> None:
        self._repo = repo
        self._batch_size = max(1, int(batch_size))
        self._flush_interval_sec = max(0.05, float(flush_interval_sec))
        self._max_buffer = max(self._batch_size, int(max_buffer))
        self._queue: list[dict[str, Any]] = []
        self._pending_by_id: dict[str, str] = {}
        self._flush_task: asyncio.Task[Any] | None = None
        self._timer_handle: asyncio.TimerHandle | None = None
        self._flush_lock: asyncio.Lock | None = None
        self._backoff_until: float = 0.0
        self._closed = False

    def _get_lock(self) -> asyncio.Lock:
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        return self._flush_lock

    def pending_count(self) -> int:
        return len(self._queue)

    def _schedule_timer(self, *, defer: bool = False) -> None:
        if self._closed or (self._flush_task is not None and not self._flush_task.done()):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        in_backoff = defer or (time.monotonic() < self._backoff_until)
        if not in_backoff and len(self._queue) >= self._batch_size:
            if self._timer_handle is not None:
                self._timer_handle.cancel()
                self._timer_handle = None
            self._flush_task = loop.create_task(self.flush())
            return
        if self._timer_handle is not None:
            return
        self._timer_handle = loop.call_later(
            self._flush_interval_sec,
            self._on_timer_fired,
        )

    def _on_timer_fired(self) -> None:
        self._timer_handle = None
        if (
            self._closed
            or not self._queue
            or (self._flush_task is not None and not self._flush_task.done())
        ):
            return
        try:
            loop = asyncio.get_running_loop()
            self._flush_task = loop.create_task(self.flush())
        except RuntimeError:
            return

    def enqueue(
        self,
        *,
        memory_ids: Sequence[str],
        tenant_id: str,
        agent_id: str,
        project_id: str | None,
    ) -> list[str]:
        """Mint UUIDv7 retrieval IDs immediately and enqueue telemetry rows."""
        if not memory_ids:
            return []
        ids: list[str] = []
        for mid in memory_ids:
            rid = uuidv7()
            ids.append(rid)
            if len(self._queue) >= self._max_buffer:
                dropped = self._queue.pop(0)
                self._pending_by_id.pop(str(dropped["id"]), None)
            self._queue.append(
                {
                    "id": rid,
                    "memory_id": mid,
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "project_id": project_id,
                }
            )
            self._pending_by_id[rid] = tenant_id
        self._schedule_timer()
        return ids

    async def flush(self, *, tenant_id: str | None = None) -> int:
        """Drain buffered retrieval telemetry to Repository in a single batch per tenant."""
        if self._timer_handle is not None and tenant_id is None:
            self._timer_handle.cancel()
            self._timer_handle = None
        lock = self._get_lock()
        flushed_total = 0
        had_error = False
        try:
            async with lock:
                while True:
                    if tenant_id is None:
                        batch = self._queue[:]
                        self._queue.clear()
                    else:
                        batch = [r for r in self._queue if r["tenant_id"] == tenant_id]
                        if batch:
                            self._queue = [r for r in self._queue if r["tenant_id"] != tenant_id]
                    if not batch:
                        break
                    grouped: dict[str, list[dict[str, Any]]] = {}
                    for item in batch:
                        grouped.setdefault(str(item["tenant_id"]), []).append(item)
                    had_error = False
                    for tid, rows in grouped.items():
                        try:
                            await self._persist_tenant_batch(tid, rows)
                            for row in rows:
                                self._pending_by_id.pop(str(row["id"]), None)
                            flushed_total += len(rows)
                        except Exception as exc:  # noqa: BLE001  # reason: re-queue bounded rows on transient DB error without dropping other tenants
                            had_error = True
                            self._backoff_until = time.monotonic() + self._flush_interval_sec
                            logger.warning(
                                "Async retrieval telemetry flush failed for tenant %s: %s",
                                tid,
                                exc,
                            )
                            requeue_cap = max(0, self._max_buffer - len(self._queue))
                            if requeue_cap > 0:
                                requeue_rows = rows[-requeue_cap:]
                                dropped_rows = rows[:-requeue_cap]
                                self._queue = requeue_rows + self._queue
                            else:
                                dropped_rows = rows
                            for dropped in dropped_rows:
                                self._pending_by_id.pop(str(dropped["id"]), None)
                    if not had_error:
                        self._backoff_until = 0.0
                    if tenant_id is not None or had_error:
                        break
        finally:
            if self._flush_task is asyncio.current_task():
                self._flush_task = None
            if self._queue and not self._closed:
                self._schedule_timer(defer=had_error)
        return flushed_total

    async def _persist_tenant_batch(
        self,
        tenant_id: str,
        rows: Sequence[Mapping[str, Any]],
    ) -> None:
        if hasattr(self._repo, "flush_retrieval_batch"):
            await self._repo.flush_retrieval_batch(tenant_id=tenant_id, records=rows)
            return
        if hasattr(self._repo, "log_retrievals"):
            by_actor: dict[tuple[str, str | None], list[str]] = {}
            for row in rows:
                key = (str(row["agent_id"]), row.get("project_id"))
                by_actor.setdefault(key, []).append(str(row["memory_id"]))
            for (aid, pid), mem_ids in by_actor.items():
                await self._repo.log_retrievals(
                    memory_ids=mem_ids,
                    tenant_id=tenant_id,
                    agent_id=aid,
                    project_id=pid,
                )

    async def flush_for_retrieval(self, retrieval_id: str) -> None:
        """Flush buffered telemetry immediately if ``retrieval_id`` is still in-flight."""
        tid = self._pending_by_id.get(retrieval_id)
        if tid is not None:
            await self.flush(tenant_id=tid)
        elif self._flush_task is not None and not self._flush_task.done():
            await asyncio.shield(self._flush_task)

    async def aclose(self) -> None:
        """Flush remaining telemetry and cancel pending timers cleanly."""
        self._closed = True
        if self._timer_handle is not None:
            self._timer_handle.cancel()
            self._timer_handle = None
        pending_task = self._flush_task
        if pending_task is not None and not pending_task.done():
            try:
                await pending_task
            except Exception as exc:  # noqa: BLE001  # reason: shutdown flush errors are logged inside flush()
                logger.debug("In-flight telemetry flush task ended during close: %s", exc)
        self._flush_task = None
        if self._queue:
            await self.flush()
