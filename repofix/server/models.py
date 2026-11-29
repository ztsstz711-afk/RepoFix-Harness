"""SQLAlchemy 2.0 relational schema for tasks and event-sourced trajectory logs.

Designed for PostgreSQL 16 in production and SQLite in local dev/CI:
- Composite indexes for hot pagination queries (`status + created_at`, `tenant_id + created_at`)
- Unique `(tenant_id, idempotency_key)` for race-free API deduplication
- Optimistic locking column `version` for CAS status transitions across distributed workers
- Monotonic `(task_id, seq)` event log enabling lossless SSE `Last-Event-ID` catch-up & replay
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


TERMINAL_STATUSES = frozenset(
    {
        "success",
        "verification_failed",
        "budget_exhausted",
        "stalled",
        "preflight_failed",
        "error",
        "cancelled",
    }
)


class Base(DeclarativeBase):
    pass


class RepairTaskRow(Base):
    __tablename__ = "repair_tasks"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_repair_tasks_tenant_idem"),
        Index("ix_repair_tasks_status_created", "status", "created_at"),
        Index("ix_repair_tasks_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)

    repo_path: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_copy_path: Mapped[str] = mapped_column(Text, nullable=False, default="")
    task_prompt: Mapped[str] = mapped_column(Text, nullable=False)

    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    cancel_requested: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    execution_backend: Mapped[str] = mapped_column(String(32), nullable=False, default="local")
    docker_image: Mapped[str] = mapped_column(String(128), nullable=False, default="repofix-pytest:latest")
    test_command: Mapped[str] = mapped_column(String(256), nullable=False, default="pytest -q")
    final_test_command: Mapped[str | None] = mapped_column(String(256), nullable=True)
    max_steps: Mapped[int] = mapped_column(Integer, nullable=False, default=12)
    max_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_changed_files: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    rollback_on_failure: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    reserved_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    worker_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=2)

    steps_completed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    failure_kind: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    changed_files_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    result_json: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now_dt)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now_dt)


class TaskEventRow(Base):
    __tablename__ = "task_events"
    __table_args__ = (
        UniqueConstraint("task_id", "seq", name="uq_task_events_task_seq"),
        Index("ix_task_events_task_seq", "task_id", "seq"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("repair_tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now_dt)
