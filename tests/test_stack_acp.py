"""Stack acceptance through real daemon and ACP subprocesses."""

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


def submit_orders(orders, acp_clients, env, timeout):
    request = submit_request(orders, "orders-1", testProfile="node-postgres", testEnvRef=None,
                             unit=["npm", "test"], integration=["npm", "run", "test:integration"],
                             planMd=PLAN, specMd=SPEC)
    return submit_and_reconnect(request, acp_clients, env, timeout)


def submit_and_reconnect(request, acp_clients, env, timeout):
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


def check_delivery(repo, env, job, profile="node-postgres", mode="independent"):
    assert job["state"] == "complete", job.get("error")
    result = job["result"]
    assert result["testProfile"] == profile and result["verificationMode"] == mode
    head = git("rev-parse", result["branch"], cwd=repo.path)
    assert head == result["testedCommit"] == result["commit"]
    with sqlite3.connect(env.state_dir / "work4me.db") as db:
        receipts = [json.loads(r[0]) for r in db.execute(
            "SELECT receipt_json FROM suite_receipts WHERE execution_id = ?", (result["testExecutionId"],))]
        assert not db.execute("SELECT 1 FROM meta WHERE key GLOB 'stack_pending:*'").fetchall()
    assert len(receipts) == 2 and {r["suite"] for r in receipts} == {"unit", "integration"}
    assert all(r["phase"] == "final" and r["revision"] == head and r["exitCode"] == 0
               and r["profileDigest"] == result["profileDigest"] for r in receipts)
    evidence = next(r["stack"] for r in receipts if r["suite"] == "integration")
    assert evidence["cleanup"] == "verified" and evidence["mode"] == mode
    if mode == "independent":
        assert evidence["passed"] == [f"AC-{n}" for n in range(1, 7)]
    else:
        assert evidence["passed"] == [] and evidence["verifier"] is None
    return receipts, evidence


def live_daemon(service, **options):
    # Preserve provider overrides while keeping the test daemon off the user's socket and state.
    overrides = {k: v for k, v in os.environ.items() if k in {
        "WORK4ME_CONFIG", "WORK4ME_OPENCODE_AUTH", "WORK4ME_OPENCODE_CONFIG",
        "WORK4ME_CODING_MODEL", "WORK4ME_ORCHESTRATOR_MODEL", "WORK4ME_NODE_IMAGE",
    }}
    overrides.update(WORK4ME_RUNNER="opencode", **options,
                     WORK4ME_OPENCODE_TESTS="true")
    settings = load_settings({**{k: v for k, v in os.environ.items() if not k.startswith("WORK4ME_")}, **overrides})
    if settings.config_loaded:
        overrides["WORK4ME_CONFIG"] = str(settings.config_path)
    elif settings.opencode_config:
        overrides["WORK4ME_OPENCODE_CONFIG"] = str(settings.config_path.parent / "opencode.json")
    env, _ = service(**overrides)
    return env, settings


@pytest.mark.skipif(os.getenv("WORK4ME_LIVE_TEST") != "1", reason="uses the configured OpenCode provider")
def test_live_order_benchmark(orders, service, acp_clients):
    env, settings = live_daemon(service, WORK4ME_ORDER_BENCHMARK=str(BENCHMARK))
    start = time.monotonic()
    job = submit_orders(orders, acp_clients, env, timeout=3600)
    print(json.dumps({"model": settings.coding_model, "review": settings.orchestrator_model or settings.coding_model,
                      "elapsedSeconds": round(time.monotonic() - start, 1), "state": job["state"],
                      "repairs": job["repairRoundsUsed"], "failure": (job.get("error") or {}).get("kind"),
                      "testedCommit": (job.get("result") or {}).get("testedCommit")}), flush=True)
    check_delivery(orders, env, job)


@pytest.fixture
def scripted_stack(workdir, service):
    return scripted_daemon(workdir, service, BENCHMARK, WORK4ME_ORDER_BENCHMARK=str(BENCHMARK))


