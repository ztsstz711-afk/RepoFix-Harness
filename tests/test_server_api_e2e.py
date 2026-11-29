"""End-to-end integration tests for FastAPI Control Plane, Worker Pool, SSE Replay, CAS & DLQ."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from repofix.schemas import Action, ModelDecision, TokenUsage
from repofix.server.app import ServerConfig, create_app
from repofix.server.coordination import MemoryCoordination
from repofix.server.db import TaskRepository
from repofix.server.metrics import ServerMetrics


TOY_REPO = Path(__file__).resolve().parent.parent / "examples" / "toy_repo"


class DeterministicFixProvider:
    def __init__(self) -> None:
        self.calls = 0

    def next_action(self, _context: str) -> ModelDecision:
        self.calls += 1
        if self.calls == 1:
            return ModelDecision(
                action=Action(
                    name="apply_patch",
                    arguments={
                        "path": "calculator.py",
                        "old_text": "return a - b",
                        "new_text": "return a + b",
                    },
                    rationale="Fix subtraction typo in add()",
                ),
                usage=TokenUsage(input_tokens=300, output_tokens=70, total_tokens=370, requests=1),
                model="test-mock-model",
            )
        return ModelDecision(
            action=Action(name="finish", arguments={"summary": "Fixed add() bug"}),
            usage=TokenUsage(input_tokens=200, output_tokens=30, total_tokens=230, requests=1),
            model="test-mock-model",
        )


def _parse_sse(raw_text: str) -> list[dict]:
    events = []
    current_id = None
    current_event = None
    for line in raw_text.splitlines():
        if line.startswith("id:"):
            current_id = int(line.split(":", 1)[1].strip())
        elif line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            payload = json.loads(line.split(":", 1)[1].strip())
            events.append({"id": current_id, "event": current_event, "data": payload})
    return events


def test_end_to_end_submit_idempotency_sse_replay_rollback_and_metrics(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'control_plane.db'}"
    repo = TaskRepository(db_url)
    coord = MemoryCoordination()
    metrics = ServerMetrics()
    cfg = ServerConfig(
        database_url=db_url,
        work_root=str(tmp_path / "work"),
        rate_limit_requests=20,
        rate_limit_window_seconds=60,
        worker_concurrency=2,
        sse_heartbeat_seconds=1.0,
        embedded_worker=True,
    )
    app = create_app(
        cfg,
        repository=repo,
        coordination=coord,
        provider_factory=lambda _task: DeterministicFixProvider(),
        metrics=metrics,
        start_embedded_worker=True,
    )

    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").json()["status"] == "ready"

        payload = {
            "repo_path": str(TOY_REPO),
            "task": "Fix add() in app.py",
            "execution_backend": "local",
            "max_steps": 6,
            "rollback_on_failure": True,
        }
        headers = {"Idempotency-Key": "idem-fix-1", "X-Tenant-Id": "team-alpha"}

        r1 = client.post("/api/v1/tasks", json=payload, headers=headers)
        assert r1.status_code == 202
        body1 = r1.json()
        assert body1["deduplicated"] is False
        task_id = body1["task"]["id"]

        # Duplicate request with same Idempotency-Key returns 200 and same task ID
        r2 = client.post("/api/v1/tasks", json=payload, headers=headers)
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["deduplicated"] is True
        assert body2["task"]["id"] == task_id

        # Poll until async worker finishes
        deadline = time.perf_counter() + 15.0
        final_task = None
        while time.perf_counter() < deadline:
            resp = client.get(f"/api/v1/tasks/{task_id}")
            assert resp.status_code == 200
            final_task = resp.json()
            if final_task["status"] == "success":
                break
            time.sleep(0.05)

        assert final_task is not None
        assert final_task["status"] == "success"
        assert final_task["changed_files"] == ["calculator.py"]
        assert final_task["usage"]["total_tokens"] == 600
        assert final_task["steps_completed"] == 2

        # SSE full replay from seq 0
        sse_full = client.get(f"/api/v1/tasks/{task_id}/events")
        assert sse_full.status_code == 200
        all_events = _parse_sse(sse_full.text)
        seqs = [e["id"] for e in all_events]
        assert seqs == list(range(1, len(all_events) + 1))  # strictly monotonic, zero gaps/dups
        assert all_events[0]["event"] == "task_queued"
        assert all_events[-1]["event"] == "task_completed"

        # SSE Last-Event-ID reconnect catch-up replays ONLY events strictly after seq=2
        sse_resume = client.get(
            f"/api/v1/tasks/{task_id}/events",
            headers={"Last-Event-ID": "2"},
        )
        assert sse_resume.status_code == 200
        resumed = _parse_sse(sse_resume.text)
        assert [e["id"] for e in resumed] == seqs[2:]

        # Conflict-safe workspace rollback via API
        rb = client.post(f"/api/v1/tasks/{task_id}/rollback")
        assert rb.status_code == 200
        assert rb.json()["rollback_performed"] is True
        assert rb.json()["rollback_files"] == ["calculator.py"]

        # Aggregated stats and Prometheus metrics
        stats = client.get("/api/v1/stats").json()
        assert stats["total_tasks"] == 1
        assert stats["pass_rate"] == 1.0
        assert stats["total_tokens"] == 600

        prom_text = client.get("/metrics").text
        assert "repofix_http_requests_total" in prom_text
        assert "repofix_tasks_completed_total" in prom_text
        assert "repofix_tokens_consumed_total" in prom_text


def test_rate_limiting_and_queued_cancellation(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'rl.db'}"
    repo = TaskRepository(db_url)
    coord = MemoryCoordination()
    cfg = ServerConfig(
        database_url=db_url,
        work_root=str(tmp_path / "work"),
        rate_limit_requests=2,
        rate_limit_window_seconds=60,
        embedded_worker=False,
    )
    app = create_app(cfg, repository=repo, coordination=coord, start_embedded_worker=False)

    with TestClient(app) as client:
        payload = {"repo_path": str(TOY_REPO), "task": "Fix bug"}
        r1 = client.post("/api/v1/tasks", json=payload, headers={"X-Tenant-Id": "t1"})
        r2 = client.post("/api/v1/tasks", json=payload, headers={"X-Tenant-Id": "t1"})
        r3 = client.post("/api/v1/tasks", json=payload, headers={"X-Tenant-Id": "t1"})

        assert r1.status_code == 202
        assert r2.status_code == 202
        assert r3.status_code == 429
        assert "Retry-After" in r3.headers

        # Cancel queued task cleanly
        task_id = r1.json()["task"]["id"]
        cancel_resp = client.post(f"/api/v1/tasks/{task_id}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "cancelled"


def test_worker_retry_then_dlq_on_persistent_provider_construction_failure(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'dlq.db'}"
    repo = TaskRepository(db_url)
    coord = MemoryCoordination()
    cfg = ServerConfig(
        database_url=db_url,
        work_root=str(tmp_path / "work"),
        worker_concurrency=1,
        embedded_worker=True,
    )

    def _broken_provider_factory(_task):
        raise RuntimeError("simulated transient provider bootstrap outage")

    app = create_app(
        cfg,
        repository=repo,
        coordination=coord,
        provider_factory=_broken_provider_factory,
        start_embedded_worker=True,
    )
    app.state.worker.retry_backoff_base_seconds = 0.05

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/tasks",
            json={"repo_path": str(TOY_REPO), "task": "Fix bug", "max_retries": 2},
        )
        assert resp.status_code == 202
        task_id = resp.json()["task"]["id"]

        deadline = time.perf_counter() + 10.0
        final = None
        while time.perf_counter() < deadline:
            final = client.get(f"/api/v1/tasks/{task_id}").json()
            if final["status"] == "error":
                break
            time.sleep(0.05)

        assert final is not None
        assert final["status"] == "error"
        assert final["attempt"] == 2
        assert coord.dlq_depth() == 1


def test_optimistic_cas_prevents_double_claim(tmp_path: Path):
    repo = TaskRepository(f"sqlite:///{tmp_path / 'cas.db'}")
    snap, created = repo.create_task_idempotent(
        tenant_id="default",
        repo_path=str(TOY_REPO),
        task_prompt="Fix bug",
    )
    assert created is True
    win1 = repo.claim_task_cas(task_id=snap.id, worker_id="w1")
    win2 = repo.claim_task_cas(task_id=snap.id, worker_id="w2")
    assert win1 is not None and win1.worker_id == "w1" and win1.version == 2
    assert win2 is None


def test_tenant_token_quota_lifecycle_and_dashboard(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'quota.db'}"
    repo = TaskRepository(db_url)
    coord = MemoryCoordination()
    cfg = ServerConfig(
        database_url=db_url,
        work_root=str(tmp_path / "work"),
        rate_limit_requests=50,
        rate_limit_window_seconds=60,
        tenant_token_quota=5000,
        tenant_token_quota_window_seconds=3600,
        default_token_reservation=3000,
        worker_concurrency=1,
        embedded_worker=True,
    )
    app = create_app(
        cfg,
        repository=repo,
        coordination=coord,
        provider_factory=lambda _task: DeterministicFixProvider(),
        start_embedded_worker=True,
    )

    with TestClient(app) as client:
        # Ops Dashboard served at GET /
        dash = client.get("/")
        assert dash.status_code == 200
        assert "RepoFix Control Plane" in dash.text
        assert "EventSource" in dash.text

        payload = {"repo_path": str(TOY_REPO), "task": "Fix add()", "max_steps": 6}
        headers = {"X-Tenant-Id": "quota-team", "Idempotency-Key": "q-1"}

        # First submission reserves 3000/5000
        r1 = client.post("/api/v1/tasks", json=payload, headers=headers)
        assert r1.status_code == 202
        task_id = r1.json()["task"]["id"]

        # Duplicate idempotent submission must NOT double-charge quota
        r_dup = client.post("/api/v1/tasks", json=payload, headers=headers)
        assert r_dup.status_code == 200 and r_dup.json()["deduplicated"] is True

        # Second distinct submission requesting 3000 more while first is pending/running exceeds 5000 cap
        # Wait for first task to complete so reconciliation refunds unused tokens (3000 -> 600 actual)
        deadline = time.perf_counter() + 15.0
        while time.perf_counter() < deadline:
            if client.get(f"/api/v1/tasks/{task_id}").json()["status"] == "success":
                break
            time.sleep(0.05)

        quota_after = client.get("/api/v1/tenants/quota-team/quota").json()
        assert quota_after["used_tokens"] == 600
        assert quota_after["remaining_tokens"] == 4400

        # Requesting 4500 tokens now exceeds remaining 4400 -> 429
        r_over = client.post(
            "/api/v1/tasks",
            json={"repo_path": str(TOY_REPO), "task": "Too large", "max_tokens": 4500},
            headers={"X-Tenant-Id": "quota-team"},
        )
        assert r_over.status_code == 429
        assert "token quota" in r_over.json()["detail"]


def test_concurrent_append_event_monotonic_without_collision(tmp_path: Path):
    import concurrent.futures

    repo = TaskRepository(f"sqlite:///{tmp_path / 'events.db'}")
    snap, _ = repo.create_task_idempotent(
        tenant_id="default",
        repo_path=str(TOY_REPO),
        task_prompt="Concurrent event test",
    )

    def _emit(i: int):
        return repo.append_event(snap.id, "step", {"i": i}).seq

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        seqs = list(pool.map(_emit, range(32)))

    assert sorted(seqs) == list(range(1, 33))
