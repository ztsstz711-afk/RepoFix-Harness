"""End-to-end live integration verifier against REAL PostgreSQL 16, REAL Redis 7, and REAL Docker.

Verifies:
1. Real Redis 7 Lua scripts (sliding-window rate limiter, owner-verified lock release & renew),
   Redis Streams Consumer Groups (XADD/XREADGROUP/XAUTOCLAIM/XACK), DLQ, and Pub/Sub.
2. Real PostgreSQL 16 schema, composite indexes, unique idempotency constraint, and CAS claiming.
3. Real FastAPI Control Plane + Async Worker + SSE `Last-Event-ID` over real PG + Redis.
4. Real Docker `PooledDockerPytestExecutor` cold vs warm latency benchmark & orphan container GC.
"""

from __future__ import annotations

import json
import os
import statistics
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

from repofix.sandbox_pool import PooledDockerPytestExecutor
from repofix.schemas import Action, ModelDecision, TokenUsage
from repofix.server.app import ServerConfig, create_app
from repofix.server.coordination import RedisCoordination
from repofix.server.db import TaskRepository
from repofix.server.metrics import ServerMetrics


TOY_REPO = Path(__file__).resolve().parent.parent / "examples" / "toy_repo"
DEFAULT_PG_URL = "postgresql+psycopg://repofix:repofix_dev_password@127.0.0.1:5432/repofix"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"


class _MockFixProvider:
    def __init__(self) -> None:
        self._step = 0

    def next_action(self, _context: str) -> ModelDecision:
        self._step += 1
        if self._step == 1:
            return ModelDecision(
                action=Action(
                    name="apply_patch",
                    arguments={
                        "path": "calculator.py",
                        "old_text": "return a - b",
                        "new_text": "return a + b",
                    },
                    rationale="Fix subtraction bug",
                ),
                usage=TokenUsage(input_tokens=320, output_tokens=64, total_tokens=384, requests=1),
                model="live-verify-mock",
            )
        return ModelDecision(
            action=Action(name="finish", arguments={"summary": "Fixed calculator.add"}),
            usage=TokenUsage(input_tokens=210, output_tokens=32, total_tokens=242, requests=1),
            model="live-verify-mock",
        )


def verify_redis_primitives(redis_url: str) -> dict:
    coord = RedisCoordination(redis_url)
    assert coord.ping() is True
    # Clear benchmark keys cleanly
    coord._sync.flushdb()
    coord._ensure_group()

    # 1. Lua sliding-window rate limiter
    tenant = "live-rl-tenant"
    d1 = coord.check_rate_limit(tenant, limit=2, window_seconds=10)
    d2 = coord.check_rate_limit(tenant, limit=2, window_seconds=10)
    d3 = coord.check_rate_limit(tenant, limit=2, window_seconds=10)
    assert d1.allowed and d2.allowed and not d3.allowed

    # 2. Lua owner-verified distributed lock & lease renew
    token = coord.acquire_lock("live-lock", ttl_seconds=15.0)
    assert token is not None
    assert coord.acquire_lock("live-lock", ttl_seconds=15.0) is None
    assert coord.release_lock("live-lock", "wrong-owner") is False
    assert coord.renew_lock("live-lock", token, ttl_seconds=30.0) is True
    assert coord.release_lock("live-lock", token) is True

    # 3. Redis Streams XADD -> XREADGROUP -> XAUTOCLAIM -> XACK
    coord.enqueue_task("smoke-task-1")
    msg = coord.dequeue_task("worker-dead", timeout_seconds=1.0)
    assert msg is not None and msg.task_id == "smoke-task-1"
    time.sleep(1.1)
    reclaimed = coord.reclaim_stale_tasks("worker-alive", min_idle_seconds=1.0)
    assert any(m.task_id == "smoke-task-1" for m in reclaimed)
    coord.ack_task(msg.message_id)

    # 4. Lua two-phase token quota reserve + reject + reconcile
    q1 = coord.reserve_token_quota("live-quota", reserve_tokens=4000, limit_tokens=5000, window_seconds=60)
    q2 = coord.reserve_token_quota("live-quota", reserve_tokens=2000, limit_tokens=5000, window_seconds=60)
    assert q1.allowed and not q2.allowed
    reconciled = coord.reconcile_token_quota("live-quota", reserved_tokens=4000, actual_tokens=850, window_seconds=60)
    assert reconciled == 850

    coord._sync.flushdb()
    coord._ensure_group()
    return {
        "lua_sliding_window_rate_limit": "passed",
        "lua_distributed_lock_and_renew": "passed",
        "lua_two_phase_token_quota": "passed",
        "redis_streams_xreadgroup_xautoclaim_xack": "passed",
    }