def scripted_daemon(workdir, service, benchmark, **settings):
    # The sandbox exposes this executable as /opencode. Only the scripted test has the patch.
    binary = workdir / "opencode"
    patch = (benchmark / "reference.patch").read_text()
    binary.write_text(f"""#!/usr/bin/python3
import json, subprocess, sys
if sys.argv[-1].startswith('Implement'):
    subprocess.run(['git', 'apply', '-'], input={patch!r}, text=True, check=True)
    text = 'Implemented the requested fix.'
else:
    text = 'COVERED: AC-1, AC-2, AC-3, AC-4, AC-5, AC-6\\nVERDICT: APPROVED'
print(json.dumps({{'type': 'text', 'part': {{'text': text}}}}))
""")
    binary.chmod(0o700)
    auth = workdir / "auth.json"
    auth.write_text("{}")
    env, _ = service(WORK4ME_RUNNER="opencode", WORK4ME_CODING_MODEL="test/script",
                     **settings, WORK4ME_OPENCODE_AUTH=str(auth),
                     PATH=f"{workdir}:{os.environ['PATH']}", XDG_STATE_HOME=str(workdir / "xdg"))
    return env


docker = pytest.mark.skipif(os.getenv("WORK4ME_DOCKER_TEST") != "1", reason="requires Docker and Bubblewrap")


@docker
def test_stack_acp_submission_reconnect_and_receipts(orders, scripted_stack, acp_clients):
    job = submit_orders(orders, acp_clients, scripted_stack, timeout=240)
    check_delivery(orders, scripted_stack, job)
    assert job["repairRoundsUsed"] == 0


@docker
@pytest.mark.parametrize("profile", ["node-postgres", "orders-ci"])
def test_stack_ai_sdlc_delivery(orders, service, acp_clients, workdir, profile):
    from test_aisdlc import _configure, _run

    settings = {"WORK4ME_ORDER_BENCHMARK": str(BENCHMARK)}
    if profile == "orders-ci":
        directory = workdir / "profiles"
        directory.mkdir()
        definition = {
            "version": 1, "id": profile, "repositories": [str(orders.path / ".git")], "runtime": "node22-npm",
            "services": [{"id": "db", "type": "postgres16", "database": "orders"}],
            "setup": [{"id": name, "argv": ["npm", "run", name], "database": "db"} for name in ("migrate", "seed")],
            "applications": [{"id": "api", "argv": ["npm", "start"], "database": "db", "port": 3000,
                              "ready": {"httpPath": "/health", "status": 200}}],
            "client": {"target": "api"}, "verification": {"mode": "independent", "id": "order-retry", "version": 1},
        }
        (directory / f"{profile}.json").write_text(json.dumps(definition))
        settings["WORK4ME_PROFILE_DIR"] = str(directory)
        path = orders.path / "work4me.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "testProfile": profile}))
        git("commit", "-qm", "Select configured verifier", "--", "work4me.json", cwd=orders.path)
    scripted_stack = scripted_daemon(workdir, service, BENCHMARK, **settings)
    worktree = workdir / "code"
    git("worktree", "add", "-q", "-b", "ai/T-1", str(worktree), cwd=orders.path)
    client = acp_clients(scripted_stack, command="ai-sdlc-acp")
    session, config = _configure(client, worktree)
    assert config["result"]["checks"]["testProfile"] == profile
    text = (f"Fix duplicate orders\n\n--- begin `requirement/spec.md` (the spec) ---\n{SPEC}\n"
            f"--- end `requirement/spec.md` ---\n\n--- begin `design/plan.md` (the plan) ---\n{PLAN}\n"
            "--- end `design/plan.md` ---")
    stop, result = _run(client, session, text, timeout=240)
    assert stop == "end_turn" and result["outcome"] == "passed", result
    record = json.loads(Path(result["implementation_result_path"]).read_text())
    assert record["checks"]["testProfile"] == profile
    assert record["verification_mode"] == result["verification_mode"] == "independent"
    assert record["test_execution_id"] == result["test_execution_id"]
    assert record["profile_digest"] == result["profile_digest"]
    assert git("rev-parse", "HEAD^{tree}", cwd=worktree) == git(
        "rev-parse", f"{record['tested_commit']}^{{tree}}", cwd=orders.path)
    assert git("status", "--porcelain", cwd=worktree) == ""
    bridge = acp_clients(scripted_stack)
    job = bridge.call(bridge.new_session(), {"version": 1, "op": "status", "jobId": result["job_id"]})
    check_delivery(orders, scripted_stack, job, profile)
    assert job["result"]["testExecutionId"] == record["test_execution_id"]


