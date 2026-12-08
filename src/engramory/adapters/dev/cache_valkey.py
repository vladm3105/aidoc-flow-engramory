"""ValkeyCacheAdapter — CachePort dev/stage adapter over Valkey/Redis (SPEC-06).

Design invariants:
- Strictly fail-open: network errors, socket timeouts (default 150ms), or
  connection loss log a warning without leaking URL credentials and return safe
  empty/neutral fallbacks so PostgreSQL canonical queries proceed unimpeded.
- Lazy per-event-loop async client instantiation (mirroring Repository pools),
  preventing bound-loop leaks across asyncio.run() CLI invocations and pytest loops.
- Binary-safe keys/values (`decode_responses=False`) for raw float32 embeddings and
  canonical UTF-8 JSON payloads.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import urllib.parse
import weakref
from collections.abc import AsyncIterator, Sequence
from typing import Any

import redis.asyncio as aioredis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

DEFAULT_SOCKET_TIMEOUT_SEC = 0.15


def _redact_cache_url(url: str) -> str:
    """Strip credentials from a redis/valkey URL before logging."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or "unknown"
        port = f":{parsed.port}" if parsed.port else ""
        scheme = parsed.scheme or "redis"
        path = parsed.path or ""
        return f"{scheme}://{host}{port}{path}"
    except Exception:  # noqa: BLE001  # reason: malformed URL fallback must never expose credentials or raise in logging
        return "<redacted-cache-url>"


