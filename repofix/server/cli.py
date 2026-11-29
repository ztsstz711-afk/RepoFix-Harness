"""CLI entrypoints for running RepoFix Control Plane API (`repofix-api`) and Worker (`repofix-worker`)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

import uvicorn

from ..sandbox_pool import PooledDockerPytestExecutor
from .app import ServerConfig, create_app
from .coordination import create_coordination
from .db import TaskRepository
from .metrics import ServerMetrics
from .worker import TaskWorker


def run_api() -> int:
    parser = argparse.ArgumentParser(description="Run RepoFix Control Plane FastAPI server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--embedded-worker",
        action="store_true",
        help="run an in-process async worker alongside the API (handy for local dev/demo)",
    )
    args = parser.parse_args()
    cfg = ServerConfig.from_env()
    app = create_app(cfg, start_embedded_worker=args.embedded_worker or cfg.embedded_worker)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def run_worker() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="Run standalone RepoFix Async Task Worker")
    parser.add_argument("--concurrency", type=int, default=None)
    parser.add_argument("--docker-pool-size", type=int, default=0)
    parser.add_argument("--docker-max-concurrency", type=int, default=4)
    parser.add_argument("--docker-image", default="repofix-pytest:latest")
    args = parser.parse_args()

    cfg = ServerConfig.from_env()
    repo = TaskRepository(cfg.database_url)
    coord = create_coordination(cfg.redis_url)
    metrics = ServerMetrics()
    sandbox_pool = None
    if args.docker_pool_size > 0:
        sandbox_pool = PooledDockerPytestExecutor(
            image=args.docker_image,
            max_concurrency=args.docker_max_concurrency,
            warm_pool_size=args.docker_pool_size,
            metrics=metrics,
        )
        sandbox_pool.prewarm()

    worker = TaskWorker(
        repository=repo,
        coordination=coord,
        work_root=cfg.work_root,
        concurrency=args.concurrency or cfg.worker_concurrency,
        token_quota_window_seconds=cfg.tenant_token_quota_window_seconds,
        sandbox_pool=sandbox_pool,
        metrics=metrics,
    )

    async def _main() -> None:
        loop = asyncio.get_running_loop()
        stop_triggered = asyncio.Event()

        def _signal_handler() -> None:
            logging.info("shutdown signal received; draining active worker tasks...")
            stop_triggered.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _signal_handler)
            except NotImplementedError:
                pass

        worker.start()
        await stop_triggered.wait()
        await worker.stop()

    asyncio.run(_main())
    return 0
