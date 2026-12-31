"""Work4Me as AI-SDLC's external Code implementer (`work4me ai-sdlc-acp`), and the daemon's cancel op."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import Repo, follow, git, status

from work4me.aisdlc import Refusal, discover_checks, split_request, task_title
from work4me.aisdlc import AiSdlcBridge, Base, Checks, Config, Job
from work4me.opencode import covered_criteria, track_findings, uncovered_criteria

CONFIGURE = "_work4me/session/configure"  # the ACP SDK adds the leading underscore on the wire
STATUS = "_work4me/job/status"

REQUEST = """Add CSV export

## Inputs from earlier stages

--- begin `requirement/spec.md` (the spec) ---
# Export invoices

- **AC-1** Export invoices as CSV.
--- end `requirement/spec.md` ---

--- begin `design/plan.md` (the plan) ---
# Plan: Export invoices

## Design elements
--- end `design/plan.md` ---
"""


def cancel(job_id: str) -> dict:
    return {"version": 1, "op": "cancel", "jobId": job_id}


# -- pure helpers ---------------------------------------------------------------


def test_split_request_and_title():
    plan, spec = split_request(REQUEST)
    assert plan.startswith("# Plan: Export invoices") and "--- end" not in plan
    assert spec.startswith("# Export invoices") and "AC-1" in spec
    assert split_request("just text") == ("just text", "just text")
    assert task_title(spec, REQUEST) == "Export invoices"
    assert task_title("", "# Plan: Fix it") == "Fix it"
    # Template headings name a section, not the change: use the spec's first plain sentence.
    spec_kit = ("# Feature Specification: Scope\n\nUpdate Step 3, Connect to your WiFi.\n\n"
                "**Feature Branch**: `wifi`\n\n## Clarifications\n\n### User answers (3 decisions)\n")
    assert task_title(spec_kit, "# Implementation Plan: Scope\n") == "Update Step 3, Connect to your WiFi"
    assert task_title("# Feature Specification: [FEATURE NAME]\n\n**Status**: draft\n", "") == "Work4Me implementation"
    assert task_title("# Feature Specification: Wi-Fi refresh\n", "") == "Wi-Fi refresh"


def _package(path: Path, scripts: dict | None) -> None:
    (path / "package.json").write_text(json.dumps({"name": "x", **({"scripts": scripts} if scripts else {})}))
    (path / "package-lock.json").write_text("{}")


def test_discover_checks(tmp_path):
    with pytest.raises(Refusal, match="package.json"):
        discover_checks(tmp_path)
    _package(tmp_path, {"test": 'echo "Error: no test specified" && exit 1'})
    with pytest.raises(Refusal, match="no check to run"):
        discover_checks(tmp_path)
    _package(tmp_path, {"test": "vitest run", "build": "tsc"})
    checks = discover_checks(tmp_path)
    assert (checks.unit, checks.integration) == (["npm", "test"], ["npm", "run", "build"])
    _package(tmp_path, {"lint": "eslint ."})
    checks = discover_checks(tmp_path)
    assert checks.unit == checks.integration == ["npm", "run", "lint"]
    _package(tmp_path, {"test:unit": "a", "test:integration": "b"})
    assert discover_checks(tmp_path).integration == ["npm", "run", "test:integration"]
    (tmp_path / "work4me.json").write_text(json.dumps({"unit": ["node", "u.js"], "integration": ["node", "i.js"]}))
    assert discover_checks(tmp_path).unit == ["node", "u.js"]
    (tmp_path / "work4me.json").write_text(json.dumps({"unit": []}))
    with pytest.raises(Refusal, match="work4me.json"):
        discover_checks(tmp_path)


def test_covered_criteria():
    review = "Looks good.\nCOVERED: AC-2, AC-1, AC-2\nVERDICT: APPROVED"
    assert covered_criteria(review) == ["AC-2", "AC-1"]
    assert covered_criteria("COVERED: none\nVERDICT: APPROVED") == []
    assert covered_criteria("VERDICT: APPROVED") == []


def test_uncovered_criteria():
    spec = "- **AC-1** a\n- **AC-2** b\n- AC-3 c, see AC-1"
    assert uncovered_criteria(spec, "COVERED: AC-3, AC-1\nVERDICT: APPROVED") == ["AC-2"]
    assert uncovered_criteria(spec, "COVERED: AC-1, AC-2, AC-3") == []
    assert uncovered_criteria("no criteria", "COVERED: none") == []


@pytest.mark.parametrize("line", [
    "AC-15 [obsolete; reason: The requester accepts the risk]: Given isInUse is true, then the call fails.",
    "- **AC-15** [obsolete]: Given isInUse is true, then the call fails.",
    "- **AC-15 [obsolete; reason: dropped]** Given isInUse is true, then the call fails.",
])
def test_an_obsolete_criterion_is_never_uncovered(line):
    spec = f"- AC-1 a\n{line}\n- AC-16 replaces AC-15\n"
    assert uncovered_criteria(spec, "COVERED: AC-1, AC-16") == []
    assert uncovered_criteria(spec, "COVERED: none") == ["AC-1", "AC-16"]


def test_obsolete_must_follow_the_criterion_id():
    spec = "- AC-1 mark the record [obsolete]\n- AC-2\n[obsolete notes]\n"
    assert uncovered_criteria(spec, "COVERED: none") == ["AC-1", "AC-2"]


def test_only_data_loss_or_an_active_criterion_blocks():
    spec = "- AC-1 a\n- AC-15 [obsolete]: b\n"
    review = """The change is close.
