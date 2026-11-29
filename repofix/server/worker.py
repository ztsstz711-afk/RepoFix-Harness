"""Async concurrent worker pool bridging Redis Streams tasks to isolated AgentLoop runs.

Features:
- Bounded concurrency across multiple simultaneous coding-agent runs
- Per-task isolated workspace copy (source repository is never mutated concurrently)
- Distributed lock + optimistic DB CAS claiming to prevent split-brain duplicate runs
- Live event persistence (`task_events`) + Pub/Sub broadcast for real-time SSE streaming
- Cooperative cancellation, exponential-backoff retry, DLQ routing, and stale-task reclamation
- Periodic orphan Docker sandbox reaping and graceful SIGTERM shutdown
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from ..loop import AgentLoop
from ..provider import OpenAICompatibleProvider
from ..sandbox_pool import PooledDockerPytestExecutor
from ..schemas import RunState
from .coordination import CoordinationBackend, QueueMessage
from .db import TaskRepository, TaskSnapshot
from .metrics import ServerMetrics

logger = logging.getLogger(__name__)

COPY_IGNORE = shutil.ignore_patterns(".repofix", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache")


class _TaskCancelledError(RuntimeError):
    """Internal cooperative cancellation exception raised inside AgentLoop event callback."""


def default_provider_factory(_task: TaskSnapshot):
    return OpenAICompatibleProvider()


class TaskWorker:
    def __init__(
        self,
        repository: TaskRepository,
        coordination: CoordinationBackend,
        *,
        provider_factory: Callable[[TaskSnapshot], Any] | None = None,
        work_root: str | Path | None = None,
        worker_id: str | None = None,
        concurrency: int = 2,
        poll_timeout_seconds: float = 0.25,
        reclaim_interval_seconds: float = 30.0,
        reclaim_min_idle_seconds: float = 120.0,
        lock_ttl_seconds: float = 300.0,
        retry_backoff_base_seconds: float = 0.5,
        token_quota_window_seconds: int = 3600,
        sandbox_pool: PooledDockerPytestExecutor | None = None,
        metrics: ServerMetrics | None = None,
    ):
        if concurrency < 1:
            raise ValueError("worker concurrency must be >= 1")
        self.repository = repository
        self.coordination = coordination
        self.provider_factory = provider_factory or default_provider_factory
        self.work_root = Path(work_root) if work_root else Path(tempfile.gettempdir()) / "repofix-workspaces"
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.worker_id = worker_id or f"worker-{uuid4().hex[:8]}"
        self.concurrency = concurrency
        self.poll_timeout_seconds = poll_timeout_seconds
        self.reclaim_interval_seconds = reclaim_interval_seconds
        self.reclaim_min_idle_seconds = reclaim_min_idle_seconds
        self.lock_ttl_seconds = lock_ttl_seconds
        self.retry_backoff_base_seconds = retry_backoff_base_seconds
        self.token_quota_window_seconds = token_quota_window_seconds
        self.sandbox_pool = sandbox_pool
        self.metrics = metrics

        self._stop_event = asyncio.Event()
        self._semaphore = asyncio.Semaphore(concurrency)
        self._in_flight: set[asyncio.Task[None]] = set()
        self._runner_task: asyncio.Task[None] | None = None
        self._maintenance_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop_event.clear()
        self._runner_task = asyncio.create_task(self._consume_loop(), name=f"{self.worker_id}-consumer")
        self._maintenance_task = asyncio.create_task(
            self._maintenance_loop(), name=f"{self.worker_id}-maintenance"
        )

    async def stop(self, drain_timeout_seconds: float = 15.0) -> None:
        self._stop_event.set()
        for task in (self._runner_task, self._maintenance_task):
            if task is not None:
                try:
                    await asyncio.wait_for(task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    task.cancel()
        if self._in_flight:
            done, pending = await asyncio.wait(self._in_flight, timeout=drain_timeout_seconds)
            for p in pending:
                p.cancel()
        if self.sandbox_pool is not None:
            self.sandbox_pool.shutdown()

    async def run_forever(self) -> None:
        self.start()
        try:
            if self._runner_task is not None:
                await self._runner_task
        finally:
            await self.stop()

    async def _consume_loop(self) -> None:
        while not self._stop_event.is_set():
            await self._semaphore.acquire()
            if self._stop_event.is_set():
                self._semaphore.release()
                break
            msg = await asyncio.to_thread(
                self.coordination.dequeue_task,
                self.worker_id,
                self.poll_timeout_seconds,
            )
            if self.metrics is not None:
                self.metrics.queue_depth.set(self.coordination.queue_depth())
            if msg is None:
                self._semaphore.release()
                continue
            self._spawn_handler(msg)

    async def _maintenance_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.reclaim_interval_seconds)
                break
            except asyncio.TimeoutError:
                pass
            try:
                reclaimed = await asyncio.to_thread(
                    self.coordination.reclaim_stale_tasks,
                    self.worker_id,
                    self.reclaim_min_idle_seconds,
                )
                for msg in reclaimed:
                    await self._semaphore.acquire()
                    self._spawn_handler(msg)
                if self.sandbox_pool is not None:
                    await asyncio.to_thread(self.sandbox_pool.reap_expired)
            except Exception as exc:
                logger.warning("worker maintenance iteration failed: %s", exc)

    def _spawn_handler(self, msg: QueueMessage) -> None:
        task = asyncio.create_task(self._handle_message(msg), name=f"exec-{msg.task_id}")
        self._in_flight.add(task)

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            self._in_flight.discard(done_task)
            self._semaphore.release()
            if self.metrics is not None:
                self.metrics.active_workers.set(len(self._in_flight))

        if self.metrics is not None:
            self.metrics.active_workers.set(len(self._in_flight))
        task.add_done_callback(_cleanup)

    async def _handle_message(self, msg: QueueMessage) -> None:
        await asyncio.to_thread(self._execute_task_sync, msg)

    def _emit_event(self, task_id: str, event_type: str, payload: dict[str, Any]) -> None:
        record = self.repository.append_event(task_id, event_type, payload)
        self.coordination.publish_event(task_id, record.to_dict())

    def _prepare_isolated_workspace(self, task: TaskSnapshot) -> Path:
        source = Path(task.repo_path).resolve()
        if not source.is_dir():
            raise FileNotFoundError(f"source repository not found: {source}")
        target = self.work_root / task.id
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target, ignore=COPY_IGNORE)
        return target

    def _execute_task_sync(self, msg: QueueMessage) -> None:
        task_id = msg.task_id
        lock_key = f"task:{task_id}"
        lock_token = self.coordination.acquire_lock(lock_key, ttl_seconds=self.lock_ttl_seconds)
        if lock_token is None:
            logger.info("skipping locked task %s", task_id)
            return

        started = time.perf_counter()
        try:
            snapshot = self.repository.get_task(task_id)
            if snapshot is None or snapshot.status != "queued" or snapshot.cancel_requested:
                self.coordination.ack_task(msg.message_id)
                return

            workspace_path = self._prepare_isolated_workspace(snapshot)
            claimed = self.repository.claim_task_cas(
                task_id=task_id,
                worker_id=self.worker_id,
                workspace_copy_path=str(workspace_path),
            )
            if claimed is None:
                self.coordination.ack_task(msg.message_id)
                return

            self._emit_event(
                task_id,
                "task_started",
                {
                    "worker_id": self.worker_id,
                    "attempt": claimed.attempt,
                    "execution_backend": claimed.execution_backend,
                },
            )

            def on_harness_event(state: RunState, event: dict[str, Any]) -> None:
                self.coordination.renew_lock(lock_key, lock_token, ttl_seconds=self.lock_ttl_seconds)
                event_type = str(event.get("type", "step"))
                sanitized_payload = {
                    "step": state.step,
                    "status": state.status,
                    "run_id": state.run_id,
                    "tokens": state.usage.total_tokens,
                    "estimated_cost_usd": state.estimated_cost_usd,
                    **event,
                }
                self.repository.update_progress(
                    task_id,
                    run_id=state.run_id,
                    model=state.model,
                    steps_completed=state.step,
                    input_tokens=state.usage.input_tokens,
                    output_tokens=state.usage.output_tokens,
                    cached_input_tokens=state.usage.cached_input_tokens,
                    total_tokens=state.usage.total_tokens,
                    estimated_cost_usd=state.estimated_cost_usd,
                )
                self._emit_event(task_id, event_type, sanitized_payload)
                if self.repository.is_cancel_requested(task_id):
                    raise _TaskCancelledError("task cancelled by client request")

            provider = self.provider_factory(claimed)
            loop = AgentLoop(
                provider=provider,
                repo=str(workspace_path),
                max_steps=claimed.max_steps,
                on_event=on_harness_event,
                max_requests=claimed.max_requests,
                max_tokens=claimed.max_tokens,
                max_changed_files=claimed.max_changed_files,
                rollback_on_failure=claimed.rollback_on_failure,
                test_command=claimed.test_command,
                final_test_command=claimed.final_test_command,
                execution_backend=claimed.execution_backend,
                docker_image=claimed.docker_image,
            )
            if self.sandbox_pool is not None and claimed.execution_backend in {"docker", "docker-pool"}:
                loop.runtime.pytest_executor = self.sandbox_pool

            final_state = loop.run(claimed.task_prompt)
            elapsed = time.perf_counter() - started
            completed = self.repository.complete_task(
                task_id,
                status=final_state.status,
                run_id=final_state.run_id,
                model=final_state.model,
                steps_completed=final_state.step,
                input_tokens=final_state.usage.input_tokens,
                output_tokens=final_state.usage.output_tokens,
                cached_input_tokens=final_state.usage.cached_input_tokens,
                total_tokens=final_state.usage.total_tokens,
                estimated_cost_usd=final_state.estimated_cost_usd,
                summary=final_state.summary,
                failure_kind=final_state.failure_kind,
                error_message=final_state.error,
                changed_files=final_state.evaluation.changed_files,
                result=final_state.to_dict(),
            )
            if self.metrics is not None:
                self.metrics.record_task_completed(final_state.status, elapsed)
                self.metrics.record_tokens(
                    final_state.usage.input_tokens,
                    final_state.usage.output_tokens,
                    final_state.usage.cached_input_tokens,
                )
            if claimed.reserved_tokens > 0:
                self.coordination.reconcile_token_quota(
                    claimed.tenant_id,
                    reserved_tokens=claimed.reserved_tokens,
                    actual_tokens=final_state.usage.total_tokens,
                    window_seconds=self.token_quota_window_seconds,
                )
            self._emit_event(
                task_id,
                "task_completed",
                {
                    "status": final_state.status,
                    "run_id": final_state.run_id,
                    "steps": final_state.step,
                    "changed_files": final_state.evaluation.changed_files,
                    "total_tokens": final_state.usage.total_tokens,
                    "estimated_cost_usd": final_state.estimated_cost_usd,
                    "duration_ms": int(elapsed * 1000),
                    "summary": final_state.summary,
                    "error": final_state.error,
                    "terminal": True,
                },
            )
            if completed is not None:
                self.coordination.ack_task(msg.message_id)
        except _TaskCancelledError:
            elapsed = time.perf_counter() - started
            cancelled_snap = self.repository.get_task(task_id)
            if cancelled_snap is not None and cancelled_snap.reserved_tokens > 0:
                self.coordination.reconcile_token_quota(
                    cancelled_snap.tenant_id,
                    reserved_tokens=cancelled_snap.reserved_tokens,
                    actual_tokens=cancelled_snap.total_tokens,
                    window_seconds=self.token_quota_window_seconds,
                )
            self.repository.complete_task(
                task_id,
                status="cancelled",
                failure_kind="cancelled",
                error_message="cancelled by user request",
            )
            if self.metrics is not None:
                self.metrics.record_task_completed("cancelled", elapsed)
            self._emit_event(
                task_id,
                "task_cancelled",
                {"status": "cancelled", "duration_ms": int(elapsed * 1000), "terminal": True},
            )
            self.coordination.ack_task(msg.message_id)
        except Exception as exc:
            elapsed = time.perf_counter() - started
            error_msg = f"{type(exc).__name__}: {exc}"
            current = self.repository.get_task(task_id)
            if current is not None and current.attempt < current.max_retries:
                self.repository.requeue_for_retry(task_id, error_msg)
                backoff = self.retry_backoff_base_seconds * (2 ** max(current.attempt - 1, 0))
                self._emit_event(
                    task_id,
                    "task_requeued",
                    {
                        "attempt": current.attempt,
                        "max_retries": current.max_retries,
                        "backoff_seconds": backoff,
                        "error": error_msg[:500],
                    },
                )
                self.coordination.ack_task(msg.message_id)
                time.sleep(min(backoff, 5.0))
                self.coordination.enqueue_task(task_id)
            else:
                if current is not None and current.reserved_tokens > 0:
                    self.coordination.reconcile_token_quota(
                        current.tenant_id,
                        reserved_tokens=current.reserved_tokens,
                        actual_tokens=current.total_tokens,
                        window_seconds=self.token_quota_window_seconds,
                    )
                self.repository.complete_task(
                    task_id,
                    status="error",
                    failure_kind="worker_exception",
                    error_message=error_msg,
                )
                dlq_id = self.coordination.send_to_dlq(task_id, error_msg)
                if self.metrics is not None:
                    self.metrics.record_task_completed("error", elapsed)
                self._emit_event(
                    task_id,
                    "task_failed",
                    {
                        "status": "error",
                        "dlq_id": dlq_id,
                        "error": error_msg[:500],
                        "terminal": True,
                    },
                )
                self.coordination.ack_task(msg.message_id)
        finally:
            self.coordination.release_lock(lock_key, lock_token)
            if self.metrics is not None:
                self.metrics.queue_depth.set(self.coordination.queue_depth())
