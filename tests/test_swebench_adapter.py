"""Tests for SWE-bench Lite / Verified adapter."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from swebench_adapter import (
    build_swebench_manifest,
    export_swebench_predictions,
    extract_changed_files_from_patch,
)


SAMPLE_PATCH = """diff --git a/pkg/core.py b/pkg/core.py
--- a/pkg/core.py
+++ b/pkg/core.py
@@ -1,2 +1,2 @@
-return a - b
+return a + b
"""

SAMPLE_TEST_PATCH = """diff --git a/tests/test_core.py b/tests/test_core.py
--- a/tests/test_core.py
+++ b/tests/test_core.py
@@ -1,1 +1,2 @@
+def test_add(): assert True
"""


def test_build_swebench_manifest_and_export_predictions(tmp_path: Path):
    dataset = tmp_path / "swebench_sample.jsonl"
    record = {
        "instance_id": "pydata__xarray-4094",
        "repo": "pydata/xarray",
        "problem_statement": "Fix unstack error for single-dim variables.",
        "patch": SAMPLE_PATCH,
        "test_patch": SAMPLE_TEST_PATCH,
    }
    dataset.write_text(json.dumps(record) + "\n", encoding="utf-8")

    repos_root = tmp_path / "repos"
    (repos_root / "pydata__xarray-4094").mkdir(parents=True)
    out_manifest = tmp_path / "evals" / "swebench_30.json"

    manifest = build_swebench_manifest(
        dataset_jsonl=dataset,
        repos_root=repos_root,
        output_manifest=out_manifest,
        limit=10,
    )
    assert len(manifest["tasks"]) == 1
    task = manifest["tasks"][0]
    assert task["id"] == "pydata__xarray-4094"
    assert task["expected_changed_files"] == ["pkg/core.py"]
    assert task["test_command"] == "pytest -q tests/test_core.py"
    assert task["execution_backend"] == "docker-pool"

    report_path = tmp_path / "report.json"
    report_path.write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "id": "pydata__xarray-4094",
                        "case": "pydata__xarray-4094",
                        "model": "deepseek-chat",
                        "model_patch": SAMPLE_PATCH,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    preds_path = tmp_path / "predictions.jsonl"
    preds = export_swebench_predictions(report_json=report_path, output_jsonl=preds_path)
    assert len(preds) == 1
    assert preds[0]["instance_id"] == "pydata__xarray-4094"
    assert "return a + b" in preds[0]["model_patch"]
    assert extract_changed_files_from_patch(SAMPLE_PATCH) == ["pkg/core.py"]