BLOCKING [data loss]: Saving twice drops the first row.
- **BLOCKING [AC-1]**: The export is empty.
2. BLOCKING: The reviewer forgot the tag.
BLOCKING [AC-15]: The cancelled behaviour is gone.
BLOCKING [style]: The name is unclear.
BLOCKING: none
NOTE: The old importer already had this bug.
COVERED: AC-1
VERDICT: REJECTED"""
    findings, notes = track_findings(spec, review, [])
    assert findings == [
        {"id": "F1", "text": "[data loss] Saving twice drops the first row.", "status": "open"},
        {"id": "F2", "text": "[AC-1] The export is empty.", "status": "open"},
        {"id": "F3", "text": "The reviewer forgot the tag.", "status": "open"},
    ]
    assert notes == ["[AC-15] The cancelled behaviour is gone.", "[style] The name is unclear.",
                     "The old importer already had this bug."]


def test_every_earlier_finding_is_fixed_or_not_fixed():
    earlier = [{"id": f"F{n}", "text": f"finding {n}", "status": status}
               for n, status in enumerate(("open", "not fixed", "open", "fixed", "fixed"), 1)]
    review = "F1: FIXED\n- **F2**: not fixed, see save()\nF5: NOT FIXED\nBLOCKING [AC-1]: New.\nVERDICT: REJECTED"
    findings, _ = track_findings("AC-1 a", review, earlier)
    # F3 has no answer, so it stays open. F4 was fixed before and F5 came back.
    assert [(f["id"], f["status"]) for f in findings] == [
        ("F1", "fixed"), ("F2", "not fixed"), ("F3", "not fixed"), ("F4", "fixed"), ("F5", "not fixed"), ("F6", "open")]


def test_record_uses_the_code_manifest_coverage_shape(tmp_path):
    checks = Checks(["npm", "test"], ["npm", "run", "build"], "package.json")
    job = Job("s1", Config(tmp_path, "commit", "ai/T-1", "T-1", None, False, checks), job_id="j1")
    delivery = {"mode": "commit", "branch": "ai/T-1", "commits": [{"task": "T-001", "sha": "c" * 40}],
                "head": "c" * 40, "uncommitted": False}
    record = AiSdlcBridge._record(job, Base("a" * 40, "a" * 40, "t"), "b" * 40, delivery, "Title", ["app.js"],
                                  {"acCoverage": ["AC-1", "AC-2", "bogus"], "unit": "passed"})
    assert record["ac_coverage"] == [{"ac_id": "AC-1", "tasks": ["T-001"], "files": ["app.js"]},
                                     {"ac_id": "AC-2", "tasks": ["T-001"], "files": ["app.js"]}]
    assert record["tasks"] == [{"id": "T-001", "title": "Title", "status": "done", "commits": ["c" * 40],
                                "files": ["app.js"]}]


# -- daemon cancel --------------------------------------------------------------


def test_cancel_stops_a_running_job_and_leaves_it_retryable(service, acp_clients, repo):
    env, _ = service(WORK4ME_FIXTURE_STEP_DELAY="0.5")
    client = acp_clients(env)
    session = client.new_session()
    from conftest import submit_request

    client.call(session, submit_request(repo, "c-1"))
    deadline = time.monotonic() + 10
    while client.call(session, status("j1"))["state"] != "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    snapshot = client.call(session, cancel("j1"))
    assert snapshot["state"] == "failed"
    assert snapshot["error"]["kind"] == "cancelled" and snapshot["retryable"] is True
    # A terminal job is returned unchanged.
    assert client.call(session, cancel("j1"))["error"]["kind"] == "cancelled"
    payloads, _ = client.prompt(session, follow("j1"))
    assert any("cancelled" in p.get("message", "") for p in payloads if p["type"] == "event")


def test_cancel_a_queued_job(service, acp_clients, repo):
    env, _ = service(WORK4ME_FIXTURE_STEP_DELAY="0.5")
    client = acp_clients(env)
    session = client.new_session()
    from conftest import submit_request

    client.call(session, submit_request(repo, "q-1"))
    client.call(session, submit_request(repo, "q-2"))
    snapshot = client.call(session, cancel("j2"))
    assert snapshot["state"] == "failed" and snapshot["error"]["kind"] == "cancelled"
    assert client.call(session, cancel("j9"))["error"]["code"] == "job_not_found"


# -- the AI-SDLC adapter --------------------------------------------------------


@pytest.fixture
def worktree(repo: Repo, workdir: Path) -> Path:
    """A linked worktree on ai/T-1, as AI-SDLC prepares for its Code stage."""
    _package(repo.path, {"test": "node --test", "build": "tsc"})
    git("add", "-A", cwd=repo.path)
    git("commit", "-q", "-m", "package", cwd=repo.path)
    path = workdir / "code_worktree"
    git("worktree", "add", "-q", "-b", "ai/T-1", str(path), cwd=repo.path)
    return path


def _adapter(service, acp_clients, workdir, **settings):
    env, daemon = service(WORK4ME_RUNNER="git-fixture", **settings)
    env.vars["XDG_STATE_HOME"] = str(workdir / "xdg-state")
    return acp_clients(env, command="ai-sdlc-acp"), env


def _configure(client, worktree: Path, **overrides):
    session = client.new_session()
    params = {"sessionId": session, "mode": "existing_project", "projectPath": str(worktree),
              "deliveryMode": "commit", "branch": "ai/T-1", "commitPrefix": "T-1",
              "deadline": (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="seconds"), **overrides}
    return session, client.request(CONFIGURE, params)


def _collect(client, prompt_id: int, timeout: float = 60) -> tuple[dict, list[str]]:
    """Read until the prompt's response; return it and the streamed text lines."""
    lines: list[str] = []
    deadline = time.monotonic() + timeout
    while True:
        message = client.next(max(0.01, deadline - time.monotonic()))
        if message.get("method") == "session/update":
            lines.append(message["params"]["update"]["content"]["text"])
        elif message.get("id") == prompt_id:
            return message, lines
        else:
            raise AssertionError(f"unexpected message {message}")