class ValkeyCacheAdapter:
    """Async fail-open CachePort implementation backed by Valkey (``redis.asyncio``)."""

    def __init__(
        self,
        url: str | None = None,
        *,
        socket_connect_timeout: float = DEFAULT_SOCKET_TIMEOUT_SEC,
        socket_timeout: float = DEFAULT_SOCKET_TIMEOUT_SEC,
    ) -> None:
        raw_url = (url if url is not None else os.environ.get("ENGRAMORY_CACHE_URL", "")).strip()
        if not raw_url:
            raise ValueError("ValkeyCacheAdapter requires ENGRAMORY_CACHE_URL or explicit url")
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme not in {"redis", "rediss", "unix"}:
            safe_u = _redact_cache_url(raw_url)
            raise ValueError(
                f"ValkeyCacheAdapter URL must use redis://, rediss://, or unix://: {safe_u!r}"
            )
        self._url = raw_url
        self._safe_url = _redact_cache_url(raw_url)
        self._connect_timeout = float(socket_connect_timeout)
        self._socket_timeout = float(socket_timeout)
        self._clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aioredis.Redis] = (
            weakref.WeakKeyDictionary()
        )

    def _client(self) -> aioredis.Redis:
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None or loop.is_closed():
            client = aioredis.Redis.from_url(
                self._url,
                decode_responses=False,
                socket_connect_timeout=self._connect_timeout,
                socket_timeout=self._socket_timeout,
                retry_on_timeout=False,
            )
            self._clients[loop] = client
        return client

    @staticmethod
    def _as_bytes(val: bytes | str) -> bytes:
        return val if isinstance(val, bytes) else val.encode("utf-8")

    async def _reset_loop_client(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        client = self._clients.pop(loop, None)
        if client is not None and not loop.is_closed():
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001  # reason: best-effort broken socket cleanup inside fail-open handler
                logger.debug("Valkey client teardown ignored: %s", exc)

    async def get(self, *, key: str) -> bytes | None:
        try:
            raw = await self._client().get(key)
            return self._as_bytes(raw) if raw is not None else None
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey get failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return None

    async def set(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> None:
        try:
            ex = ttl_seconds if (ttl_seconds is not None and ttl_seconds > 0) else None
            await self._client().set(key, value, ex=ex)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey set failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()

    async def delete(self, *, key: str) -> None:
        try:
            await self._client().delete(key)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey delete failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()

    async def mget(self, *, keys: Sequence[str]) -> Sequence[bytes | None]:
        if not keys:
            return []
        try:
            raw_vals = await self._client().mget(list(keys))
            return [self._as_bytes(v) if v is not None else None for v in raw_vals]
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey mget failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return [None] * len(keys)

    async def incr(self, *, key: str) -> int:
        try:
            res: int = await self._client().incr(key)
            return int(res)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey incr failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return 0

    async def set_nx(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> bool:
        try:
            ex = ttl_seconds if (ttl_seconds is not None and ttl_seconds > 0) else None
            res: Any = await self._client().set(key, value, ex=ex, nx=True)
            return bool(res)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey set_nx failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return False

    async def lpush_capped(
        self,
        *,
        key: str,
        value: bytes,
        max_len: int,
        ttl_seconds: int,
    ) -> None:
        try:
            cap = max(1, int(max_len))
            async with self._client().pipeline(transaction=True) as pipe:
                pipe.lpush(key, value)
                pipe.ltrim(key, 0, cap - 1)
                if ttl_seconds > 0:
                    pipe.expire(key, int(ttl_seconds))
                await pipe.execute()
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey lpush_capped failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()

    async def lrange(self, *, key: str, start: int = 0, stop: int = -1) -> Sequence[bytes]:
        try:
            items = await self._client().lrange(key, int(start), int(stop))
            return [self._as_bytes(item) for item in items]
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey lrange failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return []

    async def expire(self, *, key: str, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            return
        try:
            await self._client().expire(key, int(ttl_seconds))
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey expire failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()

    async def sadd(
        self,
        *,
        key: str,
        members: Sequence[str],
        ttl_seconds: int | None = None,
    ) -> None:
        clean = [m.encode("utf-8") for m in members if m]
        if not clean:
            return
        try:
            async with self._client().pipeline(transaction=True) as pipe:
                pipe.sadd(key, *clean)
                if ttl_seconds is not None and ttl_seconds > 0:
                    pipe.expire(key, int(ttl_seconds))
                await pipe.execute()
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey sadd failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()

    async def smembers(self, *, key: str) -> Sequence[str]:
        try:
            raw_set = await self._client().smembers(key)
            return sorted(
                item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
                for item in raw_set
            )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey smembers failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return []

    async def delete_many(self, *, keys: Sequence[str]) -> int:
        unique_keys = [k for k in dict.fromkeys(keys) if k]
        if not unique_keys:
            return 0
        try:
            deleted: int = await self._client().unlink(*unique_keys)
            return int(deleted)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey delete_many failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return 0

    async def ping(self) -> bool:
        try:
            return bool(await self._client().ping())
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey ping failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return False

    async def sliding_window_allow(
        self,
        *,
        key: str,
        now_ms: int,
        window_ms: int,
        limit: int,
        member: str,
    ) -> tuple[bool, int, int]:
        """Zero-Lua MULTI/EXEC ZSET sliding-window rate limiter (fail-open on Valkey outage)."""
        safe_limit = max(1, int(limit))
        safe_window_ms = max(1, int(window_ms))
        cutoff = int(now_ms) - safe_window_ms
        member_bytes = member.encode("utf-8")
        try:
            client = self._client()
            async with client.pipeline(transaction=True) as pipe:
                pipe.zremrangebyscore(key, "-inf", cutoff)
                pipe.zcard(key)
                pipe.zrange(key, 0, 0, withscores=True)
                pipe.zadd(key, {member_bytes: float(now_ms)})
                pipe.pexpire(key, safe_window_ms)
                results = await pipe.execute()
            prior_count = int(results[1] or 0)
            oldest_entries = results[2] or []
            if prior_count >= safe_limit:
                try:
                    await client.zrem(key, member_bytes)
                except (RedisError, OSError, TimeoutError):
                    pass
                retry_after = max(1, math.ceil(safe_window_ms / 1000.0))
                if oldest_entries:
                    oldest_score = float(oldest_entries[0][1])
                    wait_ms = max(1.0, (oldest_score + safe_window_ms) - float(now_ms))
                    retry_after = max(1, math.ceil(wait_ms / 1000.0))
                return False, 0, retry_after
            return True, max(0, safe_limit - prior_count - 1), 0
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey sliding_window_allow failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return True, safe_limit, 0

    async def publish(self, *, channel: str, payload: bytes) -> int:
        try:
            res: int = await self._client().publish(channel, payload)
            return int(res)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey publish failed (%s): %s", self._safe_url, exc)
            await self._reset_loop_client()
            return 0

    async def subscribe_channel(
        self,
        *,
        channel: str,
        ready_event: asyncio.Event | None = None,
    ) -> AsyncIterator[bytes]:
        sub_client: aioredis.Redis | None = None
        pubsub: Any | None = None
        try:
            sub_client = aioredis.Redis.from_url(
                self._url,
                decode_responses=False,
                socket_connect_timeout=self._connect_timeout,
                socket_timeout=None,
                retry_on_timeout=False,
            )
            pubsub = sub_client.pubsub(ignore_subscribe_messages=True)
            await pubsub.subscribe(channel)
            if ready_event is not None:
                ready_event.set()
            async for msg in pubsub.listen():
                if not isinstance(msg, dict) or msg.get("type") != "message":
                    continue
                data = msg.get("data")
                if data is not None:
                    yield self._as_bytes(data)
        except asyncio.CancelledError:
            raise
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Valkey subscribe_channel failed (%s): %s", self._safe_url, exc)
        finally:
            if ready_event is not None and not ready_event.is_set():
                ready_event.set()
            cleanups = []
            if pubsub is not None:
                cleanups.extend([lambda: pubsub.unsubscribe(channel), pubsub.aclose])
            if sub_client is not None:
                cleanups.append(sub_client.aclose)
            for fn in cleanups:
                try:
                    await fn()
                except Exception as exc:  # noqa: BLE001  # reason: best-effort pubsub cleanup
                    logger.debug("Valkey pubsub cleanup error (%s): %s", self._safe_url, exc)

    async def close(self) -> None:
        items = list(self._clients.items())
        self._clients.clear()
        for owner_loop, client in items:
            if owner_loop.is_closed():
                continue
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001  # reason: close() must suppress transport errors during teardown
                logger.debug("Valkey close ignored: %s", exc)

    async def aclose(self) -> None:
        await self.close()
