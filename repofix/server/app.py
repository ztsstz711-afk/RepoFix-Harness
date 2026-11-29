"""FastAPI Control Plane for RepoFix-Harness.

Production API capabilities:
- Idempotent task submission via `Idempotency-Key` header + DB unique constraint
- Per-tenant sliding-window rate limiting (`429 Too Many Requests` + `Retry-After`)
- Lossless SSE streaming (`GET /api/v1/tasks/{task_id}/events`) with `Last-Event-ID` catch-up
  and subscribe-before-query monotonic `seq` deduplication
- Cooperative cancellation, conflict-safe workspace rollback, aggregated stats, and `/metrics`
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..run_manager import RunManager
from ..sandbox_pool import PooledDockerPytestExecutor
from .coordination import CoordinationBackend, create_coordination
from .db import TaskRepository, TaskSnapshot
from .metrics import ServerMetrics
from .models import TERMINAL_STATUSES
from .worker import TaskWorker

STATIC_DASHBOARD_PATH = Path(__file__).resolve().parent / "static" / "index.html"


@dataclass(frozen=True)
class ServerConfig:
    database_url: str = "sqlite:///./repofix_control_plane.db"
    redis_url: str | None = None
    work_root: str = "./.repofix_work"
    rate_limit_requests: int = 30
    rate_limit_window_seconds: int = 60
    tenant_token_quota: int = 0  # 0 means unlimited; set positive to enforce hourly/window token cap
    tenant_token_quota_window_seconds: int = 3600
    default_token_reservation: int = 10_000
    worker_concurrency: int = 2
    sse_heartbeat_seconds: float = 15.0
    embedded_worker: bool = False

    @classmethod
    def from_env(cls) -> "ServerConfig":
        return cls(
            database_url=os.getenv("REPOFIX_DATABASE_URL", "sqlite:///./repofix_control_plane.db"),
            redis_url=os.getenv("REPOFIX_REDIS_URL") or None,
            work_root=os.getenv("REPOFIX_WORK_ROOT", "./.repofix_work"),
            rate_limit_requests=int(os.getenv("REPOFIX_RATE_LIMIT_REQUESTS", "30")),
            rate_limit_window_seconds=int(os.getenv("REPOFIX_RATE_LIMIT_WINDOW_SECONDS", "60")),
            tenant_token_quota=int(os.getenv("REPOFIX_TENANT_TOKEN_QUOTA", "0")),
            tenant_token_quota_window_seconds=int(os.getenv("REPOFIX_TENANT_TOKEN_QUOTA_WINDOW_SECONDS", "3600")),
            default_token_reservation=int(os.getenv("REPOFIX_DEFAULT_TOKEN_RESERVATION", "10000")),
            worker_concurrency=int(os.getenv("REPOFIX_WORKER_CONCURRENCY", "2")),
            sse_heartbeat_seconds=float(os.getenv("REPOFIX_SSE_HEARTBEAT_SECONDS", "15")),
            embedded_worker=os.getenv("REPOFIX_EMBEDDED_WORKER", "0").lower() in {"1", "true", "yes"},
        )


class CreateTaskRequest(BaseModel):
    repo_path: str = Field(..., min_length=1, description="Local path to target Python repository")
    task: str = Field(..., min_length=1, description="Repair task description")
    execution_backend: str = Field(default="local", pattern="^(local|docker|docker-pool)$")
    docker_image: str = Field(default="repofix-pytest:latest", min_length=1)
    test_command: str = Field(default="pytest -q", min_length=1)
    final_test_command: str | None = Field(default=None)
    max_steps: int = Field(default=12, ge=1, le=50)
    max_requests: int = Field(default=0, ge=0, le=100)
    max_tokens: int = Field(default=0, ge=0, le=2_000_000)
    max_changed_files: int = Field(default=5, ge=0, le=100)
    rollback_on_failure: bool = Field(default=True)
    max_retries: int = Field(default=2, ge=1, le=5)


def _format_sse(event: dict[str, Any]) -> str:
    seq = event["seq"]
    event_type = event["event_type"]
    data = json.dumps(event, ensure_ascii=False)
    return f"id: {seq}\nevent: {event_type}\ndata: {data}\n\n"


def _normalize_metric_path(request: Request) -> str:
    route = request.scope.get("route")
    if route is not None and getattr(route, "path", None):
        return str(route.path)
    return request.url.path


def create_app(
    config: ServerConfig | None = None,
    *,
    repository: TaskRepository | None = None,
    coordination: CoordinationBackend | None = None,
    worker: TaskWorker | None = None,
    provider_factory: Callable[[TaskSnapshot], Any] | None = None,
    sandbox_pool: PooledDockerPytestExecutor | None = None,
    metrics: ServerMetrics | None = None,
    start_embedded_worker: bool | None = None,
) -> FastAPI:
    cfg = config or ServerConfig.from_env()
    repo = repository or TaskRepository(cfg.database_url)
    coord = coordination or create_coordination(cfg.redis_url)
    srv_metrics = metrics or ServerMetrics()
    run_embedded = cfg.embedded_worker if start_embedded_worker is None else start_embedded_worker

    active_worker = worker
    if active_worker is None and run_embedded:
        active_worker = TaskWorker(
            repository=repo,
            coordination=coord,
            provider_factory=provider_factory,
            work_root=cfg.work_root,
            concurrency=cfg.worker_concurrency,
            token_quota_window_seconds=cfg.tenant_token_quota_window_seconds,
            sandbox_pool=sandbox_pool,
            metrics=srv_metrics,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if active_worker is not None and run_embedded:
            active_worker.start()
        try:
            yield
        finally:
            if active_worker is not None and run_embedded:
                await active_worker.stop()

    app = FastAPI(
        title="RepoFix Control Plane API",
        version="5.0.0",
        description="Production async backend & sandbox orchestration API for RepoFix Coding Agent Harness",
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.repository = repo
    app.state.coordination = coord
    app.state.worker = active_worker
    app.state.sandbox_pool = sandbox_pool
    app.state.metrics = srv_metrics

    @app.middleware("http")
    async def prometheus_middleware(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        duration = time.perf_counter() - started
        srv_metrics.record_http(
            request.method,
            _normalize_metric_path(request),
            response.status_code,
            duration,
        )
        return response

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> HTMLResponse:
        if STATIC_DASHBOARD_PATH.is_file():
            return HTMLResponse(STATIC_DASHBOARD_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>RepoFix Control Plane API v5.0</h1><p>Visit <a href='/docs'>/docs</a></p>")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, Any]:
        db_ok = repo.ping()
        broker_ok = coord.ping()
        if not (db_ok and broker_ok):
            raise HTTPException(status_code=503, detail="dependencies not ready")
        return {
            "status": "ready",
            "database": "ok",
            "coordination": "ok",
            "queue_depth": coord.queue_depth(),
            "dlq_depth": coord.dlq_depth(),
        }

    @app.get("/metrics")
    def metrics_endpoint() -> Response:
        body, content_type = srv_metrics.render_prometheus()
        return Response(content=body, media_type=content_type)

    @app.post("/api/v1/tasks")
    def create_task(
        payload: CreateTaskRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_tenant_id: str = Header(default="default", alias="X-Tenant-Id"),
    ) -> JSONResponse:
        tenant_id = (x_tenant_id or "default").strip()[:64]
        decision = coord.check_rate_limit(
            tenant_id,
            limit=cfg.rate_limit_requests,
            window_seconds=cfg.rate_limit_window_seconds,
        )
        if not decision.allowed:
            srv_metrics.record_rate_limited(tenant_id)
            return JSONResponse(
                status_code=429,
                content={
                    "detail": "rate limit exceeded",
                    "tenant_id": tenant_id,
                    "retry_after_seconds": decision.retry_after_seconds,
                },
                headers={"Retry-After": str(max(1, int(decision.retry_after_seconds + 0.999)))},
            )

        resolved_repo = Path(payload.repo_path).resolve()
        if not resolved_repo.is_dir():
            raise HTTPException(status_code=400, detail=f"repository directory not found: {resolved_repo}")

        clean_idem = idempotency_key.strip() if idempotency_key else None
        if clean_idem:
            existing = repo.find_by_idempotency_key(tenant_id, clean_idem)
            if existing is not None:
                srv_metrics.record_task_submitted(tenant_id, deduplicated=True)
                return JSONResponse(
                    status_code=200,
                    content={"deduplicated": True, "task": existing.to_dict()},
                    headers={
                        "X-RateLimit-Remaining": str(decision.remaining),
                        "X-Idempotency-Hit": "true",
                    },
                )

        # Phase 1 token-quota reservation (atomic Lua on Redis) before persisting/enqueueing
        reserve_amount = 0
        if cfg.tenant_token_quota > 0:
            reserve_amount = payload.max_tokens if payload.max_tokens > 0 else cfg.default_token_reservation
            quota_decision = coord.reserve_token_quota(
                tenant_id,
                reserve_tokens=reserve_amount,
                limit_tokens=cfg.tenant_token_quota,
                window_seconds=cfg.tenant_token_quota_window_seconds,
            )
            if not quota_decision.allowed:
                srv_metrics.record_rate_limited(tenant_id)
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": "tenant token quota exceeded",
                        "tenant_id": tenant_id,
                        "used_tokens": quota_decision.used_tokens,
                        "remaining_tokens": quota_decision.remaining_tokens,
                        "limit_tokens": quota_decision.limit_tokens,
                    },
                    headers={"Retry-After": str(cfg.tenant_token_quota_window_seconds)},
                )

        snapshot, created = repo.create_task_idempotent(
            tenant_id=tenant_id,
            idempotency_key=clean_idem,
            repo_path=str(resolved_repo),
            task_prompt=payload.task,
            execution_backend=payload.execution_backend,
            docker_image=payload.docker_image,
            test_command=payload.test_command,
            final_test_command=payload.final_test_command,
            max_steps=payload.max_steps,
            max_requests=payload.max_requests,
            max_tokens=payload.max_tokens,
            max_changed_files=payload.max_changed_files,
            rollback_on_failure=payload.rollback_on_failure,
            reserved_tokens=reserve_amount,
            max_retries=payload.max_retries,
        )
        if not created and reserve_amount > 0:
            # Refund duplicate-request reservation immediately so idempotent retries never leak quota
            coord.reconcile_token_quota(
                tenant_id,
                reserved_tokens=reserve_amount,
                actual_tokens=0,
                window_seconds=cfg.tenant_token_quota_window_seconds,
            )
        srv_metrics.record_task_submitted(tenant_id, deduplicated=not created)
        if created:
            event = repo.append_event(
                snapshot.id,
                "task_queued",
                {"tenant_id": tenant_id, "execution_backend": snapshot.execution_backend},
            )
            coord.publish_event(snapshot.id, event.to_dict())
            coord.enqueue_task(snapshot.id)
            srv_metrics.queue_depth.set(coord.queue_depth())

        return JSONResponse(
            status_code=202 if created else 200,
            content={
                "deduplicated": not created,
                "task": snapshot.to_dict(),
            },
            headers={
                "X-RateLimit-Remaining": str(decision.remaining),
                "X-Idempotency-Hit": "false" if created else "true",
            },
        )

    @app.get("/api/v1/tasks")
    def list_tasks(
        status: str | None = Query(default=None),
        tenant_id: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        tasks, total = repo.list_tasks(tenant_id=tenant_id, status=status, limit=limit, offset=offset)
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [t.to_dict() for t in tasks],
        }

    @app.get("/api/v1/tasks/{task_id}")
    def get_task(task_id: str) -> dict[str, Any]:
        task = repo.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
        return task.to_dict()

    @app.get("/api/v1/tasks/{task_id}/events")
    async def stream_task_events(
        task_id: str,
        after_seq: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        task = repo.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")

        cursor = after_seq
        if last_event_id:
            try:
                cursor = max(cursor, int(last_event_id.strip()))
            except ValueError:
                pass

        async def event_generator() -> AsyncIterator[str]:
            # Subscribe BEFORE querying DB so events arriving during catch-up are never lost,
            # then deduplicate strictly via monotonic `seq`.
            subscription = coord.subscribe_events(task_id)
            live_iter = subscription.__aiter__()
            pending_next: asyncio.Task[dict[str, Any]] | None = None
            last_sent = cursor
            try:
                pending_next = asyncio.create_task(live_iter.__anext__())
                # Allow subscription coroutine one event-loop turn to register before DB snapshot
                await asyncio.sleep(0)

                backlog = repo.list_events_after(task_id, after_seq=last_sent)
                for ev in backlog:
                    ev_dict = ev.to_dict()
                    last_sent = max(last_sent, ev.seq)
                    yield _format_sse(ev_dict)
                    if ev.payload.get("terminal"):
                        return

                refreshed = repo.get_task(task_id)
                if refreshed is not None and refreshed.status in TERMINAL_STATUSES:
                    # Drain any events committed between backlog read and terminal status check
                    tail = repo.list_events_after(task_id, after_seq=last_sent)
                    for ev in tail:
                        last_sent = max(last_sent, ev.seq)
                        yield _format_sse(ev.to_dict())
                    return

                while True:
                    try:
                        live_event = await asyncio.wait_for(
                            asyncio.shield(pending_next),
                            timeout=cfg.sse_heartbeat_seconds,
                        )
                    except StopAsyncIteration:
                        return
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        current = repo.get_task(task_id)
                        if current is not None and current.status in TERMINAL_STATUSES:
                            tail = repo.list_events_after(task_id, after_seq=last_sent)
                            for ev in tail:
                                last_sent = max(last_sent, ev.seq)
                                yield _format_sse(ev.to_dict())
                            return
                        continue

                    pending_next = asyncio.create_task(live_iter.__anext__())
                    seq = int(live_event.get("seq", 0))
                    if seq <= last_sent:
                        continue
                    last_sent = seq
                    yield _format_sse(live_event)
                    if live_event.get("payload", {}).get("terminal"):
                        return
            finally:
                if pending_next is not None and not pending_next.done():
                    pending_next.cancel()
                    try:
                        await pending_next
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
                aclose = getattr(subscription, "aclose", None)
                if aclose is not None:
                    await aclose()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/v1/tasks/{task_id}/cancel")
    def cancel_task(task_id: str) -> dict[str, Any]:
        before = repo.get_task(task_id)
        updated = repo.request_cancel(task_id)
        if updated is None:
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
        if (
            before is not None
            and before.status == "queued"
            and updated.status == "cancelled"
            and updated.reserved_tokens > 0
        ):
            coord.reconcile_token_quota(
                updated.tenant_id,
                reserved_tokens=updated.reserved_tokens,
                actual_tokens=0,
                window_seconds=cfg.tenant_token_quota_window_seconds,
            )
        event_type = "task_cancelled" if updated.status == "cancelled" else "task_cancel_requested"
        event = repo.append_event(
            task_id,
            event_type,
            {"status": updated.status, "terminal": updated.status == "cancelled"},
        )
        coord.publish_event(task_id, event.to_dict())
        return updated.to_dict()

    @app.post("/api/v1/tasks/{task_id}/rollback")
    def rollback_task(task_id: str, force: bool = Query(default=False)) -> dict[str, Any]:
        task = repo.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
        if not task.workspace_copy_path or not task.run_id:
            raise HTTPException(status_code=400, detail="task has no recorded workspace run to roll back")
        try:
            rolled = RunManager(task.workspace_copy_path).rollback(task.run_id, force=force)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        event = repo.append_event(
            task_id,
            "task_rolled_back",
            {
                "run_id": rolled.run_id,
                "rollback_files": rolled.evaluation.rollback_files,
            },
        )
        coord.publish_event(task_id, event.to_dict())
        return {
            "task_id": task_id,
            "run_id": rolled.run_id,
            "rollback_performed": rolled.evaluation.rollback_performed,
            "rollback_files": rolled.evaluation.rollback_files,
        }

    @app.get("/api/v1/tenants/{tenant_id}/quota")
    def get_tenant_quota(tenant_id: str) -> dict[str, Any]:
        usage = coord.get_token_quota_usage(
            tenant_id,
            limit_tokens=cfg.tenant_token_quota,
            window_seconds=cfg.tenant_token_quota_window_seconds,
        )
        return {
            "tenant_id": tenant_id,
            "allowed": usage.allowed,
            "used_tokens": usage.used_tokens,
            "remaining_tokens": usage.remaining_tokens,
            "limit_tokens": usage.limit_tokens,
            "window_seconds": cfg.tenant_token_quota_window_seconds,
        }

    @app.get("/api/v1/stats")
    def get_stats(tenant_id: str | None = Query(default=None)) -> dict[str, Any]:
        stats = repo.get_stats(tenant_id=tenant_id)
        stats["queue_depth"] = coord.queue_depth()
        stats["dlq_depth"] = coord.dlq_depth()
        if sandbox_pool is not None:
            stats["sandbox_pool"] = sandbox_pool.stats().to_dict()
        return stats

    return app
