"""Tests for distributed coordination primitives (rate limiter, locks, Streams queue, DLQ, PubSub)."""

from __future__ import annotations

import asyncio
import time

from repofix.server.coordination import (
    LUA_LOCK_RELEASE,
    LUA_LOCK_RENEW,
    LUA_SLIDING_WINDOW_LIMIT,
    LUA_TOKEN_QUOTA_RECONCILE,
    LUA_TOKEN_QUOTA_RESERVE,
    MemoryCoordination,
)


def test_sliding_window_rate_limit_enforces_and_recovers():
    coord = MemoryCoordination()
    d1 = coord.check_rate_limit("tenant-a", limit=2, window_seconds=1)
    d2 = coord.check_rate_limit("tenant-a", limit=2, window_seconds=1)
    d3 = coord.check_rate_limit("tenant-a", limit=2, window_seconds=1)
    other = coord.check_rate_limit("tenant-b", limit=2, window_seconds=1)

    assert d1.allowed is True and d1.remaining == 1
    assert d2.allowed is True and d2.remaining == 0
    assert d3.allowed is False and d3.retry_after_seconds > 0
    assert other.allowed is True


def test_distributed_lock_owner_token_safety():
    coord = MemoryCoordination()
    token1 = coord.acquire_lock("repo:demo", ttl_seconds=10.0)
    assert token1 is not None
    # Second worker cannot acquire while lock is held
    assert coord.acquire_lock("repo:demo", ttl_seconds=10.0) is None
    # Wrong owner cannot renew or release
    assert coord.renew_lock("repo:demo", "wrong-token", ttl_seconds=10.0) is False
    assert coord.release_lock("repo:demo", "wrong-token") is False
    # True owner can renew and release
    assert coord.renew_lock("repo:demo", token1, ttl_seconds=20.0) is True
    assert coord.release_lock("repo:demo", token1) is True
    # Lock can be acquired again after release
    token2 = coord.acquire_lock("repo:demo", ttl_seconds=10.0)
    assert token2 is not None and token2 != token1


def test_queue_ack_reclaim_stale_and_dlq():
    coord = MemoryCoordination()
    coord.enqueue_task("task_1")
    assert coord.queue_depth() == 1

    msg = coord.dequeue_task("worker-a", timeout_seconds=0.1)
    assert msg is not None and msg.task_id == "task_1"
    # Still pending (unacked), so queue_depth remains 1
    assert coord.queue_depth() == 1

    # Simulate worker-a crash -> worker-b reclaims after idle threshold
    time.sleep(0.05)
    reclaimed = coord.reclaim_stale_tasks("worker-b", min_idle_seconds=0.01)
    assert len(reclaimed) == 1
    assert reclaimed[0].task_id == "task_1"

    coord.ack_task(reclaimed[0].message_id)
    assert coord.queue_depth() == 0

    dlq_id = coord.send_to_dlq("task_1", "max retries exhausted")
    assert dlq_id.startswith("dlq-")
    assert coord.dlq_depth() == 1


def test_pubsub_event_fanout_to_multiple_subscribers():
    coord = MemoryCoordination()

    async def _run():
        received_a = []
        received_b = []

        async def _consume(target: list):
            async for ev in coord.subscribe_events("task_stream"):
                target.append(ev)
                if len(target) >= 2:
                    break

        t_a = asyncio.create_task(_consume(received_a))
        t_b = asyncio.create_task(_consume(received_b))
        await asyncio.sleep(0.02)

        coord.publish_event("task_stream", {"seq": 1, "event_type": "step"})
        coord.publish_event("task_stream", {"seq": 2, "event_type": "task_completed"})

        await asyncio.wait_for(asyncio.gather(t_a, t_b), timeout=2.0)
        assert [e["seq"] for e in received_a] == [1, 2]
        assert [e["seq"] for e in received_b] == [1, 2]

    asyncio.run(_run())


def test_lua_scripts_present_for_redis_atomicity():
    assert "ZREMRANGEBYSCORE" in LUA_SLIDING_WINDOW_LIMIT
    assert 'redis.call("DEL", KEYS[1])' in LUA_LOCK_RELEASE
    assert 'redis.call("PEXPIRE", KEYS[1]' in LUA_LOCK_RENEW
    assert 'redis.call("INCRBY", key, reserve)' in LUA_TOKEN_QUOTA_RESERVE
    assert 'redis.call("SET", key, updated, "KEEPTTL")' in LUA_TOKEN_QUOTA_RECONCILE


def test_two_phase_token_quota_reserve_reject_and_reconcile():
    coord = MemoryCoordination()
    r1 = coord.reserve_token_quota("t-quota", reserve_tokens=6000, limit_tokens=10000, window_seconds=60)
    assert r1.allowed is True and r1.used_tokens == 6000 and r1.remaining_tokens == 4000

    # Exceeds 10000 cap -> rejected without mutating used_tokens
    r2 = coord.reserve_token_quota("t-quota", reserve_tokens=5000, limit_tokens=10000, window_seconds=60)
    assert r2.allowed is False and r2.used_tokens == 6000 and r2.remaining_tokens == 4000

    # Reconcile actual consumption (1500 instead of 6000 reserved) -> refunds 4500
    after = coord.reconcile_token_quota("t-quota", reserved_tokens=6000, actual_tokens=1500, window_seconds=60)
    assert after == 1500

    # Now 5000 reservation succeeds cleanly
    r3 = coord.reserve_token_quota("t-quota", reserve_tokens=5000, limit_tokens=10000, window_seconds=60)
    assert r3.allowed is True and r3.used_tokens == 6500