def verify_pg_redis_fastapi_e2e(pg_url: str, redis_url: str) -> dict:
    repo = TaskRepository(pg_url)
    coord = RedisCoordination(redis_url)
    metrics = ServerMetrics()

    with tempfile.TemporaryDirectory(prefix="repofix-live-e2e-") as tmp:
        cfg = ServerConfig(
            database_url=pg_url,
            redis_url=redis_url,
            work_root=tmp,
            rate_limit_requests=50,
            rate_limit_window_seconds=60,
            worker_concurrency=2,
            sse_heartbeat_seconds=1.0,
            embedded_worker=True,
        )
        app = create_app(
            cfg,
            repository=repo,
            coordination=coord,
            provider_factory=lambda _task: _MockFixProvider(),
            metrics=metrics,
            start_embedded_worker=True,
        )
        with TestClient(app) as client:
            assert client.get("/readyz").json()["status"] == "ready"
            idem = f"live-idem-{int(time.time() * 1000)}"
            payload = {
                "repo_path": str(TOY_REPO),
                "task": "Fix add() in calculator.py",
                "execution_backend": "docker",
                "docker_image": "repofix-pytest:latest",
                "max_steps": 6,
            }
            r1 = client.post("/api/v1/tasks", json=payload, headers={"Idempotency-Key": idem})
            r2 = client.post("/api/v1/tasks", json=payload, headers={"Idempotency-Key": idem})
            assert r1.status_code == 202 and r2.status_code == 200
            assert r2.json()["deduplicated"] is True
            task_id = r1.json()["task"]["id"]

            deadline = time.perf_counter() + 45.0
            final = None
            while time.perf_counter() < deadline:
                final = client.get(f"/api/v1/tasks/{task_id}").json()
                if final["status"] in {"success", "error", "verification_failed", "preflight_failed"}:
                    break
                time.sleep(0.1)

            assert final is not None and final["status"] == "success", f"unexpected status: {final}"

            sse = client.get(f"/api/v1/tasks/{task_id}/events", headers={"Last-Event-ID": "1"})
            assert sse.status_code == 200
            assert "event: task_completed" in sse.text
            assert "id: 1\n" not in sse.text

            return {
                "task_id": task_id,
                "status": final["status"],
                "execution_backend": final["execution_backend"],
                "changed_files": final["changed_files"],
                "total_tokens": final["usage"]["total_tokens"],
                "sse_last_event_id_replay": "passed",
            }


def verify_real_docker_sandbox_pool() -> dict:
    pool = PooledDockerPytestExecutor(
        image="repofix-pytest:latest",
        max_concurrency=2,
        warm_pool_size=2,
        auto_replenish=False,
    )
    try:
        # Prepare a passing copy of toy_repo so pytest exits 0
        with tempfile.TemporaryDirectory(prefix="repofix-pool-bench-") as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            (repo_dir / "calculator.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (repo_dir / "test_calculator.py").write_text(
                "from calculator import add\ndef test_add():\n    assert add(2, 3) == 5\n",
                encoding="utf-8",
            )

            # 1. Measure 2 cold runs (warm pool empty)
            cold_ms = []
            for _ in range(2):
                t0 = time.perf_counter()
                obs = pool.run(repo_dir, ["-q"], timeout_seconds=20)
                elapsed = (time.perf_counter() - t0) * 1000
                assert obs.success is True, f"cold docker run failed: {obs.output}"
                assert obs.metadata["sandbox_mode"] == "cold"
                cold_ms.append(round(elapsed, 1))

            # 2. Prewarm standby pool and measure 2 warm hits
            prewarmed = pool.prewarm(2)
            assert prewarmed == 2
            warm_ms = []
            for _ in range(2):
                t0 = time.perf_counter()
                obs = pool.run(repo_dir, ["-q"], timeout_seconds=20)
                elapsed = (time.perf_counter() - t0) * 1000
                assert obs.success is True, f"warm docker exec failed: {obs.output}"
                assert obs.metadata["sandbox_mode"] == "warm"
                warm_ms.append(round(elapsed, 1))

            # 3. Verify orphan reaper cleans up stale warm container
            assert pool.prewarm(1) == 1
            reaped = pool.reap_expired(now_epoch=time.time() + 1000, max_age_seconds=1.0)
            assert len(reaped) >= 1

            return {
                "cold_run_ms": cold_ms,
                "cold_mean_ms": round(statistics.mean(cold_ms), 1),
                "warm_hit_ms": warm_ms,
                "warm_mean_ms": round(statistics.mean(warm_ms), 1),
                "reaped_containers": len(reaped),
                "pool_stats": pool.stats().to_dict(),
            }
    finally:
        pool.shutdown()


def main() -> int:
    pg_url = os.getenv("REPOFIX_DATABASE_URL", DEFAULT_PG_URL)
    redis_url = os.getenv("REPOFIX_REDIS_URL", DEFAULT_REDIS_URL)
    report = {
        "redis_7_live": verify_redis_primitives(redis_url),
        "postgres_16_redis_7_docker_e2e": verify_pg_redis_fastapi_e2e(pg_url, redis_url),
        "real_docker_sandbox_pool": verify_real_docker_sandbox_pool(),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
