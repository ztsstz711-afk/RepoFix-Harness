"""Distributed coordination primitives: Redis Streams queue, Lua lock, Lua sliding-window rate limiter, Pub/Sub.

Includes two implementations of the exact same protocols:
1. `RedisCoordination`: Production implementation backed by Redis 7+ (Streams Consumer Groups,
   atomic Lua distributed lock with owner-token verification, atomic Lua ZSET sliding-window
   rate limiter, and Redis Pub/Sub).
2. `MemoryCoordination`: Thread-safe in-process implementation for zero-dependency local dev & CI.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, AsyncIterator, Protocol
from uuid import uuid4

# Atomic distributed lock release: only delete if token matches owner
LUA_LOCK_RELEASE = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""

# Atomic distributed lock lease extension: only extend TTL if token matches owner
LUA_LOCK_RENEW = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("PEXPIRE", KEYS[1], tonumber(ARGV[2]))
else
    return 0
end
"""

# Atomic sliding-window rate limiter using Redis ZSET
# KEYS[1] = rate limit key, ARGV[1] = now_ms, ARGV[2] = window_ms, ARGV[3] = limit, ARGV[4] = unique_member
LUA_SLIDING_WINDOW_LIMIT = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local window_start = now_ms - window_ms

redis.call("ZREMRANGEBYSCORE", key, "-inf", window_start)
local current = redis.call("ZCARD", key)
if current < limit then
    redis.call("ZADD", key, now_ms, member)
    redis.call("PEXPIRE", key, window_ms + 1000)
    return {1, limit - current - 1, 0}
else
    local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
    local retry_ms = window_ms
    if #oldest >= 2 then
        retry_ms = math.max(1, tonumber(oldest[2]) + window_ms - now_ms)
    end
    return {0, 0, retry_ms}
end
"""


# Atomic two-phase LLM token quota reservation (prevents runaway spend per tenant)
# KEYS[1] = quota key, ARGV[1] = reserve_tokens, ARGV[2] = limit_tokens, ARGV[3] = window_seconds
LUA_TOKEN_QUOTA_RESERVE = """
local key = KEYS[1]
local reserve = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local ttl_sec = tonumber(ARGV[3])

local current = tonumber(redis.call("GET", key) or "0")
if current + reserve > limit then
    return {0, current, math.max(0, limit - current)}
end
local updated = redis.call("INCRBY", key, reserve)
if redis.call("TTL", key) < 0 then
    redis.call("EXPIRE", key, ttl_sec)
end
return {1, updated, math.max(0, limit - updated)}
"""

# Atomic post-execution token quota reconciliation (refunds unused reserved tokens or charges overage)
# KEYS[1] = quota key, ARGV[1] = delta (actual - reserved), ARGV[2] = window_seconds
LUA_TOKEN_QUOTA_RECONCILE = """
local key = KEYS[1]
local delta = tonumber(ARGV[1])
local ttl_sec = tonumber(ARGV[2])

local current = tonumber(redis.call("GET", key) or "0")
local updated = math.max(0, current + delta)
redis.call("SET", key, updated, "KEEPTTL")
if redis.call("TTL", key) < 0 then
    redis.call("EXPIRE", key, ttl_sec)
end
return updated
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after_seconds: float


@dataclass(frozen=True)
class TokenQuotaDecision:
    allowed: bool
    used_tokens: int
    remaining_tokens: int
    limit_tokens: int


@dataclass(frozen=True)
class QueueMessage:
    message_id: str
    task_id: str


