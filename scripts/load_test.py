"""Concurrency, idempotency, rate-limit & SSE latency benchmark for RepoFix Control Plane.

Can benchmark either:
1. Self-contained local mode (spins up FastAPI + SQLite + MemoryCoordination + async workers
   with a fast deterministic mock provider so you can run reproducible benchmarks anywhere), OR
2. Live server mode (`--base-url http://127.0.0.1:8000`) against Docker Compose PostgreSQL + Redis.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import statistics
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from repofix.schemas import Action, ModelDecision, TokenUsage
from repofix.server.app import ServerConfig, create_app
from repofix.server.coordination import MemoryCoordination, create_coordination
from repofix.server.db import TaskRepository


class _FastDeterministicProvider:
    """Simulates a 2-step coding agent repair on examples/toy_repo with zero API cost."""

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
                    rationale="Fix subtraction bug in add()",
                ),
                usage=TokenUsage(input_tokens=420, output_tokens=85, total_tokens=505, requests=1),
                model="benchmark-mock",
            )
        return ModelDecision(
            action=Action(name="finish", arguments={"summary": "Fixed add()"}),
            usage=TokenUsage(input_tokens=310, output_tokens=40, total_tokens=350, requests=1),
            model="benchmark-mock",
        )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def run_benchmark(
    *,
    base_url: str,
    repo_path: Path,
    total_requests: int = 80,
    concurrency: int = 16,
    duplicate_ratio: float = 0.25,
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    status_counts: dict[int, int] = {}
    dedup_hits = 0
    created_ids: list[str] = []
    lock = threading.Lock()

    num_unique = max(1, int(total_requests * (1.0 - duplicate_ratio)))
    run_salt = int(time.time() * 1000)
    keys = [f"bench-{run_salt}-key-{i % num_unique}" for i in range(total_requests)]

    def _submit_one(idx: int) -> None:
        nonlocal dedup_hits
        key_bucket = idx % num_unique
        tenant = f"bench-tenant-{key_bucket % 4}"
        headers = {
            "X-Tenant-Id": tenant,
            "Idempotency-Key": keys[idx],
        }
        payload = {
            "repo_path": str(repo_path),
            "task": "Fix add() in app.py",
            "execution_backend": "local",
            "max_steps": 6,
        }
        started = time.perf_counter()
        with httpx.Client(base_url=base_url, timeout=15.0) as client:
            resp = client.post("/api/v1/tasks", json=payload, headers=headers)
        elapsed_ms = (time.perf_counter() - started) * 1000
        with lock:
            latencies_ms.append(elapsed_ms)
            status_counts[resp.status_code] = status_counts.get(resp.status_code, 0) + 1
            if resp.status_code in (200, 202):
                body = resp.json()
                if body.get("deduplicated"):
                    dedup_hits += 1
                else:
                    created_ids.append(body["task"]["id"])

    bench_start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(_submit_one, i) for i in range(total_requests)]
        for fut in futures:
            fut.result()
    submit_elapsed = time.perf_counter() - bench_start

    # Wait for ALL newly created tasks in this run to finish and measure SSE replay latency
    sse_latencies_ms: list[float] = []
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        deadline = time.perf_counter() + 60.0
        remaining = set(created_ids)
        while remaining and time.perf_counter() < deadline:
            for tid in list(remaining):
                st = client.get(f"/api/v1/tasks/{tid}").json().get("status")
                if st in {"success", "error", "verification_failed", "budget_exhausted", "stalled", "cancelled"}:
                    remaining.discard(tid)
            if remaining:
                time.sleep(0.1)

        for task_id in created_ids[:15]:
            t0 = time.perf_counter()
            r = client.get(f"/api/v1/tasks/{task_id}/events", headers={"Last-Event-ID": "1"})
            if r.status_code == 200:
                sse_latencies_ms.append((time.perf_counter() - t0) * 1000)

        final_stats = client.get("/api/v1/stats").json()

    return {
        "total_requests": total_requests,
        "concurrency": concurrency,
        "submit_duration_seconds": round(submit_elapsed, 3),
        "submit_qps": round(total_requests / max(submit_elapsed, 1e-6), 2),
        "status_counts": status_counts,
        "unique_tasks_created": len(created_ids),
        "idempotency_dedup_hits": dedup_hits,
        "submit_latency_ms": {
            "p50": _percentile(latencies_ms, 50),
            "p95": _percentile(latencies_ms, 95),
            "p99": _percentile(latencies_ms, 99),
            "mean": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0.0,
        },
        "sse_reconnect_replay_ms": {
            "p50": _percentile(sse_latencies_ms, 50),
            "p95": _percentile(sse_latencies_ms, 95),
        },
        "worker_completion_stats": final_stats,
    }


def _start_local_server(
    port: int,
    work_dir: Path,
    worker_concurrency: int,
    *,
    database_url: str = "",
    redis_url: str = "",
) -> tuple[uvicorn.Server, threading.Thread]:
    resolved_db = database_url or f"sqlite:///{work_dir / 'bench.db'}"
    resolved_redis = redis_url or None
    cfg = ServerConfig(
        database_url=resolved_db,
        redis_url=resolved_redis,
        work_root=str(work_dir / "workspaces"),
        rate_limit_requests=2000,
        rate_limit_window_seconds=60,
        tenant_token_quota=5_000_000,
        tenant_token_quota_window_seconds=3600,
        default_token_reservation=2000,
        worker_concurrency=worker_concurrency,
        embedded_worker=True,
    )
    app = create_app(
        cfg,
        repository=TaskRepository(cfg.database_url),
        coordination=create_coordination(cfg.redis_url),
        provider_factory=lambda _task: _FastDeterministicProvider(),
        start_embedded_worker=True,
    )
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.perf_counter() + 10.0
    while time.perf_counter() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1.0).status_code == 200:
                return server, thread
        except httpx.HTTPError:
            time.sleep(0.05)
    raise RuntimeError("benchmark server failed to start")


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark RepoFix Control Plane API and Workers")
    parser.add_argument("--base-url", default="", help="Target external server; if empty, runs self-contained local server")
    parser.add_argument("--database-url", default="", help="Optional PostgreSQL URL for live DB benchmark")
    parser.add_argument("--redis-url", default="", help="Optional Redis URL for live Redis Streams/Lua benchmark")
    parser.add_argument("--repo", type=Path, default=Path("examples/toy_repo"))
    parser.add_argument("--requests", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--worker-concurrency", type=int, default=4)
    parser.add_argument("--port", type=int, default=18089)
    args = parser.parse_args()

    if args.base_url:
        report = run_benchmark(
            base_url=args.base_url,
            repo_path=args.repo.resolve(),
            total_requests=args.requests,
            concurrency=args.concurrency,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="repofix-bench-") as tmp:
            server, thread = _start_local_server(
                args.port,
                Path(tmp),
                args.worker_concurrency,
                database_url=args.database_url,
                redis_url=args.redis_url,
            )
            try:
                report = run_benchmark(
                    base_url=f"http://127.0.0.1:{args.port}",
                    repo_path=args.repo.resolve(),
                    total_requests=args.requests,
                    concurrency=args.concurrency,
                )
            finally:
                server.should_exit = True
                thread.join(timeout=5.0)

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
