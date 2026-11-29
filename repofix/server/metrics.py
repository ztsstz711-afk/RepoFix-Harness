"""Prometheus metrics instrumentation for RepoFix control plane, workers, and sandboxes."""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)


class ServerMetrics:
    """Encapsulated Prometheus registry so multiple app instances/tests never collide."""

    def __init__(self, registry: CollectorRegistry | None = None):
        self.registry = registry or CollectorRegistry()
        self.http_requests_total = Counter(
            "repofix_http_requests_total",
            "Total HTTP requests handled by the control plane API",
            ["method", "path", "status"],
            registry=self.registry,
        )
        self.http_request_duration_seconds = Histogram(
            "repofix_http_request_duration_seconds",
            "HTTP request latency in seconds",
            ["method", "path"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
            registry=self.registry,
        )
        self.tasks_submitted_total = Counter(
            "repofix_tasks_submitted_total",
            "Total repair tasks submitted via API",
            ["tenant_id", "deduplicated"],
            registry=self.registry,
        )
        self.tasks_completed_total = Counter(
            "repofix_tasks_completed_total",
            "Total repair tasks reaching terminal state",
            ["status"],
            registry=self.registry,
        )
        self.task_duration_seconds = Histogram(
            "repofix_task_duration_seconds",
            "End-to-end worker execution time for repair tasks",
            ["status"],
            buckets=(0.1, 0.5, 1.0, 5.0, 15.0, 30.0, 60.0, 180.0, 600.0),
            registry=self.registry,
        )
        self.tokens_consumed_total = Counter(
            "repofix_tokens_consumed_total",
            "Total LLM tokens consumed by repair tasks",
            ["kind"],
            registry=self.registry,
        )
        self.rate_limit_rejected_total = Counter(
            "repofix_rate_limit_rejected_total",
            "Total API requests rejected by sliding-window rate limiter",
            ["tenant_id"],
            registry=self.registry,
        )
        self.sandbox_acquisitions_total = Counter(
            "repofix_sandbox_acquisitions_total",
            "Total Docker sandbox acquisitions by warm/cold mode",
            ["mode"],
            registry=self.registry,
        )
        self.sandbox_acquire_duration_seconds = Histogram(
            "repofix_sandbox_acquire_duration_seconds",
            "Latency to acquire a sandbox slot",
            ["mode"],
            buckets=(0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
            registry=self.registry,
        )
        self.sandbox_reaped_total = Counter(
            "repofix_sandbox_reaped_total",
            "Total expired/orphan sandbox containers reaped by GC",
            registry=self.registry,
        )
        self.queue_depth = Gauge(
            "repofix_queue_depth",
            "Current pending task count in broker queue",
            registry=self.registry,
        )
        self.active_workers = Gauge(
            "repofix_active_workers",
            "Current in-flight tasks executing in worker pool",
            registry=self.registry,
        )

    def record_http(self, method: str, path: str, status: int, duration_seconds: float) -> None:
        self.http_requests_total.labels(method=method, path=path, status=str(status)).inc()
        self.http_request_duration_seconds.labels(method=method, path=path).observe(duration_seconds)

    def record_task_submitted(self, tenant_id: str, deduplicated: bool) -> None:
        self.tasks_submitted_total.labels(
            tenant_id=tenant_id,
            deduplicated="true" if deduplicated else "false",
        ).inc()

    def record_task_completed(self, status: str, duration_seconds: float) -> None:
        self.tasks_completed_total.labels(status=status).inc()
        self.task_duration_seconds.labels(status=status).observe(max(duration_seconds, 0.0))

    def record_tokens(self, input_tokens: int, output_tokens: int, cached_input_tokens: int) -> None:
        if input_tokens > 0:
            self.tokens_consumed_total.labels(kind="input").inc(input_tokens)
        if output_tokens > 0:
            self.tokens_consumed_total.labels(kind="output").inc(output_tokens)
        if cached_input_tokens > 0:
            self.tokens_consumed_total.labels(kind="cached_input").inc(cached_input_tokens)

    def record_rate_limited(self, tenant_id: str) -> None:
        self.rate_limit_rejected_total.labels(tenant_id=tenant_id).inc()

    def record_sandbox_acquire(self, mode: str, duration_seconds: float) -> None:
        self.sandbox_acquisitions_total.labels(mode=mode).inc()
        self.sandbox_acquire_duration_seconds.labels(mode=mode).observe(max(duration_seconds, 0.0))

    def record_sandbox_reaped(self, count: int) -> None:
        if count > 0:
            self.sandbox_reaped_total.inc(count)

    def render_prometheus(self) -> tuple[bytes, str]:
        return generate_latest(self.registry), CONTENT_TYPE_LATEST