class CoordinationBackend(Protocol):
    def ping(self) -> bool: ...

    def check_rate_limit(
        self,
        tenant_id: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision: ...

    def reserve_token_quota(
        self,
        tenant_id: str,
        *,
        reserve_tokens: int,
        limit_tokens: int,
        window_seconds: int,
    ) -> TokenQuotaDecision: ...

    def reconcile_token_quota(
        self,
        tenant_id: str,
        *,
        reserved_tokens: int,
        actual_tokens: int,
        window_seconds: int,
    ) -> int: ...

    def get_token_quota_usage(
        self,
        tenant_id: str,
        *,
        limit_tokens: int,
        window_seconds: int,
    ) -> TokenQuotaDecision: ...

    def acquire_lock(self, key: str, ttl_seconds: float = 300.0) -> str | None: ...

    def renew_lock(self, key: str, token: str, ttl_seconds: float = 300.0) -> bool: ...

    def release_lock(self, key: str, token: str) -> bool: ...

    def enqueue_task(self, task_id: str) -> str: ...

    def dequeue_task(self, consumer_id: str, timeout_seconds: float = 1.0) -> QueueMessage | None: ...

    def reclaim_stale_tasks(
        self,
        consumer_id: str,
        min_idle_seconds: float = 120.0,
        count: int = 10,
    ) -> list[QueueMessage]: ...

    def ack_task(self, message_id: str) -> None: ...

    def send_to_dlq(self, task_id: str, reason: str) -> str: ...

    def queue_depth(self) -> int: ...

    def dlq_depth(self) -> int: ...

    def publish_event(self, task_id: str, event: dict[str, Any]) -> None: ...

    def subscribe_events(self, task_id: str) -> AsyncIterator[dict[str, Any]]: ...


class MemoryCoordination:
    """Thread-safe in-process coordination backend implementing full Redis-equivalent semantics."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._rate_windows: dict[str, deque[float]] = defaultdict(deque)
        self._token_quotas: dict[str, tuple[int, float]] = {}  # tenant_id -> (used, expires_at_mono)
        self._locks: dict[str, tuple[str, float]] = {}  # key -> (token, expires_at_mono)
        self._queue: deque[QueueMessage] = deque()
        self._pending: dict[str, tuple[QueueMessage, str, float]] = {}  # msg_id -> (msg, consumer, claimed_mono)
        self._dlq: list[dict[str, Any]] = []
        self._queue_cond = threading.Condition(self._lock)
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = (
            defaultdict(list)
        )
        self._seq_counter = 0

    def ping(self) -> bool:
        return True

    def check_rate_limit(
        self,
        tenant_id: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        if limit <= 0:
            return RateLimitDecision(True, 0, 0.0)
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            window = self._rate_windows[tenant_id]
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) < limit:
                window.append(now)
                return RateLimitDecision(True, limit - len(window), 0.0)
            retry_after = max(0.05, window[0] + window_seconds - now)
            return RateLimitDecision(False, 0, round(retry_after, 3))

    def _current_quota_locked(self, tenant_id: str, window_seconds: int) -> tuple[int, float]:
        now = time.monotonic()
        used, expires_at = self._token_quotas.get(tenant_id, (0, 0.0))
        if expires_at <= now:
            return 0, now + window_seconds
        return used, expires_at

    def reserve_token_quota(
        self,
        tenant_id: str,
        *,
        reserve_tokens: int,
        limit_tokens: int,
        window_seconds: int,
    ) -> TokenQuotaDecision:
        if limit_tokens <= 0 or reserve_tokens <= 0:
            return TokenQuotaDecision(True, 0, max(0, limit_tokens), limit_tokens)
        with self._lock:
            used, expires_at = self._current_quota_locked(tenant_id, window_seconds)
            if used + reserve_tokens > limit_tokens:
                return TokenQuotaDecision(False, used, max(0, limit_tokens - used), limit_tokens)
            updated = used + reserve_tokens
            self._token_quotas[tenant_id] = (updated, expires_at)
            return TokenQuotaDecision(True, updated, max(0, limit_tokens - updated), limit_tokens)

    def reconcile_token_quota(
        self,
        tenant_id: str,
        *,
        reserved_tokens: int,
        actual_tokens: int,
        window_seconds: int,
    ) -> int:
        delta = actual_tokens - reserved_tokens
        with self._lock:
            used, expires_at = self._current_quota_locked(tenant_id, window_seconds)
            updated = max(0, used + delta)
            self._token_quotas[tenant_id] = (updated, expires_at)
            return updated

    def get_token_quota_usage(
        self,
        tenant_id: str,
        *,
        limit_tokens: int,
        window_seconds: int,
    ) -> TokenQuotaDecision:
        with self._lock:
            used, _ = self._current_quota_locked(tenant_id, window_seconds)
            return TokenQuotaDecision(
                allowed=limit_tokens <= 0 or used < limit_tokens,
                used_tokens=used,
                remaining_tokens=max(0, limit_tokens - used) if limit_tokens > 0 else 0,
                limit_tokens=limit_tokens,
            )

    def acquire_lock(self, key: str, ttl_seconds: float = 300.0) -> str | None:
        now = time.monotonic()
        with self._lock:
            existing = self._locks.get(key)
            if existing is not None and existing[1] > now:
                return None
            token = uuid4().hex
            self._locks[key] = (token, now + ttl_seconds)
            return token

    def renew_lock(self, key: str, token: str, ttl_seconds: float = 300.0) -> bool:
        now = time.monotonic()
        with self._lock:
            existing = self._locks.get(key)
            if existing is None or existing[0] != token:
                return False
            self._locks[key] = (token, now + ttl_seconds)
            return True

    def release_lock(self, key: str, token: str) -> bool:
        with self._lock:
            existing = self._locks.get(key)
            if existing is None or existing[0] != token:
                return False
            del self._locks[key]
            return True

    def enqueue_task(self, task_id: str) -> str:
        with self._queue_cond:
            self._seq_counter += 1
            msg_id = f"{int(time.time() * 1000)}-{self._seq_counter}"
            self._queue.append(QueueMessage(message_id=msg_id, task_id=task_id))
            self._queue_cond.notify()
            return msg_id

    def dequeue_task(self, consumer_id: str, timeout_seconds: float = 1.0) -> QueueMessage | None:
        deadline = time.monotonic() + timeout_seconds
        with self._queue_cond:
            while not self._queue:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._queue_cond.wait(timeout=remaining)
            msg = self._queue.popleft()
            self._pending[msg.message_id] = (msg, consumer_id, time.monotonic())
            return msg

    def reclaim_stale_tasks(
        self,
        consumer_id: str,
        min_idle_seconds: float = 120.0,
        count: int = 10,
    ) -> list[QueueMessage]:
        now = time.monotonic()
        reclaimed: list[QueueMessage] = []
        with self._lock:
            for msg_id, (msg, _old_consumer, claimed_at) in list(self._pending.items()):
                if len(reclaimed) >= count:
                    break
                if (now - claimed_at) >= min_idle_seconds:
                    self._pending[msg_id] = (msg, consumer_id, now)
                    reclaimed.append(msg)
        return reclaimed

    def ack_task(self, message_id: str) -> None:
        with self._lock:
            self._pending.pop(message_id, None)

    def send_to_dlq(self, task_id: str, reason: str) -> str:
        with self._lock:
            self._seq_counter += 1
            dlq_id = f"dlq-{self._seq_counter}"
            self._dlq.append({"id": dlq_id, "task_id": task_id, "reason": reason[:500]})
            return dlq_id

    def queue_depth(self) -> int:
        with self._lock:
            return len(self._queue) + len(self._pending)

    def dlq_depth(self) -> int:
        with self._lock:
            return len(self._dlq)

    def dlq_items(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._dlq)

    def publish_event(self, task_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._subscribers.get(task_id, ()))
        for loop, queue in targets:
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, event)

    async def subscribe_events(self, task_id: str) -> AsyncIterator[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        entry = (loop, queue)
        with self._lock:
            self._subscribers[task_id].append(entry)
        try:
            while True:
                item = await queue.get()
                yield item
        finally:
            with self._lock:
                subs = self._subscribers.get(task_id)
                if subs and entry in subs:
                    subs.remove(entry)
                if subs is not None and not subs:
                    self._subscribers.pop(task_id, None)


class RedisCoordination:
    """Production Redis 7+ coordination backend (Streams, Lua locks, Lua rate limits, Pub/Sub)."""

    STREAM_KEY = "repofix:tasks:stream"
    DLQ_KEY = "repofix:tasks:dlq"
    GROUP_NAME = "repofix-workers"
    EVENT_CHANNEL_PREFIX = "repofix:events:"
    LOCK_PREFIX = "repofix:lock:"
    RATELIMIT_PREFIX = "repofix:rl:"
    QUOTA_PREFIX = "repofix:quota:"

    def __init__(self, redis_url: str):
        import redis
        import redis.asyncio as aioredis

        self.redis_url = redis_url
        self._sync = redis.Redis.from_url(redis_url, decode_responses=True)
        self._async = aioredis.from_url(redis_url, decode_responses=True)
        self._release_script = self._sync.register_script(LUA_LOCK_RELEASE)
        self._renew_script = self._sync.register_script(LUA_LOCK_RENEW)
        self._ratelimit_script = self._sync.register_script(LUA_SLIDING_WINDOW_LIMIT)
        self._quota_reserve_script = self._sync.register_script(LUA_TOKEN_QUOTA_RESERVE)
        self._quota_reconcile_script = self._sync.register_script(LUA_TOKEN_QUOTA_RECONCILE)
        self._ensure_group()

    def _ensure_group(self) -> None:
        import redis

        try:
            self._sync.xgroup_create(self.STREAM_KEY, self.GROUP_NAME, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def ping(self) -> bool:
        return bool(self._sync.ping())

    def check_rate_limit(
        self,
        tenant_id: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        if limit <= 0:
            return RateLimitDecision(True, 0, 0.0)
        now_ms = int(time.time() * 1000)
        window_ms = int(window_seconds * 1000)
        member = f"{now_ms}-{uuid4().hex[:8]}"
        allowed, remaining, retry_ms = self._ratelimit_script(
            keys=[f"{self.RATELIMIT_PREFIX}{tenant_id}"],
            args=[now_ms, window_ms, limit, member],
        )
        return RateLimitDecision(
            allowed=bool(int(allowed)),
            remaining=int(remaining),
            retry_after_seconds=round(int(retry_ms) / 1000.0, 3),
        )

    def reserve_token_quota(
        self,
        tenant_id: str,
        *,
        reserve_tokens: int,
        limit_tokens: int,
        window_seconds: int,
    ) -> TokenQuotaDecision:
        if limit_tokens <= 0 or reserve_tokens <= 0:
            return TokenQuotaDecision(True, 0, max(0, limit_tokens), limit_tokens)
        allowed, used, remaining = self._quota_reserve_script(
            keys=[f"{self.QUOTA_PREFIX}{tenant_id}"],
            args=[reserve_tokens, limit_tokens, window_seconds],
        )
        return TokenQuotaDecision(
            allowed=bool(int(allowed)),
            used_tokens=int(used),
            remaining_tokens=int(remaining),
            limit_tokens=limit_tokens,
        )

    def reconcile_token_quota(
        self,
        tenant_id: str,
        *,
        reserved_tokens: int,
        actual_tokens: int,
        window_seconds: int,
    ) -> int:
        delta = actual_tokens - reserved_tokens
        updated = self._quota_reconcile_script(
            keys=[f"{self.QUOTA_PREFIX}{tenant_id}"],
            args=[delta, window_seconds],
        )
        return int(updated)

    def get_token_quota_usage(
        self,
        tenant_id: str,
        *,
        limit_tokens: int,
        window_seconds: int,
    ) -> TokenQuotaDecision:
        raw = self._sync.get(f"{self.QUOTA_PREFIX}{tenant_id}")
        used = int(raw) if raw is not None else 0
        return TokenQuotaDecision(
            allowed=limit_tokens <= 0 or used < limit_tokens,
            used_tokens=used,
            remaining_tokens=max(0, limit_tokens - used) if limit_tokens > 0 else 0,
            limit_tokens=limit_tokens,
        )

    def acquire_lock(self, key: str, ttl_seconds: float = 300.0) -> str | None:
        token = uuid4().hex
        ttl_ms = max(int(ttl_seconds * 1000), 1000)
        acquired = self._sync.set(f"{self.LOCK_PREFIX}{key}", token, nx=True, px=ttl_ms)
        return token if acquired else None

    def renew_lock(self, key: str, token: str, ttl_seconds: float = 300.0) -> bool:
        ttl_ms = max(int(ttl_seconds * 1000), 1000)
        return bool(self._renew_script(keys=[f"{self.LOCK_PREFIX}{key}"], args=[token, ttl_ms]))

    def release_lock(self, key: str, token: str) -> bool:
        return bool(self._release_script(keys=[f"{self.LOCK_PREFIX}{key}"], args=[token]))

    def enqueue_task(self, task_id: str) -> str:
        return str(
            self._sync.xadd(
                self.STREAM_KEY,
                {"task_id": task_id},
                maxlen=10_000,
                approximate=True,
            )
        )

    def dequeue_task(self, consumer_id: str, timeout_seconds: float = 1.0) -> QueueMessage | None:
        block_ms = max(int(timeout_seconds * 1000), 50)
        rows = self._sync.xreadgroup(
            groupname=self.GROUP_NAME,
            consumername=consumer_id,
            streams={self.STREAM_KEY: ">"},
            count=1,
            block=block_ms,
        )
        if not rows:
            return None
        _stream_name, entries = rows[0]
        if not entries:
            return None
        msg_id, fields = entries[0]
        return QueueMessage(message_id=str(msg_id), task_id=str(fields["task_id"]))

    def reclaim_stale_tasks(
        self,
        consumer_id: str,
        min_idle_seconds: float = 120.0,
        count: int = 10,
    ) -> list[QueueMessage]:
        min_idle_ms = max(int(min_idle_seconds * 1000), 1000)
        result = self._sync.xautoclaim(
            name=self.STREAM_KEY,
            groupname=self.GROUP_NAME,
            consumername=consumer_id,
            min_idle_time=min_idle_ms,
            start_id="0-0",
            count=count,
        )
        entries = result[1] if len(result) > 1 else []
        messages: list[QueueMessage] = []
        for msg_id, fields in entries:
            if fields and "task_id" in fields:
                messages.append(QueueMessage(message_id=str(msg_id), task_id=str(fields["task_id"])))
        return messages

    def ack_task(self, message_id: str) -> None:
        self._sync.xack(self.STREAM_KEY, self.GROUP_NAME, message_id)

    def send_to_dlq(self, task_id: str, reason: str) -> str:
        return str(self._sync.xadd(self.DLQ_KEY, {"task_id": task_id, "reason": reason[:500]}))

    def queue_depth(self) -> int:
        """Return true unacked/unread backlog (`pending + lag`) via `XINFO GROUPS`.

        Using `XLEN` would over-report because `XACK` leaves acknowledged history in the stream.
        """
        try:
            groups = self._sync.xinfo_groups(self.STREAM_KEY)
            for grp in groups:
                if grp.get("name") == self.GROUP_NAME:
                    pending = int(grp.get("pending") or 0)
                    lag = int(grp.get("lag") or 0)
                    return pending + lag
        except Exception:
            pass
        return 0

    def dlq_depth(self) -> int:
        return int(self._sync.xlen(self.DLQ_KEY))

    def publish_event(self, task_id: str, event: dict[str, Any]) -> None:
        channel = f"{self.EVENT_CHANNEL_PREFIX}{task_id}"
        self._sync.publish(channel, json.dumps(event, ensure_ascii=False))

    async def subscribe_events(self, task_id: str) -> AsyncIterator[dict[str, Any]]:
        channel = f"{self.EVENT_CHANNEL_PREFIX}{task_id}"
        pubsub = self._async.pubsub()
        await pubsub.subscribe(channel)
        try:
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                data = message.get("data")
                if isinstance(data, str):
                    yield json.loads(data)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()


def create_coordination(redis_url: str | None = None) -> CoordinationBackend:
    if redis_url:
        return RedisCoordination(redis_url)
    return MemoryCoordination()
