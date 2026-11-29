"""SWE-bench Lite / Verified adapter for RepoFix-Harness.

Inspired by `mini-swe-agent` & `SWE-bench`:
1. `build-manifest`: Converts a local SWE-bench JSONL file (e.g., 30-50 instances sampled
   from SWE-bench Lite / Verified) and checked-out repo directories into a frozen
   RepoFix `EvaluationSuite` JSON manifest with strict changed-file oracles extracted
   from gold patches.
2. `export-predictions`: Converts a RepoFix `report.json` (plus run workspaces) into
   official SWE-bench `predictions.jsonl` format (`instance_id`, `model_name_or_path`,
   `model_patch`) for evaluation with the official SWE-bench harness.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
from pathlib import Path
from typing import Any


DIFF_FILE_RE = re.compile(r"^\+\+\+\s+b/(.+)$", re.MULTILINE)


def extract_changed_files_from_patch(patch_text: str) -> list[str]:
    """Extract normalized relative file paths modified by a unified diff."""
    files: list[str] = []
    for match in DIFF_FILE_RE.finditer(patch_text or ""):
        rel = match.group(1).strip()
        if rel and rel != "/dev/null" and rel not in files:
            files.append(rel)
    return files


def extract_pytest_targets(record: dict[str, Any]) -> str:
    """Derive focused pytest command from SWE-bench `FAIL_TO_PASS` / `test_patch` metadata."""
    test_patch = str(record.get("test_patch") or "")
    test_files = [
        path for path in extract_changed_files_from_patch(test_patch) if path.endswith(".py")
    ]
    if test_files:
        return "pytest -q " + " ".join(test_files[:4])
    return "pytest -q"


def sanitize_task_id(instance_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", instance_id)


def build_swebench_manifest(
    *,
    dataset_jsonl: Path,
    repos_root: Path,
    output_manifest: Path,
    suite_name: str = "swebench-subset",
    limit: int = 50,
    execution_backend: str = "docker-pool",
    docker_image: str = "repofix-pytest:latest",
    max_steps: int = 16,
    max_requests: int = 16,
    max_tokens: int = 60000,
    variant: str = "harness-v5",
) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for line in dataset_jsonl.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        records.append(json.loads(line))
        if len(records) >= limit:
            break

    manifest_dir = output_manifest.resolve().parent
    tasks: list[dict[str, Any]] = []
    for rec in records:
        instance_id = str(rec["instance_id"])
        task_id = sanitize_task_id(instance_id)
        repo_dir = (repos_root / task_id).resolve()
        try:
            rel_repo = repo_dir.relative_to(manifest_dir).as_posix()
        except ValueError:
            rel_repo = str(repo_dir)

        problem = str(rec.get("problem_statement") or "").strip()
        prompt = (
            f"Resolve SWE-bench instance {instance_id}.\n\n"
            f"Problem Statement:\n{problem[:3500]}\n\n"
            "Locate the root cause, apply a minimal patch, and ensure the test suite passes."
        )
        expected_files = extract_changed_files_from_patch(str(rec.get("patch") or ""))
        test_cmd = extract_pytest_targets(rec)
        tasks.append(
            {
                "id": task_id,
                "case": task_id,
                "repo": rel_repo,
                "task": prompt,
                "test_command": test_cmd,
                "final_test_command": test_cmd,
                "execution_backend": execution_backend,
                "docker_image": docker_image,
                "max_steps": max_steps,
                "max_requests": max_requests,
                "max_tokens": max_tokens,
                "rollback_on_failure": True,
                "seed_failure_context": True,
                "verify_after_patch": True,
                "expected_changed_files": expected_files,
                "variant": variant,
                "tags": ["swebench", str(rec.get("repo", "unknown")).replace("/", "_")],
            }
        )

    manifest = {
        "name": suite_name,
        "baseline_variant": variant,
        "tasks": tasks,
    }
    output_manifest.parent.mkdir(parents=True, exist_ok=True)
    output_manifest.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def _git_diff_for_workspace(workspace_dir: Path) -> str:
    if not (workspace_dir / ".git").exists():
        return ""
    result = subprocess.run(
        ["git", "diff", "--no-color"],
        cwd=workspace_dir,
        text=True,
        capture_output=True,
        timeout=15,
    )
    return result.stdout if result.returncode == 0 else ""


def _reconstruct_patch_from_trace(source_dir: Path, trace_path: Path) -> str:
    """Replay successful `apply_patch` actions from `trace.json` onto `source_dir` in memory."""
    if not trace_path.is_file():
        return ""
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    if (trace.get("evaluation") or {}).get("rollback_performed"):
        return ""
    file_states: dict[str, str] = {}
    originals: dict[str, str] = {}
    for entry in trace.get("history", []):
        action = entry.get("action") or {}
        obs = entry.get("observation") or {}
        if action.get("name") != "apply_patch" or not obs.get("success"):
            continue
        args = action.get("arguments") or {}
        rel = str(args.get("path") or "").lstrip("./")
        if not rel:
            continue
        if rel not in file_states:
            src_file = source_dir / rel
            orig = src_file.read_text(encoding="utf-8", errors="replace") if src_file.is_file() else ""
            originals[rel] = orig
            file_states[rel] = orig
        if "content" in args and args["content"] is not None:
            file_states[rel] = str(args["content"])
        elif "old_text" in args and "new_text" in args:
            old_t = str(args["old_text"])
            new_t = str(args["new_text"])
            if old_t in file_states[rel]:
                file_states[rel] = file_states[rel].replace(old_t, new_t, 1)

    chunks: list[str] = []
    for rel, modified in file_states.items():
        orig = originals.get(rel, "")
        if orig == modified:
            continue
        diff = list(
            difflib.unified_diff(
                orig.splitlines(keepends=True),
                modified.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )
        if diff:
            chunks.append(f"diff --git a/{rel} b/{rel}\n" + "".join(diff))
    return "".join(chunks)


def export_swebench_predictions(
    *,
    report_json: Path,
    output_jsonl: Path,
    model_name: str = "repofix-harness-v5",
    variant: str | None = None,
) -> list[dict[str, str]]:
    report = json.loads(report_json.read_text(encoding="utf-8"))
    predictions: list[dict[str, str]] = []
    for item in report.get("tasks", []):
        if variant is not None and item.get("variant") != variant:
            continue
        instance_id = str(item.get("case") or item.get("id") or "")
        if not instance_id:
            continue
        patch = str(item.get("model_patch") or "")
        if not patch:
            workspace = item.get("workspace_path") or item.get("repo")
            if workspace and Path(workspace).is_dir():
                patch = _git_diff_for_workspace(Path(workspace))
        if not patch and item.get("source_repo"):
            trace_path = report_json.parent / "runs" / str(item.get("id") or "") / "trace.json"
            src_path = Path(str(item["source_repo"]))
            if src_path.is_dir() and trace_path.is_file():
                patch = _reconstruct_patch_from_trace(src_path, trace_path)
        predictions.append(
            {
                "instance_id": instance_id,
                "model_name_or_path": item.get("model") or model_name,
                "model_patch": patch,
            }
        )

    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with output_jsonl.open("w", encoding="utf-8") as fh:
        for pred in predictions:
            fh.write(json.dumps(pred, ensure_ascii=False) + "\n")
    return predictions


def prepare_swebench_repos(
    *,
    dataset_jsonl: Path,
    repos_root: Path,
    cache_root: Path,
    limit: int = 30,
    github_base: str = "https://github.com",
) -> list[str]:
    """Clone/cache upstream repos, checkout `base_commit`, and apply `test_patch` per instance."""
    repos_root.mkdir(parents=True, exist_ok=True)
    cache_root.mkdir(parents=True, exist_ok=True)
    prepared: list[str] = []

    for line in dataset_jsonl.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        instance_id = str(rec["instance_id"])
        repo_slug = str(rec["repo"])
        base_commit = str(rec["base_commit"])
        test_patch = str(rec.get("test_patch") or "")
        task_id = sanitize_task_id(instance_id)

        mirror_dir = cache_root / f"{repo_slug.replace('/', '__')}.git"
        if not mirror_dir.exists():
            subprocess.run(
                ["git", "clone", "--mirror", f"{github_base}/{repo_slug}.git", str(mirror_dir)],
                check=True,
                timeout=300,
            )

        target_dir = repos_root / task_id
        if not target_dir.exists():
            subprocess.run(["git", "clone", str(mirror_dir), str(target_dir)], check=True, timeout=180)
            subprocess.run(["git", "checkout", "--force", base_commit], cwd=target_dir, check=True, timeout=60)
            if test_patch.strip():
                subprocess.run(
                    ["git", "apply", "--whitespace=nowarn", "-"],
                    cwd=target_dir,
                    input=test_patch,
                    text=True,
                    check=True,
                    timeout=60,
                )
        prepared.append(task_id)
        if len(prepared) >= limit:
            break
    return prepared


def main() -> int:
    parser = argparse.ArgumentParser(description="SWE-bench repo prep, manifest builder, and prediction exporter")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare-repos", help="Checkout SWE-bench base commits and apply test patches")
    p_prep.add_argument("--dataset", required=True, type=Path)
    p_prep.add_argument("--repos-root", required=True, type=Path)
    p_prep.add_argument("--cache-root", default=Path(".swebench_git_cache"), type=Path)
    p_prep.add_argument("--limit", type=int, default=30)
    p_prep.add_argument("--github-base", default="https://github.com")

    p_build = sub.add_parser("build-manifest", help="Convert SWE-bench JSONL to RepoFix suite manifest")
    p_build.add_argument("--dataset", required=True, type=Path)
    p_build.add_argument("--repos-root", required=True, type=Path)
    p_build.add_argument("--output", required=True, type=Path)
    p_build.add_argument("--suite-name", default="swebench-lite-subset")
    p_build.add_argument("--limit", type=int, default=50)
    p_build.add_argument("--execution-backend", default="docker-pool")
    p_build.add_argument("--docker-image", default="repofix-pytest:latest")
    p_build.add_argument("--max-steps", type=int, default=16)
    p_build.add_argument("--max-requests", type=int, default=16)
    p_build.add_argument("--max-tokens", type=int, default=60000)

    p_export = sub.add_parser("export-predictions", help="Export RepoFix report.json to predictions.jsonl")
    p_export.add_argument("--report", required=True, type=Path)
    p_export.add_argument("--output", required=True, type=Path)
    p_export.add_argument("--model-name", default="repofix-harness-v5")
    p_export.add_argument("--variant", default=None)

    args = parser.parse_args()
    if args.cmd == "prepare-repos":
        ids = prepare_swebench_repos(
            dataset_jsonl=args.dataset,
            repos_root=args.repos_root,
            cache_root=args.cache_root,
            limit=args.limit,
            github_base=args.github_base,
        )
        print(f"Prepared {len(ids)} SWE-bench workspaces under {args.repos_root}")
        return 0
    if args.cmd == "build-manifest":
        manifest = build_swebench_manifest(
            dataset_jsonl=args.dataset,
            repos_root=args.repos_root,
            output_manifest=args.output,
            suite_name=args.suite_name,
            limit=args.limit,
            execution_backend=args.execution_backend,
            docker_image=args.docker_image,
            max_steps=args.max_steps,
            max_requests=args.max_requests,
            max_tokens=args.max_tokens,
        )
        print(f"Wrote {len(manifest['tasks'])} tasks to {args.output}")
        return 0

    preds = export_swebench_predictions(
        report_json=args.report,
        output_jsonl=args.output,
        model_name=args.model_name,
        variant=args.variant,
    )
    print(f"Exported {len(preds)} SWE-bench predictions to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
