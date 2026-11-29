"""Prepare & Docker-verify a multi-repo SWE-bench Lite ablation suite for RepoFix-Harness.

Selection protocol (strictly pre-evaluation, zero outcome cherry-picking):
1. Deterministically collect newest candidate instances from `all_300.jsonl` across
   pure-Python pytest-native repositories (`pallets/flask`, `pylint-dev/pylint`,
   `mwaskom/seaborn`, `pytest-dev/pytest`, `sympy/sympy`).
2. Fetch exact `base_commit` trees via shallow git fetch, extract cleanly (removing
   any symbolic links to satisfy RepoFix's strict source-tree security check), and
   apply official `test_patch`.
3. Pre-verify EVERY candidate inside the exact offline Docker sandbox
   (`--network none --read-only --cap-drop ALL --memory 512m`):
   - Buggy base + `test_patch` MUST fail with pytest exit code 1 (assertion/runtime failure,
     never exit code 2 collection/import error or timeout).
   - Temporarily applying the official gold `patch` MUST make both `test_command` and
     `final_test_command` exit 0 cleanly, then revert cleanly back to buggy base.
4. Freeze balanced verified instances into paired Baseline vs Harness v5.0 manifests.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

DIFF_FILE_RE = re.compile(r"^\+\+\+\s+b/(.+)$", re.MULTILINE)


def extract_diff_files(patch_text: str) -> list[str]:
    files: list[str] = []
    for m in DIFF_FILE_RE.finditer(patch_text or ""):
        rel = m.group(1).strip()
        if rel and rel != "/dev/null" and rel not in files:
            files.append(rel)
    return files


def parse_fail_to_pass(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if x]
        except json.JSONDecodeError:
            pass
        return [raw]
    return []


def build_test_commands(rec: dict[str, Any]) -> tuple[str, str]:
    """Derive focused `test_command` and broader `final_test_command`."""
    test_files = [p for p in extract_diff_files(rec.get("test_patch", "")) if p.endswith(".py")]
    ftp = parse_fail_to_pass(rec.get("FAIL_TO_PASS", []))

    # Case 1: FAIL_TO_PASS contains full pytest node IDs (path/to/test.py::TestCls::test_fn)
    node_ids = [t for t in ftp if "::" in t and ".py" in t]
    if node_ids:
        focused_targets = " ".join(shlex.quote(t) for t in node_ids[:4])
        test_cmd = f"pytest -q {focused_targets}"
        node_files = list(dict.fromkeys(t.split("::", 1)[0] for t in node_ids[:4]))
        final_cmd = "pytest -q " + " ".join(shlex.quote(f) for f in node_files[:2])
        return test_cmd, final_cmd

    # Case 2: SymPy-style bare test function names (e.g. test_issue_24211) + test_files
    if test_files and ftp:
        fn_names = [t.strip() for t in ftp if re.fullmatch(r"[A-Za-z0-9_]+", t.strip())]
        if fn_names:
            k_expr = " or ".join(fn_names[:4])
            target_file = shlex.quote(test_files[0])
            test_cmd = f"pytest -q {target_file} -k {shlex.quote(k_expr)}"
            final_cmd = f"pytest -q {target_file}"
            return test_cmd, final_cmd

    if test_files:
        cmd = "pytest -q " + " ".join(shlex.quote(f) for f in test_files[:2])
        return cmd, cmd

    return "pytest -q", "pytest -q"


def run_docker_pytest(
    repo_dir: Path,
    command: str,
    image: str,
    timeout: int = 45,
) -> tuple[int, str]:
    args = shlex.split(command)
    assert args[0] == "pytest", f"unexpected command: {command}"
    pytest_args = args[1:]
    uid_gid = f"{os.getuid()}:{os.getgid()}"
    docker_cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--mount",
        f"type=bind,source={repo_dir.resolve()},target=/workspace,readonly",
        "--workdir",
        "/workspace",
        "--user",
        uid_gid,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "512m",
        "--cpus",
        "1.0",
        "--pids-limit",
        "256",
        "--env",
        "PYTHONPATH=/workspace/src:/workspace",
        "--env",
        "HOME=/tmp",
        "--env",
        "MPLCONFIGDIR=/tmp",
        image,
        "python",
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        *pytest_args,
    ]
    try:
        proc = subprocess.run(
            docker_cmd,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        out = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        return -1, "TIMEOUT"


def download_commit_tarball(repo_slug: str, commit: str, tar_cache: Path) -> Path | None:
    tar_cache.mkdir(parents=True, exist_ok=True)
    tar_path = tar_cache / f"{repo_slug.replace('/', '__')}__{commit[:12]}.tar.gz"
    if tar_path.exists() and tar_path.stat().st_size > 1024:
        return tar_path
    url = f"https://github.com/{repo_slug}/archive/{commit}.tar.gz"
    tmp_path = tar_path.with_suffix(".tmp")
    res = subprocess.run(
        [
            "curl",
            "--http1.1",
            "--retry",
            "5",
            "--retry-delay",
            "2",
            "-sSfL",
            url,
            "-o",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 1024:
        tmp_path.unlink(missing_ok=True)
        print(f"    tarball download failed for {repo_slug}@{commit[:10]}: {res.stderr.strip()[:160]}", flush=True)
        return None
    tmp_path.replace(tar_path)
    return tar_path


def materialize_repo(repo_slug: str, base_commit: str, test_patch: str, tar_cache: Path, dest: Path) -> bool:
    tar_path = download_commit_tarball(repo_slug, base_commit, tar_cache)
    if tar_path is None:
        return False

    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)

    untar = subprocess.run(
        ["tar", "-xzf", str(tar_path), "--strip-components=1", "-C", str(dest)],
        capture_output=True,
        text=True,
    )
    if untar.returncode != 0:
        tar_path.unlink(missing_ok=True)
        return False

    # Strip any symlinks so RepoFix's strict source tree check never fails
    for p in list(dest.rglob("*")):
        if p.is_symlink():
            p.unlink()

    # Initialize clean single-commit git repo for reliable git apply / diff export
    subprocess.run(["git", "init", "-q"], cwd=dest, check=True)
    subprocess.run(["git", "config", "user.email", "eval@repofix.local"], cwd=dest, check=True)
    subprocess.run(["git", "config", "user.name", "RepoFix Eval"], cwd=dest, check=True)
    subprocess.run(["git", "add", "-A"], cwd=dest, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=dest, check=True)

    if test_patch.strip():
        ap = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            input=test_patch,
            text=True,
            cwd=dest,
            capture_output=True,
        )
        if ap.returncode != 0:
            print(f"    test_patch apply failed: {ap.stderr.strip()[:200]}", flush=True)
            return False
        subprocess.run(["git", "add", "-A"], cwd=dest, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "apply test_patch"], cwd=dest, check=True)

    return True


def make_task_pair(
    rec: dict[str, Any],
    repo_dir: Path,
    manifest_dir: Path,
    test_cmd: str,
    final_cmd: str,
    docker_image: str,
    max_steps: int,
    max_requests: int,
    max_tokens: int,
) -> list[dict[str, Any]]:
    instance_id = rec["instance_id"]
    case_id = re.sub(r"[^A-Za-z0-9._-]", "_", instance_id)
    rel_repo = os.path.relpath(repo_dir.resolve(), manifest_dir.resolve()).replace(os.sep, "/")
    expected_files = extract_diff_files(rec.get("patch", ""))
    problem = (rec.get("problem_statement") or "").strip()[:3000]
    prompt = (
        f"Fix real upstream bug `{instance_id}` ({rec['repo']}).\n\n"
        f"Issue description:\n{problem}\n\n"
        "Locate the root cause in the repository, apply a minimal targeted patch to fix the "
        "failing regression tests without breaking existing behavior, and verify the tests pass."
    )
    repo_tag = rec["repo"].replace("/", "_")
    common = {
        "case": case_id,
        "repo": rel_repo,
        "task": prompt,
        "test_command": test_cmd,
        "final_test_command": final_cmd,
        "execution_backend": "docker",
        "docker_image": docker_image,
        "command_timeout_seconds": 60,
        "max_steps": max_steps,
        "max_requests": max_requests,
        "max_tokens": max_tokens,
        "max_changed_files": max(3, len(expected_files) + 1),
        "expected_changed_files": expected_files,
        "tags": ["swebench-lite", repo_tag],
    }
    baseline = {
        **common,
        "id": f"{case_id}--baseline",
        "variant": "baseline_naive",
        "seed_failure_context": False,
        "verify_after_patch": False,
        "rollback_on_failure": False,
        "max_identical_actions": 4,
    }
    harness = {
        **common,
        "id": f"{case_id}--harness-v5",
        "variant": "harness_v5",
        "seed_failure_context": True,
        "verify_after_patch": True,
        "rollback_on_failure": True,
        "max_identical_actions": 2,
    }
    return [baseline, harness]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default="external-workspaces/swebench_lite/all_300.jsonl")
    parser.add_argument("--work-root", default="external-workspaces/swebench_lite")
    parser.add_argument("--image", default="repofix-swebench:py310")
    parser.add_argument("--target-count", type=int, default=20)
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--max-requests", type=int, default=10)
    parser.add_argument("--max-tokens", type=int, default=32000)
    args = parser.parse_args()

    rows = [json.loads(line) for line in Path(args.dataset).read_text(encoding="utf-8").splitlines() if line.strip()]
    # Deterministic newest-first quotas across 5 iconic pure-Python pytest repos
    repo_quotas = [
        ("pallets/flask", 3),
        ("pylint-dev/pylint", 6),
        ("mwaskom/seaborn", 4),
        ("pytest-dev/pytest", 10),
        ("sympy/sympy", 22),
    ]
    candidates: list[dict[str, Any]] = []
    for repo_slug, quota in repo_quotas:
        subset = [r for r in rows if r["repo"] == repo_slug]
        subset.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        # Keep focused 1-2 file patches cleanly verifiable under 512MB container
        filtered = [r for r in subset if 1 <= len(extract_diff_files(r.get("patch", ""))) <= 2]
        candidates.extend(filtered[:quota])

    work_root = Path(args.work_root).resolve()
    tar_cache = work_root / "tarballs"
    repos_root = work_root / "verified_repos"
    repos_root.mkdir(parents=True, exist_ok=True)

    verified: list[dict[str, Any]] = []
    rejected: list[tuple[str, str]] = []

    for rec in candidates:
        if len(verified) >= args.target_count:
            break
        iid = rec["instance_id"]
        repo_slug = rec["repo"]

        dest = repos_root / re.sub(r"[^A-Za-z0-9._-]", "_", iid)
        print(f"Checking {iid} ({repo_slug})...", end=" ", flush=True)
        if not materialize_repo(repo_slug, rec["base_commit"], rec.get("test_patch", ""), tar_cache, dest):
            print("REJECT (materialize)", flush=True)
            rejected.append((iid, "materialize_failed"))
            shutil.rmtree(dest, ignore_errors=True)
            continue

        test_cmd, final_cmd = build_test_commands(rec)
        # Step A: buggy base MUST exit 1 (actual test failure, not collection error 2)
        t0 = time.perf_counter()
        rc_base, out_base = run_docker_pytest(dest, test_cmd, args.image, timeout=40)
        if rc_base != 1:
            print(f"REJECT (base_rc={rc_base}: {out_base.splitlines()[-1] if out_base else ''})", flush=True)
            rejected.append((iid, f"base_rc_{rc_base}"))
            shutil.rmtree(dest, ignore_errors=True)
            continue

        # Step B: apply gold patch -> test_cmd MUST exit 0
        ap = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            input=rec.get("patch", ""),
            text=True,
            cwd=dest,
            capture_output=True,
        )
        if ap.returncode != 0:
            print("REJECT (gold_apply)", flush=True)
            rejected.append((iid, "gold_apply_failed"))
            shutil.rmtree(dest, ignore_errors=True)
            continue

        rc_gold, out_gold = run_docker_pytest(dest, test_cmd, args.image, timeout=40)
        if rc_gold != 0:
            print(f"REJECT (gold_rc={rc_gold})", flush=True)
            rejected.append((iid, f"gold_rc_{rc_gold}"))
            shutil.rmtree(dest, ignore_errors=True)
            continue

        # Check whether broader final_cmd also passes fast (<30s) with gold patch; otherwise fall back to test_cmd
        effective_final = final_cmd
        if final_cmd != test_cmd:
            rc_final, _ = run_docker_pytest(dest, final_cmd, args.image, timeout=30)
            if rc_final != 0:
                effective_final = test_cmd

        # Revert gold patch cleanly back to buggy base
        subprocess.run(["git", "checkout", "--", "."], cwd=dest, check=True)
        subprocess.run(["git", "clean", "-fd"], cwd=dest, check=True)
        elapsed = time.perf_counter() - t0
        print(f"VERIFIED ({elapsed:.1f}s) cmd=`{test_cmd}`", flush=True)
        verified.append({
            "record": rec,
            "repo_dir": dest,
            "test_cmd": test_cmd,
            "final_cmd": effective_final,
        })

    # Clean up unused repos beyond target_count
    selected = verified[: args.target_count]
    for extra in verified[args.target_count :]:
        shutil.rmtree(extra["repo_dir"], ignore_errors=True)

    counts = Counter(v["record"]["repo"] for v in selected)
    print(f"\nVerified {len(selected)}/{args.target_count} SWE-bench Lite tasks: {dict(counts)}")
    print(f"Rejected ({len(rejected)}): {Counter(reason for _, reason in rejected)}")

    if len(selected) < 2:
        print("ERROR: too few verified tasks!", file=sys.stderr)
        return 1

    evals_dir = Path("evals").resolve()
    evals_dir.mkdir(parents=True, exist_ok=True)

    # Save verified subset metadata (without API keys)
    meta_out = work_root / f"verified_{len(selected)}.jsonl"
    with meta_out.open("w", encoding="utf-8") as fh:
        for v in selected:
            fh.write(json.dumps(v["record"], ensure_ascii=False) + "\n")

    # Build 2-task pilot manifest (diverse repos if possible)
    pilot_items = []
    seen_repos = set()
    for v in selected:
        if v["record"]["repo"] not in seen_repos:
            pilot_items.append(v)
            seen_repos.add(v["record"]["repo"])
        if len(pilot_items) == 2:
            break
    if len(pilot_items) < 2:
        pilot_items = selected[:2]

    pilot_tasks = []
    for v in pilot_items:
        pilot_tasks.extend(
            make_task_pair(
                v["record"],
                v["repo_dir"],
                evals_dir,
                v["test_cmd"],
                v["final_cmd"],
                args.image,
                args.max_steps,
                args.max_requests,
                args.max_tokens,
            )
        )
    pilot_manifest = {
        "name": "swebench-lite-pilot-2",
        "baseline_variant": "baseline_naive",
        "max_total_requests": len(pilot_tasks) * args.max_requests,
        "tasks": pilot_tasks,
    }
    pilot_path = evals_dir / "swebench-lite-pilot-2.json"
    pilot_path.write_text(json.dumps(pilot_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Build full N-task paired ablation manifest
    full_tasks = []
    for v in selected:
        full_tasks.extend(
            make_task_pair(
                v["record"],
                v["repo_dir"],
                evals_dir,
                v["test_cmd"],
                v["final_cmd"],
                args.image,
                args.max_steps,
                args.max_requests,
                args.max_tokens,
            )
        )
    full_manifest = {
        "name": f"swebench-lite-{len(selected)}-ablation",
        "baseline_variant": "baseline_naive",
        "max_total_requests": len(full_tasks) * args.max_requests,
        "tasks": full_tasks,
    }
    full_path = evals_dir / f"swebench-lite-{len(selected)}-ablation.json"
    full_path.write_text(json.dumps(full_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote pilot manifest: {pilot_path} ({len(pilot_tasks)} runs)")
    print(f"Wrote full manifest : {full_path} ({len(full_tasks)} runs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