def _run(client, session, text: str = REQUEST, timeout: float = 60):
    response, _ = _collect(client, client.start_prompt(session, text), timeout)
    return response["result"]["stopReason"], client.request(STATUS, {"sessionId": session})["result"]


def test_commit_mode_moves_the_worktree_branch(service, acp_clients, workdir, worktree):
    client, _ = _adapter(service, acp_clients, workdir)
    head = git("rev-parse", "HEAD", cwd=worktree)
    session, reply = _configure(client, worktree)
    assert reply["result"]["checks"]["unit"] == ["npm", "test"]
    assert client.request(STATUS, {"sessionId": session})["result"]["status"] == "configured"
    stop, result = _run(client, session)
    assert stop == "end_turn"
    assert result["outcome"] == "passed", result
    new_head = git("rev-parse", "HEAD", cwd=worktree)
    assert new_head != head and git("rev-parse", "HEAD^", cwd=worktree) == head
    assert git("log", "-1", "--format=%s", cwd=worktree) == "T-1 T-001: Export invoices"
    assert git("status", "--porcelain", cwd=worktree) == ""
    assert git("branch", "--show-current", cwd=worktree) == "ai/T-1"
    assert result["delivery"] == {"mode": "commit", "branch": "ai/T-1",
                                  "commits": [{"task": "T-001", "sha": new_head}],
                                  "head": new_head, "uncommitted": False}
    assert result["ac_coverage"] == []  # git-fixture runs no review
    assert result["review_passed"] is True and result["failed_phase"] is None
    tested = git("rev-parse", "work4me/j1", cwd=worktree)
    assert git("rev-parse", f"{tested}^", cwd=worktree) == result["reviewed_commit"]
    record = json.loads(Path(result["implementation_result_path"]).read_text())
    assert record["tasks"][0]["id"] == "T-001" and record["tasks"][0]["status"] == "done"
    assert record["delivered_head"] == new_head and record["job_id"] == result["job_id"]
    assert Path(result["implementation_result_path"]).is_relative_to(workdir / "xdg-state")
    # The plan went to Work4Me as the design block, not the whole request.
    assert (worktree / ".e2e/implement/plan.md").read_text().startswith("# Plan: Export invoices")


