"""Phase 5 acceptance through real daemon and ACP subprocesses."""

import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from conftest import follow, git, submit_request
from work4me.config import load_settings

BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks" / "order-retry"
PLAN = """# Idempotent order creation
Inspect the handler and schema, implement durable retry behavior and add regression tests.
Keep the npm scripts and the API contract. Work4Me runs the tests with a fresh PostgreSQL
database, DATABASE_URL for the API and BASE_URL for the HTTP client."""
SPEC = """# Prevent duplicate orders
AC-1 POST /orders with a new requestId and sku returns 201 and the generated order.
AC-2 An identical retry returns 200 and the original order, leaving exactly one row.
AC-3 Reusing requestId with another sku returns 409 and preserves the original.
AC-4 A fresh requestId with the same sku creates a distinct order. Preserve the seed.
AC-5 Ten concurrent identical submissions return one 201 and nine 200s with one ID and one row.
AC-6 After restarting the API against the same database, a retry returns 200 and the original ID."""


@pytest.fixture
def orders(repo):
    git("rm", "-q", "README.md", cwd=repo.path)
    shutil.copytree(BENCHMARK / "app", repo.path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("node_modules"))
    git("add", "-A", cwd=repo.path)
    git("commit", "-qm", "order benchmark baseline", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    assert git("rev-parse", "HEAD^{tree}", cwd=repo.path) == "aac92f1d6e337d0737e1217b7d004c69aad39e0b"
    return repo


def submit_and_reconnect(orders, acp_clients, env, timeout):
    request = submit_request(orders, "orders-1", testProfile="node-postgres", testEnvRef=None,
                             unit=["npm", "test"], integration=["npm", "run", "test:integration"],
                             planMd=PLAN, specMd=SPEC)
    first = acp_clients(env)
    ack = first.call(first.new_session(), request)
    assert ack["type"] == "ack", ack
    first.kill()
    second = acp_clients(env)
    session = second.new_session()
    replay = second.call(session, request)
    assert replay["duplicate"] and replay["jobId"] == ack["jobId"]
    payloads, stop = second.prompt(session, follow(ack["jobId"], ack["cursor"]), timeout=timeout)
    assert stop == "end_turn"
    return payloads[-1]


def check_delivery(repo, env, job):
    assert job["state"] == "complete", job.get("error")
    result = job["result"]
    assert result["testProfile"] == "node-postgres"
    head = git("rev-parse", result["branch"], cwd=repo.path)
    assert head == result["testedCommit"] == result["commit"]
    with sqlite3.connect(env.state_dir / "work4me.db") as db:
        receipts = [json.loads(r[0]) for r in db.execute(
            "SELECT receipt_json FROM suite_receipts WHERE execution_id = ?", (result["testExecutionId"],))]
        assert not db.execute("SELECT 1 FROM meta WHERE key GLOB 'stack_pending:*'").fetchall()
    assert {r["suite"] for r in receipts} == {"unit", "integration"}
    assert all(r["phase"] == "final" and r["revision"] == head and r["exitCode"] == 0
               and r["profileDigest"] == result["profileDigest"] for r in receipts)
    evidence = next(r["stack"] for r in receipts if r["suite"] == "integration")
    assert evidence["cleanup"] == "verified" and evidence["passed"] == [f"AC-{n}" for n in range(1, 7)]


@pytest.mark.skipif(os.getenv("WORK4ME_LIVE_TEST") != "1", reason="uses the configured OpenCode provider")
def test_live_order_benchmark(orders, service, acp_clients):
    # Preserve provider overrides while keeping the test daemon off the user's socket and state.
    overrides = {k: v for k, v in os.environ.items() if k in {
        "WORK4ME_CONFIG", "WORK4ME_OPENCODE_AUTH", "WORK4ME_OPENCODE_CONFIG",
        "WORK4ME_CODING_MODEL", "WORK4ME_ORCHESTRATOR_MODEL", "WORK4ME_NODE_IMAGE",
    }}
    overrides.update(WORK4ME_RUNNER="opencode", WORK4ME_ORDER_BENCHMARK=str(BENCHMARK),
                     WORK4ME_OPENCODE_TESTS="true")
    settings = load_settings({**{k: v for k, v in os.environ.items() if not k.startswith("WORK4ME_")}, **overrides})
    if settings.config_loaded:
        overrides["WORK4ME_CONFIG"] = str(settings.config_path)
    elif settings.opencode_config:
        overrides["WORK4ME_OPENCODE_CONFIG"] = str(settings.config_path.parent / "opencode.json")
    env, _ = service(**overrides)
    start = time.monotonic()
    job = submit_and_reconnect(orders, acp_clients, env, timeout=3600)
    print(json.dumps({"model": settings.coding_model, "review": settings.orchestrator_model or settings.coding_model,
                      "elapsedSeconds": round(time.monotonic() - start, 1), "state": job["state"],
                      "repairs": job["repairRoundsUsed"], "failure": (job.get("error") or {}).get("kind"),
                      "testedCommit": (job.get("result") or {}).get("testedCommit")}), flush=True)
    check_delivery(orders, env, job)


@pytest.fixture
def scripted_stack(workdir, service):
    # The sandbox exposes this executable as /opencode. Only the scripted test has the patch.
    binary = workdir / "opencode"
    patch = (BENCHMARK / "reference.patch").read_text()
    binary.write_text(f"""#!/usr/bin/python3
import json, subprocess, sys
if sys.argv[-1].startswith('Implement'):
    subprocess.run(['git', 'apply', '-'], input={patch!r}, text=True, check=True)
    text = 'Implemented order retries.'
else:
    text = 'COVERED: AC-1, AC-2, AC-3, AC-4, AC-5, AC-6\\nVERDICT: APPROVED'
print(json.dumps({{'type': 'text', 'part': {{'text': text}}}}))
""")
    binary.chmod(0o700)
    auth = workdir / "auth.json"
    auth.write_text("{}")
    env, _ = service(WORK4ME_RUNNER="opencode", WORK4ME_CODING_MODEL="test/script",
                     WORK4ME_ORDER_BENCHMARK=str(BENCHMARK), WORK4ME_OPENCODE_AUTH=str(auth),
                     PATH=f"{workdir}:{os.environ['PATH']}", XDG_STATE_HOME=str(workdir / "xdg"))
    return env


docker = pytest.mark.skipif(os.getenv("WORK4ME_DOCKER_TEST") != "1", reason="requires Docker and Bubblewrap")


@docker
def test_stack_acp_submission_reconnect_and_receipts(orders, scripted_stack, acp_clients):
    job = submit_and_reconnect(orders, acp_clients, scripted_stack, timeout=240)
    check_delivery(orders, scripted_stack, job)
    assert job["repairRoundsUsed"] == 0


@docker
def test_stack_ai_sdlc_delivery(orders, scripted_stack, acp_clients, workdir):
    from test_aisdlc import _configure, _run

    worktree = workdir / "code"
    git("worktree", "add", "-q", "-b", "ai/T-1", str(worktree), cwd=orders.path)
    client = acp_clients(scripted_stack, command="ai-sdlc-acp")
    session, config = _configure(client, worktree)
    assert config["result"]["checks"]["testProfile"] == "node-postgres"
    text = (f"Fix duplicate orders\n\n--- begin `requirement/spec.md` (the spec) ---\n{SPEC}\n"
            f"--- end `requirement/spec.md` ---\n\n--- begin `design/plan.md` (the plan) ---\n{PLAN}\n"
            "--- end `design/plan.md` ---")
    stop, result = _run(client, session, text, timeout=240)
    assert stop == "end_turn" and result["outcome"] == "passed", result
    record = json.loads(Path(result["implementation_result_path"]).read_text())
    assert record["checks"]["testProfile"] == "node-postgres"
    assert record["test_execution_id"] == result["test_execution_id"]
    assert record["profile_digest"] == result["profile_digest"]
    assert git("rev-parse", "HEAD^{tree}", cwd=worktree) == git(
        "rev-parse", f"{record['tested_commit']}^{{tree}}", cwd=orders.path)
    assert git("status", "--porcelain", cwd=worktree) == ""
    bridge = acp_clients(scripted_stack)
    job = bridge.call(bridge.new_session(), {"version": 1, "op": "status", "jobId": result["job_id"]})
    check_delivery(orders, scripted_stack, job)
    assert job["result"]["testExecutionId"] == record["test_execution_id"]
