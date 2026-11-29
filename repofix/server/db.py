"""Database engine management and transactional repository for RepairTask & TaskEvent."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine, create_engine, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from .models import Base, RepairTaskRow, TERMINAL_STATUSES, TaskEventRow, utc_now_dt


@dataclass(frozen=True)
class TaskSnapshot:
    id: str
    tenant_id: str
    idempotency_key: str | None
    repo_path: str
    workspace_copy_path: str
    task_prompt: str
    status: str
    version: int
    cancel_requested: bool
    execution_backend: str
    docker_image: str
    test_command: str
    final_test_command: str | None
    max_steps: int
    max_requests: int
    max_tokens: int
    max_changed_files: int
    rollback_on_failure: bool
    reserved_tokens: int
    worker_id: str
    run_id: str
    model: str
    attempt: int
    max_retries: int
    steps_completed: int
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    summary: str
    failure_kind: str
    error_message: str
    changed_files: list[str]
    result: dict[str, Any] | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "idempotency_key": self.idempotency_key,
            "repo_path": self.repo_path,
            "workspace_copy_path": self.workspace_copy_path,
            "task_prompt": self.task_prompt,
            "status": self.status,
            "version": self.version,
            "cancel_requested": self.cancel_requested,
            "execution_backend": self.execution_backend,
            "docker_image": self.docker_image,
            "test_command": self.test_command,
            "final_test_command": self.final_test_command,
            "max_steps": self.max_steps,
            "max_requests": self.max_requests,
            "max_tokens": self.max_tokens,
            "max_changed_files": self.max_changed_files,
            "rollback_on_failure": self.rollback_on_failure,
            "reserved_tokens": self.reserved_tokens,
            "worker_id": self.worker_id,
            "run_id": self.run_id,
            "model": self.model,
            "attempt": self.attempt,
            "max_retries": self.max_retries,
            "steps_completed": self.steps_completed,
            "usage": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cached_input_tokens": self.cached_input_tokens,
                "total_tokens": self.total_tokens,
            },
            "estimated_cost_usd": self.estimated_cost_usd,
            "summary": self.summary,
            "failure_kind": self.failure_kind,
            "error_message": self.error_message,
            "changed_files": self.changed_files,
            "result": self.result,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EventRecord:
    task_id: str
    seq: int
    event_type: str
    payload: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "seq": self.seq,
            "event_type": self.event_type,
            "payload": self.payload,
            "created_at": self.created_at,
        }


def build_engine(database_url: str) -> Engine:
    if database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
        if database_url in {"sqlite://", "sqlite:///:memory:"}:
            return create_engine(
                database_url,
                connect_args=connect_args,
                poolclass=StaticPool,
                future=True,
            )
        engine = create_engine(database_url, connect_args=connect_args, future=True)
        with engine.connect() as conn:
            conn.execute(text("PRAGMA journal_mode=WAL"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()
        return engine
    return create_engine(database_url, pool_pre_ping=True, pool_size=10, max_overflow=20, future=True)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.isoformat()


def _row_to_snapshot(row: RepairTaskRow) -> TaskSnapshot:
    return TaskSnapshot(
        id=row.id,
        tenant_id=row.tenant_id,
        idempotency_key=row.idempotency_key,
        repo_path=row.repo_path,
        workspace_copy_path=row.workspace_copy_path,
        task_prompt=row.task_prompt,
        status=row.status,
        version=row.version,
        cancel_requested=bool(row.cancel_requested),
        execution_backend=row.execution_backend,
        docker_image=row.docker_image,
        test_command=row.test_command,
        final_test_command=row.final_test_command,
        max_steps=row.max_steps,
        max_requests=row.max_requests,
        max_tokens=row.max_tokens,
        max_changed_files=row.max_changed_files,
        rollback_on_failure=bool(row.rollback_on_failure),
        reserved_tokens=row.reserved_tokens,
        worker_id=row.worker_id,
        run_id=row.run_id,
        model=row.model,
        attempt=row.attempt,
        max_retries=row.max_retries,
        steps_completed=row.steps_completed,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        cached_input_tokens=row.cached_input_tokens,
        total_tokens=row.total_tokens,
        estimated_cost_usd=row.estimated_cost_usd,
        summary=row.summary,
        failure_kind=row.failure_kind,
        error_message=row.error_message,
        changed_files=json.loads(row.changed_files_json or "[]"),
        result=json.loads(row.result_json) if row.result_json else None,
        created_at=_iso(row.created_at) or "",
        started_at=_iso(row.started_at),
        finished_at=_iso(row.finished_at),
        updated_at=_iso(row.updated_at) or "",
    )


class TaskRepository:
    """Thread-safe repository with optimistic CAS locking and event sourcing."""

    def __init__(self, database_url: str = "sqlite:///:memory:"):
        self.database_url = database_url
        self.engine = build_engine(database_url)
        Base.metadata.create_all(self.engine)
        self._ensure_schema_columns()
        self._session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self._event_lock = threading.RLock()

    def _ensure_schema_columns(self) -> None:
        from sqlalchemy import inspect

        inspector = inspect(self.engine)
        cols = {c["name"] for c in inspector.get_columns("repair_tasks")}
        if "reserved_tokens" not in cols:
            with self.engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE repair_tasks ADD COLUMN reserved_tokens INTEGER NOT NULL DEFAULT 0")
                )

    def ping(self) -> bool:
        with self.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True

    def create_task_idempotent(
        self,
        *,
        tenant_id: str,
        repo_path: str,
        task_prompt: str,
        idempotency_key: str | None = None,
        execution_backend: str = "local",
        docker_image: str = "repofix-pytest:latest",
        test_command: str = "pytest -q",
        final_test_command: str | None = None,
        max_steps: int = 12,
        max_requests: int = 0,
        max_tokens: int = 0,
        max_changed_files: int = 5,
        rollback_on_failure: bool = True,
        reserved_tokens: int = 0,
        max_retries: int = 2,
    ) -> tuple[TaskSnapshot, bool]:
        """Atomically create a task or return existing task matching `(tenant_id, idempotency_key)`."""
        with self._session_factory() as session:
            if idempotency_key:
                existing = session.scalar(
                    select(RepairTaskRow).where(
                        RepairTaskRow.tenant_id == tenant_id,
                        RepairTaskRow.idempotency_key == idempotency_key,
                    )
                )
                if existing is not None:
                    return _row_to_snapshot(existing), False

            now = utc_now_dt()
            row = RepairTaskRow(
                id=f"task_{uuid4().hex[:16]}",
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                repo_path=repo_path,
                task_prompt=task_prompt,
                status="queued",
                version=1,
                cancel_requested=0,
                execution_backend=execution_backend,
                docker_image=docker_image,
                test_command=test_command,
                final_test_command=final_test_command,
                max_steps=max_steps,
                max_requests=max_requests,
                max_tokens=max_tokens,
                max_changed_files=max_changed_files,
                rollback_on_failure=1 if rollback_on_failure else 0,
                reserved_tokens=reserved_tokens,
                max_retries=max_retries,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            try:
                session.commit()
                return _row_to_snapshot(row), True
            except IntegrityError:
                session.rollback()
                if not idempotency_key:
                    raise
                existing = session.scalar(
                    select(RepairTaskRow).where(
                        RepairTaskRow.tenant_id == tenant_id,
                        RepairTaskRow.idempotency_key == idempotency_key,
                    )
                )
                if existing is None:
                    raise
                return _row_to_snapshot(existing), False

    def find_by_idempotency_key(self, tenant_id: str, idempotency_key: str) -> TaskSnapshot | None:
        with self._session_factory() as session:
            row = session.scalar(
                select(RepairTaskRow).where(
                    RepairTaskRow.tenant_id == tenant_id,
                    RepairTaskRow.idempotency_key == idempotency_key,
                )
            )
            return _row_to_snapshot(row) if row is not None else None

    def get_task(self, task_id: str) -> TaskSnapshot | None:
        with self._session_factory() as session:
            row = session.get(RepairTaskRow, task_id)
            return _row_to_snapshot(row) if row is not None else None

    def list_tasks(
        self,
        *,
        tenant_id: str | None = None,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[TaskSnapshot], int]:
        with self._session_factory() as session:
            stmt = select(RepairTaskRow)
            count_stmt = select(func.count()).select_from(RepairTaskRow)
            if tenant_id:
                stmt = stmt.where(RepairTaskRow.tenant_id == tenant_id)
                count_stmt = count_stmt.where(RepairTaskRow.tenant_id == tenant_id)
            if status:
                stmt = stmt.where(RepairTaskRow.status == status)
                count_stmt = count_stmt.where(RepairTaskRow.status == status)
            total = int(session.scalar(count_stmt) or 0)
            rows = session.scalars(
                stmt.order_by(RepairTaskRow.created_at.desc()).limit(limit).offset(offset)
            ).all()
            return [_row_to_snapshot(row) for row in rows], total

    def claim_task_cas(
        self,
        *,
        task_id: str,
        worker_id: str,
        workspace_copy_path: str = "",
    ) -> TaskSnapshot | None:
        """Optimistic CAS claim: queued -> running with atomic version increment."""
        with self._session_factory() as session:
            row = session.get(RepairTaskRow, task_id)
            if row is None or row.status != "queued" or row.cancel_requested:
                return None
            now = utc_now_dt()
            result = session.execute(
                update(RepairTaskRow)
                .where(
                    RepairTaskRow.id == task_id,
                    RepairTaskRow.status == "queued",
                    RepairTaskRow.version == row.version,
                    RepairTaskRow.cancel_requested == 0,
                )
                .values(
                    status="running",
                    worker_id=worker_id,
                    workspace_copy_path=workspace_copy_path or row.workspace_copy_path,
                    attempt=row.attempt + 1,
                    version=row.version + 1,
                    started_at=now,
                    updated_at=now,
                )
            )
            session.commit()
            if result.rowcount != 1:
                return None
            updated = session.get(RepairTaskRow, task_id)
            return _row_to_snapshot(updated) if updated is not None else None

    def requeue_for_retry(self, task_id: str, error_message: str) -> TaskSnapshot | None:
        """Transition running -> queued if retry budget remains."""
        with self._session_factory() as session:
            row = session.get(RepairTaskRow, task_id)
            if row is None or row.status != "running":
                return None
            now = utc_now_dt()
            result = session.execute(
                update(RepairTaskRow)
                .where(
                    RepairTaskRow.id == task_id,
                    RepairTaskRow.version == row.version,
                )
                .values(
                    status="queued",
                    worker_id="",
                    error_message=error_message[:2000],
                    version=row.version + 1,
                    updated_at=now,
                )
            )
            session.commit()
            if result.rowcount != 1:
                return None
            updated = session.get(RepairTaskRow, task_id)
            return _row_to_snapshot(updated) if updated is not None else None

    def update_progress(
        self,
        task_id: str,
        *,
        run_id: str | None = None,
        model: str | None = None,
        steps_completed: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        total_tokens: int | None = None,
        estimated_cost_usd: float | None = None,
    ) -> None:
        values: dict[str, Any] = {"updated_at": utc_now_dt()}
        if run_id is not None:
            values["run_id"] = run_id
        if model is not None:
            values["model"] = model
        if steps_completed is not None:
            values["steps_completed"] = steps_completed
        if input_tokens is not None:
            values["input_tokens"] = input_tokens
        if output_tokens is not None:
            values["output_tokens"] = output_tokens
        if cached_input_tokens is not None:
            values["cached_input_tokens"] = cached_input_tokens
        if total_tokens is not None:
            values["total_tokens"] = total_tokens
        if estimated_cost_usd is not None:
            values["estimated_cost_usd"] = estimated_cost_usd
        with self._session_factory() as session:
            session.execute(
                update(RepairTaskRow).where(RepairTaskRow.id == task_id).values(**values)
            )
            session.commit()

    def complete_task(
        self,
        task_id: str,
        *,
        status: str,
        run_id: str = "",
        model: str = "",
        steps_completed: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
        total_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        summary: str = "",
        failure_kind: str = "",
        error_message: str = "",
        changed_files: list[str] | None = None,
        result: dict[str, Any] | None = None,
    ) -> TaskSnapshot | None:
        now = utc_now_dt()
        with self._session_factory() as session:
            row = session.get(RepairTaskRow, task_id)
            if row is None:
                return None
            session.execute(
                update(RepairTaskRow)
                .where(RepairTaskRow.id == task_id)
                .values(
                    status=status,
                    version=row.version + 1,
                    run_id=run_id or row.run_id,
                    model=model or row.model,
                    steps_completed=steps_completed,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_input_tokens,
                    total_tokens=total_tokens,
                    estimated_cost_usd=estimated_cost_usd,
                    summary=summary[:2000],
                    failure_kind=failure_kind[:64],
                    error_message=error_message[:2000],
                    changed_files_json=json.dumps(changed_files or [], ensure_ascii=False),
                    result_json=json.dumps(result, ensure_ascii=False) if result is not None else "",
                    finished_at=now,
                    updated_at=now,
                )
            )
            session.commit()
            updated = session.get(RepairTaskRow, task_id)
            return _row_to_snapshot(updated) if updated is not None else None

    def request_cancel(self, task_id: str) -> TaskSnapshot | None:
        """Cancel a queued task immediately via CAS, or flag a running task for cooperative cancellation."""
        with self._session_factory() as session:
            row = session.get(RepairTaskRow, task_id)
            if row is None:
                return None
            if row.status in TERMINAL_STATUSES:
                return _row_to_snapshot(row)
            now = utc_now_dt()
            if row.status == "queued":
                session.execute(
                    update(RepairTaskRow)
                    .where(RepairTaskRow.id == task_id, RepairTaskRow.version == row.version)
                    .values(
                        status="cancelled",
                        cancel_requested=1,
                        version=row.version + 1,
                        finished_at=now,
                        updated_at=now,
                    )
                )
            else:
                session.execute(
                    update(RepairTaskRow)
                    .where(RepairTaskRow.id == task_id)
                    .values(cancel_requested=1, updated_at=now)
                )
            session.commit()
            updated = session.get(RepairTaskRow, task_id)
            return _row_to_snapshot(updated) if updated is not None else None

    def is_cancel_requested(self, task_id: str) -> bool:
        with self._session_factory() as session:
            val = session.scalar(
                select(RepairTaskRow.cancel_requested).where(RepairTaskRow.id == task_id)
            )
            return bool(val)

    def append_event(self, task_id: str, event_type: str, payload: dict[str, Any]) -> EventRecord:
        """Append an ordered, immutable event with monotonic per-task `seq`.

        Multi-process safety:
        - On PostgreSQL, acquires a row-level `SELECT ... FOR UPDATE` lock on the parent
          `repair_tasks` row so concurrent `repofix-api` and `repofix-worker` processes
          never collide on `uq_task_events_task_seq` while allowing parallel tasks to write freely.
        - Includes an `IntegrityError` retry guard as a belt-and-suspenders fallback for SQLite.
        """
        is_postgres = self.engine.dialect.name == "postgresql"
        for attempt in range(5):
            with self._event_lock:
                with self._session_factory() as session:
                    if is_postgres:
                        session.execute(
                            select(RepairTaskRow.id)
                            .where(RepairTaskRow.id == task_id)
                            .with_for_update()
                        ).first()
                    max_seq = session.scalar(
                        select(func.max(TaskEventRow.seq)).where(TaskEventRow.task_id == task_id)
                    )
                    next_seq = int(max_seq or 0) + 1
                    now = utc_now_dt()
                    row = TaskEventRow(
                        task_id=task_id,
                        seq=next_seq,
                        event_type=event_type,
                        payload_json=json.dumps(payload, ensure_ascii=False),
                        created_at=now,
                    )
                    session.add(row)
                    try:
                        session.commit()
                    except IntegrityError:
                        session.rollback()
                        if attempt == 4:
                            raise
                        continue
                    return EventRecord(
                        task_id=task_id,
                        seq=next_seq,
                        event_type=event_type,
                        payload=payload,
                        created_at=_iso(now) or "",
                    )
        raise RuntimeError(f"failed to append event for task {task_id} after retries")

    def list_events_after(self, task_id: str, after_seq: int = 0, limit: int = 500) -> list[EventRecord]:
        with self._session_factory() as session:
            rows = session.scalars(
                select(TaskEventRow)
                .where(TaskEventRow.task_id == task_id, TaskEventRow.seq > after_seq)
                .order_by(TaskEventRow.seq.asc())
                .limit(limit)
            ).all()
            return [
                EventRecord(
                    task_id=row.task_id,
                    seq=row.seq,
                    event_type=row.event_type,
                    payload=json.loads(row.payload_json),
                    created_at=_iso(row.created_at) or "",
                )
                for row in rows
            ]

    def get_stats(self, tenant_id: str | None = None) -> dict[str, Any]:
        with self._session_factory() as session:
            status_stmt = select(RepairTaskRow.status, func.count()).group_by(RepairTaskRow.status)
            agg_stmt = select(
                func.count(RepairTaskRow.id),
                func.coalesce(func.sum(RepairTaskRow.total_tokens), 0),
                func.coalesce(func.sum(RepairTaskRow.estimated_cost_usd), 0.0),
                func.coalesce(func.avg(RepairTaskRow.steps_completed), 0.0),
            )
            if tenant_id:
                status_stmt = status_stmt.where(RepairTaskRow.tenant_id == tenant_id)
                agg_stmt = agg_stmt.where(RepairTaskRow.tenant_id == tenant_id)
            by_status = {status: int(count) for status, count in session.execute(status_stmt).all()}
            total, tokens, cost, avg_steps = session.execute(agg_stmt).one()
            completed = sum(count for status, count in by_status.items() if status in TERMINAL_STATUSES)
            succeeded = by_status.get("success", 0)
            pass_rate = round(succeeded / completed, 4) if completed > 0 else 0.0
            return {
                "total_tasks": int(total or 0),
                "completed_tasks": completed,
                "pass_rate": pass_rate,
                "by_status": by_status,
                "total_tokens": int(tokens or 0),
                "estimated_cost_usd": round(float(cost or 0.0), 6),
                "avg_steps": round(float(avg_steps or 0.0), 2),
            }