def test_working_tree_mode_leaves_the_change_uncommitted(service, acp_clients, workdir, worktree):
    client, _ = _adapter(service, acp_clients, workdir)
    head = git("rev-parse", "HEAD", cwd=worktree)
    session, _ = _configure(client, worktree, deliveryMode="working_tree")
    stop, result = _run(client, session)
    assert result["outcome"] == "passed", result
    assert git("rev-parse", "HEAD", cwd=worktree) == head
    assert (worktree / ".e2e/implement/spec.md").is_file()
    assert result["delivery"]["uncommitted"] is True and result["delivery"]["commits"] == []


def test_continue_worktree_carries_changes_into_the_first_commit(service, acp_clients, workdir, worktree):
    client, _ = _adapter(service, acp_clients, workdir)
    (worktree / "carried.txt").write_text("from the failed attempt\n")
    session, reply = _configure(client, worktree)
    assert "uncommitted changes" in reply["error"]["message"]
    session, reply = _configure(client, worktree, continueWorktree=True)
    assert "result" in reply, reply
    stop, result = _run(client, session)
    assert result["outcome"] == "passed", result
    assert "carried.txt" in git("show", "--name-only", "--format=", "HEAD", cwd=worktree).splitlines()
    assert git("status", "--porcelain", cwd=worktree) == ""


