"""Concurrent 5-Repository Control Plane End-to-End Walkthrough Demo (Zero API Cost).

Submits all 5 distinct buggy repositories from `evals/regression.json` concurrently into the
RepoFix v5.0 FastAPI Control Plane, executes them in parallel across isolated workspaces,
verifies independent pytest acceptance + changed-file oracle + lossless SSE `Last-Event-ID`
replay, and prints a clean summary table for interview walkthroughs.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from repofix.schemas import Action, ModelDecision, TokenUsage
from repofix.server.app import ServerConfig, create_app
from repofix.server.coordination import MemoryCoordination
from repofix.server.db import TaskRepository, TaskSnapshot

CASES: list[dict[str, Any]] = [
    {
        "id": "toy-add",
        "repo": PROJECT_ROOT / "examples" / "toy_repo",
        "task": "Fix the failing addition test in calculator.py",
        "expected": ["calculator.py"],
        "patch": {"path": "calculator.py", "old_text": "return a - b", "new_text": "return a + b"},
    },
    {
        "id": "username-normalization",
        "repo": PROJECT_ROOT / "examples" / "multi_file_repo",
        "task": "Fix username case normalization across modules",
        "expected": ["formatter.py"],
        "patch": {"path": "formatter.py", "old_text": "return name.strip()", "new_text": "return name.strip().lower()"},
    },
    {
        "id": "optional-config-override",
        "repo": PROJECT_ROOT / "examples" / "config_merge_repo",
        "task": "Preserve defaults when override value is None",
        "expected": ["config_loader.py"],
        "patch": {
            "path": "config_loader.py",
            "old_text": "return {**DEFAULT_CONFIG, **overrides}",
            "new_text": "return {**DEFAULT_CONFIG, **{k: v for k, v in overrides.items() if v is not None}}",
        },
    },
    {
        "id": "one-based-pagination",
        "repo": PROJECT_ROOT / "examples" / "pagination_repo",
        "task": "Fix one-based page offset calculation",
        "expected": ["pagination.py"],
        "patch": {"path": "pagination.py", "old_text": "start = page * page_size", "new_text": "start = (page - 1) * page_size"},
    },
    {
        "id": "exact-inventory-boundary",
        "repo": PROJECT_ROOT / "examples" / "inventory_repo",
        "task": "Fix exact stock boundary comparison in inventory/policy.py",
        "expected": ["inventory/policy.py"],
        "patch": {"path": "inventory/policy.py", "old_text": "return available > requested", "new_text": "return available >= requested"},
    },
]

PATCH_BY_REPO = {str(c["repo"].resolve()): c["patch"] for c in CASES}


class _ScriptedRepoProvider:
    def __init__(self, patch_args: dict[str, str]) -> None:
        self._patch = patch_args
        self._step = 0

    def next_action(self, _context: str) -> ModelDecision:
        self._step += 1
        if self._step == 1:
            return ModelDecision(
                action=Action(name="apply_patch", arguments=self._patch, rationale="Apply minimal fix"),
                usage=TokenUsage(input_tokens=480, output_tokens=72, total_tokens=552, requests=1),
                model="multirepo-walkthrough",
            )
        return ModelDecision(
            action=Action(name="finish", arguments={"summary": f"Patched {self._patch['path']}"}),
            usage=TokenUsage(input_tokens=320, output_tokens=36, total_tokens=356, requests=1),
            model="multirepo-walkthrough",
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run concurrent 5-repo Control Plane walkthrough demo")
    parser.add_argument("--backend", choices=("local", "docker"), default="local")
    parser.add_argument("--concurrency", type=int, default=3)
    args = parser.parse_args()

    def _provider_factory(task: TaskSnapshot):
        patch = PATCH_BY_REPO[str(Path(task.repo_path).resolve())]
        return _ScriptedRepoProvider(patch)

    with tempfile.TemporaryDirectory(prefix="repofix-multirepo-") as tmp:
        tmp_path = Path(tmp)
        cfg = ServerConfig(
            database_url=f"sqlite:///{tmp_path / 'demo.db'}",
            work_root=str(tmp_path / "work"),
            rate_limit_requests=100,
            tenant_token_quota=100_000,
            default_token_reservation=2000,
            worker_concurrency=args.concurrency,
            embedded_worker=True,
        )
        app = create_app(
            cfg,
            repository=TaskRepository(cfg.database_url),
            coordination=MemoryCoordination(),
            provider_factory=_provider_factory,
            start_embedded_worker=True,
        )
        with TestClient(app) as client:
            submitted = []
            for case in CASES:
                r = client.post(
                    "/api/v1/tasks",
                    json={
                        "repo_path": str(case["repo"]),
                        "task": case["task"],
                        "execution_backend": args.backend,
                        "max_steps": 6,
                    },
                    headers={"Idempotency-Key": f"demo-{case['id']}", "X-Tenant-Id": "demo-team"},
                )
                assert r.status_code == 202, r.text
                submitted.append((case, r.json()["task"]["id"]))

            rows = []
            deadline = time.perf_counter() + 45.0
            for case, tid in submitted:
                snap = None
                while time.perf_counter() < deadline:
                    snap = client.get(f"/api/v1/tasks/{tid}").json()
                    if snap["status"] in {"success", "verification_failed", "error", "preflight_failed"}:
                        break
                    time.sleep(0.05)
                sse = client.get(f"/api/v1/tasks/{tid}/events", headers={"Last-Event-ID": "1"})
                replayed_count = sse.text.count("event: ")
                rows.append(
                    {
                        "case": case["id"],
                        "task_id": tid,
                        "status": snap["status"],
                        "changed_files": snap["changed_files"],
                        "oracle_match": snap["changed_files"] == case["expected"],
                        "tokens": snap["usage"]["total_tokens"],
                        "sse_events_after_1": replayed_count,
                    }
                )

            quota = client.get("/api/v1/tenants/demo-team/quota").json()
            stats = client.get("/api/v1/stats").json()

    print(json.dumps({"backend": args.backend, "results": rows, "stats": stats, "quota_after_reconcile": quota}, indent=2, ensure_ascii=False))
    return 0 if all(r["status"] == "success" and r["oracle_match"] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