@pytest.fixture
def notes_daemon(repo, workdir, service):
    benchmark = BENCHMARK.parent / "notes-api"
    shutil.copytree(benchmark / "app", repo.path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("node_modules"))
    git("add", "-A", cwd=repo.path)
    git("commit", "-qm", "notes baseline", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    directory = workdir / "profiles"
    directory.mkdir()
    name = "notes-api-v1.json"
    definition = json.loads((benchmark.parents[1] / "examples" / "profiles" / name).read_text())
    definition["repositories"] = [str(repo.path / ".git")]
    (directory / name).write_text(json.dumps(definition))
    return scripted_daemon(workdir, service, benchmark, WORK4ME_PROFILE_DIR=str(directory))


@docker
def test_notes_acp_reconnect(repo, notes_daemon, acp_clients):
    checks = json.loads((repo.path / "work4me.json").read_text())
    request = submit_request(repo, "notes", testEnvRef=None, **checks,
                             planMd="Persist updates", specMd="AC-1 A later GET returns the updated note")
    job = submit_and_reconnect(request, acp_clients, notes_daemon, timeout=240)
    check_delivery(repo, notes_daemon, job, checks["testProfile"], "project")


@docker
@pytest.mark.parametrize("mode", ["commit", "working_tree"])
def test_notes_ai_sdlc(repo, notes_daemon, acp_clients, workdir, mode):
    from test_aisdlc import _configure, _run
    from work4me.aisdlc import worktree_tree

    worktree = workdir / "code"
    git("worktree", "add", "-q", "-b", "ai/T-1", str(worktree), cwd=repo.path)
    client = acp_clients(notes_daemon, command="ai-sdlc-acp")
    session, config = _configure(client, worktree, deliveryMode=mode)
    assert config["result"]["checks"]["testProfile"] == "notes-api-v1"
    stop, result = _run(client, session, "Persist note updates so a later GET returns the new text.", timeout=240)
    assert stop == "end_turn" and result["outcome"] == "passed", result
    record = json.loads(Path(result["implementation_result_path"]).read_text())
    assert record["verification_mode"] == result["verification_mode"] == "project"
    assert record["profile_digest"] == result["profile_digest"]
    assert worktree_tree(worktree) == git("rev-parse", f"{record['tested_commit']}^{{tree}}", cwd=repo.path)
    assert (git("rev-parse", "HEAD", cwd=worktree) == repo.sha) == (mode == "working_tree")


UPSTREAM = "0d3b7bb5b6e8a59fd450ae2dca65870009cfcd8b"
EXTERNAL = BENCHMARK.parents[1] / "examples" / "http-server"


@pytest.mark.skipif(os.getenv("WORK4ME_EXTERNAL_TEST") != "1", reason="downloads a pinned public project")
def test_external_http_server(repo, workdir, service, acp_clients):
    # Only import the pinned tree. Keep the temporary repository's local history and branch.
    git("fetch", "--depth=1", "--no-tags", "https://github.com/http-party/http-server.git", UPSTREAM, cwd=repo.path)
    git("checkout", UPSTREAM, "--", ".", cwd=repo.path)
    assert git("write-tree", cwd=repo.path) == git("rev-parse", f"{UPSTREAM}^{{tree}}", cwd=repo.path)
    for name in ("work4me.json", "homepage.test.js"):
        shutil.copyfile(EXTERNAL / name, repo.path / name)
    git("add", "work4me.json", "homepage.test.js", cwd=repo.path)
    git("commit", "-qm", "Onboard the pinned http-server project", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    checks = json.loads((repo.path / "work4me.json").read_text())
    directory = workdir / "profiles"
    directory.mkdir()
    filename = checks["testProfile"] + ".json"
    profile = json.loads((EXTERNAL / filename).read_text())
    profile["repositories"] = [str(repo.path / ".git")]
    (directory / filename).write_text(json.dumps(profile))
    env, settings = live_daemon(service, WORK4ME_PROFILE_DIR=str(directory))
    request = submit_request(repo, "static-site", testEnvRef=None, **checks,
                             planMd="Edit only public/index.html. Preserve all other content and tests.",
                             specMd="AC-1 Add descriptive alt text containing the word turtle to the existing "
                                    "turtle image on the default page. Keep its relative src unchanged.")
    start = time.monotonic()
    job = submit_and_reconnect(request, acp_clients, env, timeout=3600)
    result = job.get("result") or {}
    print(json.dumps({"upstream": UPSTREAM, "model": settings.coding_model,
                      "review": settings.orchestrator_model or settings.coding_model,
                      "elapsedSeconds": round(time.monotonic() - start, 1), "state": job["state"],
                      "repairs": job["repairRoundsUsed"], "failure": (job.get("error") or {}).get("kind"),
                      "testedCommit": result.get("testedCommit")}), flush=True)
    receipts, stack = check_delivery(repo, env, job, checks["testProfile"], "project")
    assert git("diff", "--name-only", repo.sha, result["testedCommit"], "--", ".", ":(exclude).e2e",
               cwd=repo.path) == "public/index.html"
    assert all(r["command"] == checks[r["suite"]] for r in receipts)
    assert stack["postgres"] is None
    assert [s["role"] for s in stack["steps"]] == ["probe", "client"]
    print(json.dumps({"executionId": result["testExecutionId"], "profileDigest": result["profileDigest"],
                      "suiteMs": {r["suite"]: r["elapsedMs"] for r in receipts}, "stack": stack}), flush=True)


@pytest.mark.skipif(os.getenv("WORK4ME_BROWSER_TEST") != "1", reason="requires the browser client image")
def test_browser_acp_delivery(repo, workdir, service, acp_clients):
    examples = BENCHMARK.parents[1] / "examples"
    for source in (BENCHMARK.parent / "notes-api" / "app", examples / "notes-web", examples / "notes-browser"):
        shutil.copytree(source, repo.path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("node_modules"))
    git("add", "-A", cwd=repo.path)
    web = repo.path / "web.js"
    web.write_text(web.read_text().replace("Save note", "Submit"))
    (workdir / "reference.patch").write_text(git("diff", "-R", "--", "web.js", cwd=repo.path) + "\n")
    git("add", "web.js", cwd=repo.path)
    git("commit", "-qm", "Notes web form", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    checks = json.loads((repo.path / "work4me.json").read_text())
    directory = workdir / "profiles"
    directory.mkdir()
    filename = checks["testProfile"] + ".json"
    profile = json.loads((examples / "profiles" / filename).read_text())
    profile["repositories"] = [str(repo.path / ".git")]
    (directory / filename).write_text(json.dumps(profile))
    env = scripted_daemon(workdir, service, workdir, WORK4ME_PROFILE_DIR=str(directory))
    request = submit_request(repo, "browser", testEnvRef=None, **checks,
                             planMd="Update the submit button label.",
                             specMd="AC-1 Use Save note and preserve the saved note after reload.")
    job = submit_and_reconnect(request, acp_clients, env, timeout=300)
    receipts, evidence = check_delivery(repo, env, job, checks["testProfile"], "project")
    assert all(r["command"] == checks[r["suite"]] for r in receipts)
    assert evidence["browser"] == "chromium" and evidence["browserImage"].startswith("sha256:")
    assert evidence["browserImage"] != evidence["node"]
    assert [s["role"] for s in evidence["steps"]] == ["schema", "probe-1", "probe", "client"]