def _fake_command(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\nargv = sys.argv\n{body}")
    path.chmod(0o700)


def test_a_code_retry_continues_after_a_failure_in_testing(service, acp_clients, workdir, worktree):
    """A real daemon and adapter. Only the sandbox and Docker commands are scripted."""
    tools = workdir / "bin"
    tools.mkdir()
    down = workdir / "docker-down"
    down.touch()
    _fake_command(tools / "opencode", "")
    _fake_command(tools / "bwrap", """
workspace = Path(argv[argv.index("/workspace") - 1])
if "Implement the scoped change" in argv[-1]:
    with (workspace / "feature.txt").open("a") as stream:
        stream.write("turn\\n")
    text = "Done"
else:
    text = "Fine.\\nCOVERED: AC-1\\nVERDICT: APPROVED"
print(json.dumps({"type": "text", "part": {"text": text}}))
""")
    _fake_command(tools / "docker", f"""
if argv[1] == "image":
    print("sha256:image")
elif argv[1] == "run" and "ci" in argv:
    mount = argv[argv.index("--mount") + 1]
    (Path(mount.split("src=")[1].split(",dst=")[0]) / "node_modules").mkdir()
elif argv[1] == "run" and os.path.exists({str(down)!r}):
    sys.exit(125)
""")
    auth = workdir / "auth.json"
    auth.write_text("{}")
    env, _ = service(WORK4ME_RUNNER="opencode", WORK4ME_CODING_MODEL="test/script", WORK4ME_OPENCODE_AUTH=str(auth),
                     PATH=f"{tools}:{os.environ['PATH']}", XDG_STATE_HOME=str(workdir / "xdg-state"))
    client = acp_clients(env, command="ai-sdlc-acp")
    base = git("rev-parse", "HEAD", cwd=worktree)

    session, _ = _configure(client, worktree)
    _, failed = _run(client, session)
    assert failed["outcome"] == "failed" and failed["failed_phase"] == "setup" and failed["review_passed"], failed
    assert git("rev-parse", "HEAD", cwd=worktree) == base and git("status", "--porcelain", cwd=worktree) == ""

    down.unlink()
    session, _ = _configure(client, worktree, continueWorktree=True)
    _, result = _run(client, session, REQUEST + "\n--- Retry #1 ---\nThe previous attempt failed.\n")
    assert result["outcome"] == "passed", result
    assert result["job_id"] == "j2"
    # One line per implementation turn: the new job added its turn to the saved one.
    assert (worktree / "feature.txt").read_text() == "turn\nturn\n"
    assert git("rev-parse", "HEAD^", cwd=worktree) == base
    assert git("for-each-ref", "refs/work4me/reviews", cwd=worktree) == ""


def test_refusals_are_readable(service, acp_clients, workdir, worktree, repo):
    client, _ = _adapter(service, acp_clients, workdir)
    session = client.new_session()
    assert client.request("_work4me/unknown", {"sessionId": session})["error"]["code"] == -32601
    response, _ = _collect(client, client.start_prompt(session, REQUEST))
    assert "configure" in response["error"]["message"]
    _, reply = _configure(client, worktree, branch="ai/OTHER")
    assert "not on ai/OTHER" in reply["error"]["message"]
    _, reply = _configure(client, worktree, deliveryMode="pr")
    assert "deliveryMode" in reply["error"]["message"]
    soon = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
    _, reply = _configure(client, worktree, deadline=soon)
    assert "deadline" in reply["error"]["message"]
    git("rm", "-q", "package-lock.json", cwd=worktree)
    git("commit", "-q", "-m", "drop lock", cwd=worktree)
    _, reply = _configure(client, worktree)
    assert reply["error"]["message"].startswith("Work4Me needs a regular package-lock.json")
    session, reply = _configure(client, worktree, projectPath=str(worktree / "missing"))
    assert "not a directory" in reply["error"]["message"]


def test_failed_job_reports_its_reason(service, acp_clients, workdir, worktree):
    client, _ = _adapter(service, acp_clients, workdir)
    head = git("rev-parse", "HEAD", cwd=worktree)
    session, _ = _configure(client, worktree)
    text = REQUEST + '\nwork4me-fixture: {"failBefore": "tests_passed", "kind": "test", "retryable": false}\n'
    stop, result = _run(client, session, text)
    assert stop == "end_turn"
    assert result["outcome"] == "failed" and "failed (test)" in result["error"]
    assert git("rev-parse", "HEAD", cwd=worktree) == head
    # The change passed review, so it is on Work4Me's branch to read, but not in the worktree.
    assert result["failed_phase"] == "test" and result["review_passed"] is True
    assert result["review_branch"] == "work4me/j1"
    assert git("rev-parse", "work4me/j1", cwd=worktree) == result["reviewed_commit"]
    assert "passed review and is on branch work4me/j1" in result["error"]
    assert result["delivery"]["head"] is None


def test_failure_before_review_has_no_reviewed_change(service, acp_clients, workdir, worktree):
    client, _ = _adapter(service, acp_clients, workdir)
    session, _ = _configure(client, worktree)
    text = REQUEST + '\nwork4me-fixture: {"failBefore": "feature_integrated", "kind": "review", "retryable": false}\n'
    _, result = _run(client, session, text)
    assert result["outcome"] == "failed" and result["failed_phase"] == "review"
    assert result["review_passed"] is False and result["reviewed_commit"] is None
    assert "passed review" not in result["error"]
    assert git("branch", "--list", "work4me/j1", cwd=worktree) == ""


def test_daemon_down_is_a_readable_failure(workdir, worktree, acp_clients):
    from conftest import Env

    env = Env(workdir)
    client = acp_clients(env, command="ai-sdlc-acp")
    session, _ = _configure(client, worktree)
    stop, result = _run(client, session)
    assert result["outcome"] == "failed" and "cannot reach the work4me daemon" in result["error"]


def test_session_cancel_stops_the_job(service, acp_clients, workdir, worktree):
    client, env = _adapter(service, acp_clients, workdir, WORK4ME_FIXTURE_STEP_DELAY="0.5")
    head = git("rev-parse", "HEAD", cwd=worktree)
    session, _ = _configure(client, worktree)
    prompt_id = client.start_prompt(session, REQUEST)
    _wait_running_from_stream(client, prompt_id)
    client.cancel(session)
    response, _ = _collect(client, prompt_id)
    assert response["result"] == {"stopReason": "cancelled"}
    result = client.request(STATUS, {"sessionId": session})["result"]
    assert result["outcome"] == "cancelled"
    watcher = _daemon_client(acp_clients, env)
    assert watcher.call(watcher.new_session(), status(result["job_id"]))["error"]["kind"] == "cancelled"
    assert git("rev-parse", "HEAD", cwd=worktree) == head


def test_closing_stdin_stops_the_job(service, acp_clients, workdir, worktree):
    client, env = _adapter(service, acp_clients, workdir, WORK4ME_FIXTURE_STEP_DELAY="0.5")
    session, _ = _configure(client, worktree)
    prompt_id = client.start_prompt(session, REQUEST)
    job_id = _wait_running_from_stream(client, prompt_id)
    assert client.close() == 0
    watcher = _daemon_client(acp_clients, env)
    assert watcher.call(watcher.new_session(), status(job_id))["error"]["kind"] == "cancelled"


def _wait_running_from_stream(client, prompt_id) -> str:
    """Read streamed messages until the job has started; return its ID."""
    job_id = None
    while True:
        message = client.next(timeout=15)
        assert message.get("id") != prompt_id, message
        text = message["params"]["update"]["content"]["text"]
        if text.startswith("Work4Me job "):
            job_id = text.split()[2]
        if job_id and text.startswith("[implement]"):
            return job_id


def _daemon_client(acp_clients, env):
    return acp_clients(env)


def test_adapter_uses_the_account_home_not_a_sandbox_home(monkeypatch):
    import pwd

    from work4me.cli import use_account_home

    account = pwd.getpwuid(__import__("os").getuid()).pw_dir
    environ = {"HOME": "/sandbox/external-agent/home"}
    assert use_account_home(environ) == "/sandbox/external-agent/home"
    assert environ["HOME"] == account
    assert use_account_home(environ) is None


def test_adapter_reports_the_socket_it_uses(workdir):
    import subprocess
    import sys

    sandbox = workdir / "sandbox-home"
    sandbox.mkdir()
    proc = subprocess.run([sys.executable, "-m", "work4me", "ai-sdlc-acp"], input=b"", capture_output=True,
                          env={"HOME": str(sandbox), "PATH": "/usr/bin:/bin"}, timeout=30)
    stderr = proc.stderr.decode()
    assert f"HOME was {sandbox}" in stderr
    assert "using the work4me daemon at" in stderr and str(sandbox) not in stderr.split("daemon at")[1]


@pytest.mark.parametrize("invalid", [
    {"testProfile": "invalid/profile"}, {"testProfile": "fixture"}, {"testProfile": "node-postgres", "integration": []},
    {"testProfile": "node-postgres", "testEnvRef": "billing"},
])
def test_invalid_profile_override_does_not_fall_back(tmp_path, invalid):
    _package(tmp_path, {"test": "node --test"})
    data = {"unit": ["npm", "test"], "integration": ["npm", "run", "integration"], **invalid}
    (tmp_path / "work4me.json").write_text(json.dumps(data))
    with pytest.raises(Refusal, match="work4me.json"):
        discover_checks(tmp_path)


def test_profile_change_after_configure_blocks_submission(service, acp_clients, workdir, worktree):
    client, _ = _adapter(service, acp_clients, workdir)
    session, reply = _configure(client, worktree)
    assert reply["result"]["checks"]["testProfile"] == "node-npm"
    (worktree / "work4me.json").write_text(json.dumps({
        "unit": ["npm", "test"], "integration": ["npm", "run", "build"], "testProfile": "node-postgres",
    }))
    _, result = _run(client, session)
    assert result["outcome"] == "failed" and result["job_id"] is None
    assert "changed since configure" in result["error"]
