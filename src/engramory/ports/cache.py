"""CachePort — active Valkey/Redis-compatible ephemeral cache interface (SPEC-06).

Used for 3-tier near-real-time memory caching:
- Tier 1: L1 working-memory ring buffer (`lpush_capped`, `lrange`, `sadd`, `smembers`)
- Tier 2: Float32 query embedding cache (`get`, `set`)
- Tier 3: Nonce-initialized monotonic epoch L2/L0 read cache & L3 profile cache
  (`get`, `set`, `mget`, `incr`, `set_nx`, `delete`, `delete_many`, `expire`)

This module MUST stay stdlib-only (`test_no_vendor_imports.py`). Losing cached
entries must never cause data loss or stale reads (strict fail-open contract).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # pragma: no cover  # reason: typing-only asyncio import
    import asyncio


class CachePort(Protocol):
    async def get(self, *, key: str) -> bytes | None:
        """Return the cached value, or None if absent/expired/unreachable."""
        ...

    async def set(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> None:
        """Cache a value with an optional TTL (seconds)."""
        ...

    async def delete(self, *, key: str) -> None:
        """Evict a key (idempotent)."""
        ...

    async def mget(self, *, keys: Sequence[str]) -> Sequence[bytes | None]:
        """Batch fetch cached values preserving input key order."""
        ...

    async def incr(self, *, key: str) -> int:
        """Atomically increment a numeric counter and return the new value (0 on failure)."""
        ...

    async def set_nx(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> bool:
        """Set key only if absent, with optional TTL. Returns True iff stored."""
        ...

    async def lpush_capped(
        self,
        *,
        key: str,
        value: bytes,
        max_len: int,
        ttl_seconds: int,
    ) -> None:
        """Prepend value to a list, trim to max_len items, and refresh TTL."""
        ...

    async def lrange(self, *, key: str, start: int = 0, stop: int = -1) -> Sequence[bytes]:
        """Return slice [start..stop] from a cached list (newest-first)."""
        ...

    async def expire(self, *, key: str, ttl_seconds: int) -> None:
        """Set or refresh TTL on an existing key."""
        ...

    async def sadd(
        self,
        *,
        key: str,
        members: Sequence[str],
        ttl_seconds: int | None = None,
    ) -> None:
        """Add string members to a set key with optional TTL refresh."""
        ...

    async def smembers(self, *, key: str) -> Sequence[str]:
        """Return all string members stored in a set key."""
        ...

    async def delete_many(self, *, keys: Sequence[str]) -> int:
        """Evict multiple keys without SCAN; returns count deleted (0 on failure)."""
        ...

    async def ping(self) -> bool:
        """Bounded readiness check returning True iff cache backend answers PING."""
        ...

    async def sliding_window_allow(
        self,
        *,
        key: str,
        now_ms: int,
        window_ms: int,
        limit: int,
        member: str,
    ) -> tuple[bool, int, int]:
        """Evaluate a sorted-set sliding window returning (allowed, remaining, retry_after_sec)."""
        ...

    async def publish(self, *, channel: str, payload: bytes) -> int:
        """Publish bytes payload to a pub/sub channel (fail-open returning 0)."""
        ...

    def subscribe_channel(
        self,
        *,
        channel: str,
        ready_event: asyncio.Event | None = None,
    ) -> AsyncIterator[bytes]:
        """Yield payload bytes published to ``channel``."""
        ...

    async def close(self) -> None:
        """Close underlying client connections cleanly."""
        ...
