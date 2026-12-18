"""Phase 1 benchmark controls, independent of the Work4Me daemon."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks" / "order-retry"


def test_order_reference_applies_to_baseline(tmp_path):
    import shutil

    app = tmp_path / "app"
    shutil.copytree(BENCHMARK / "app", app, ignore=shutil.ignore_patterns("node_modules", ".git"))
    subprocess.run(["git", "apply", "--check", BENCHMARK / "reference.patch"], cwd=app, check=True)
    assert not (app / "verify.mjs").exists()
    assert not (app / "reference.patch").exists()


@pytest.mark.skipif(os.getenv("WORK4ME_DOCKER_TEST") != "1", reason="requires Docker, Node 22 and PostgreSQL 16 images")
def test_order_retry_controls():
    result = subprocess.run([sys.executable, BENCHMARK / "run.py"], text=True, stdout=subprocess.PIPE, check=True)
    versions, baseline, first, second = map(json.loads, result.stdout.splitlines())
    assert versions["baselineTree"] == "aac92f1d6e337d0737e1217b7d004c69aad39e0b"
    assert baseline["failed"] == "AC-2"
    assert baseline["actual"]["status"] == 201
    assert len(baseline["actual"]["rows"]) == 2
    for run in (baseline, first, second):
        assert run["unit"] == run["integration"] == run["cleanup"] == "passed"
    assert first["passed"] == second["passed"] == [f"AC-{i}" for i in range(1, 7)]
    assert first["original"]["requestId"] != second["original"]["requestId"]
