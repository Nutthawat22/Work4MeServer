"""Phase 4 drives real job attempts with a trusted benchmark and scripted agent."""

import asyncio
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import git, submit_request
from work4me.config import load_settings
from work4me.opencode import OpenCodeExecutor
from work4me.profiles import ResolvedProfile, SuiteReceipt, SuiteRun, require_final_receipts
from work4me.protocol import parse_request, retry_fingerprint, submit_fingerprint
from work4me.runner import AttemptFailure, JobRunner
from work4me.stack import NodePostgresStack, Step
from work4me.order_evidence import CRITERIA, classify
from work4me.stack import ORDER_PLAN
from work4me.stack_evidence import StackPolicy, client_assertion

POLICY = StackPolicy(replace(ORDER_PLAN, verification=replace(ORDER_PLAN.verification, digest="a" * 64)),
                     tuple(CRITERIA))
from work4me.store import Store

BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks" / "order-retry"


def memory_fix(workspace):
    # Concurrent requests share an insert, but all knowledge of previous requests dies on restart.
    path = workspace / "server.js"
    source = path.read_text().replace("const db =", "const pending = new Map();\nconst db =")
    source = source.replace("const result = await db.query(", """if (pending.has(requestId)) {
      const prior = await pending.get(requestId);
      return prior.sku === sku ? send(200, prior) : send(409, {});
    }
    const inserting = db.query(""").replace(
        "send(201, { id: result.rows[0].id, requestId, sku });",
        """pending.set(requestId, inserting.then(result => ({ id: result.rows[0].id, requestId, sku })));
    send(201, await pending.get(requestId));""")
    path.write_text(source)


@pytest.mark.skipif(os.getenv("WORK4ME_DOCKER_TEST") != "1", reason="requires Docker, Node and PostgreSQL")
def test_setup_retry_then_repair_and_exact_delivery(repo, workdir, monkeypatch):
    shutil.copytree(BENCHMARK / "app", repo.path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("node_modules"))
    git("add", "-A", cwd=repo.path)
    git("commit", "-qm", "baseline", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    settings = load_settings({"WORK4ME_RUNNER": "opencode", "WORK4ME_STATE_DIR": str(workdir),
                              "WORK4ME_CODING_MODEL": "test/script", "XDG_CONFIG_HOME": str(workdir / "config"),
                              "WORK4ME_OPENCODE_AUTH": str(workdir / "auth.json")})
    (workdir / "auth.json").write_text("{}")
    request = parse_request(submit_request(
        repo, "stack", testProfile="node-postgres", testEnvRef=None, unit=["npm", "test"],
        integration=["npm", "run", "test:integration"], planMd="Make order creation idempotent",
        specMd="\n".join(CRITERIA),
    ))
    store = Store(workdir / "work4me.db")
    common = str(repo.path / ".git")
    metadata = settings.job_settings()
    store.create_job(request, common, submit_fingerprint(request, common), metadata)
    calls = []
    stacks = []
    node = NodePostgresStack._node

    async def interrupt_first_probe(self, role, source, argv, env, **kwargs):
        if role == "probe":
            stacks.append(self.label)
            if len(stacks) == 1:
                # Point only the first real readiness probe at a closed port.
                env = {"BASE_URL": "http://api:3001"}
                kwargs["limit"] = 1
        return await node(self, role, source, argv, env, **kwargs)

    async def agent(self, profile, workspace, inputs, *, edit, prompt):
        if not edit:
            calls.append("review")
            return "COVERED: " + ", ".join(CRITERIA) + "\nVERDICT: APPROVED"
        if not calls:
            calls.append("implement")
            memory_fix(workspace)
        else:
            calls.append("repair")
            report = (inputs / "checks.md").read_text()
            assert "AC-6" in report and "assertion" in report
            assert "pending = new Map" in git("show", "work4me/j1:server.js", cwd=repo.path)
            shutil.copyfile(BENCHMARK / "app/server.js", workspace / "server.js")
            git("apply", str(BENCHMARK / "reference.patch"), cwd=workspace)
        return "Done"

    monkeypatch.setattr(NodePostgresStack, "_node", interrupt_first_probe)
    monkeypatch.setattr(OpenCodeExecutor, "_agent", agent)
    runner = JobRunner(store, OpenCodeExecutor(replace(settings, order_benchmark=BENCHMARK)), metadata)

    async def attempt():
        await runner._run_attempt(store.claim_next(metadata))
        return store.snapshot(1)

    try:
        failed = asyncio.run(attempt())
        assert failed["error"]["kind"] == "setup" and failed["retryable"], failed
        assert failed["error"]["details"]["phase"] == "probe"
        assert not store.pending_stacks() and failed["repairRoundsUsed"] == 0
        reviewed = failed["reviewedCommit"]
        assert git("rev-parse", "work4me/j1", cwd=repo.path) == reviewed
        retry = parse_request({"version": 1, "op": "retry", "requestId": "retry", "jobId": "j1"})
        store.accept_retry(retry, retry_fingerprint(retry))
        final = asyncio.run(attempt())
        assert final["state"] == "complete", final
        assert final["repairRoundsUsed"] == 1 and calls == ["implement", "review", "repair", "review"]
        assert len(stacks) == len(set(stacks)) == 4 and not store.pending_stacks()
        result = final["result"]
        head = git("rev-parse", "work4me/j1", cwd=repo.path)
        assert result["commit"] == result["testedCommit"] == head
        assert git("rev-parse", f"{head}^", cwd=repo.path) == reviewed
        assert "pending = new Map" in git("show", f"{reviewed}:server.js", cwd=repo.path)
        assert "ON CONFLICT" in git("show", f"{head}:server.js", cwd=repo.path)
        receipts = store.suite_receipts(1, 2, result["testExecutionId"])
        assert {r["suite"] for r in receipts} == {"unit", "integration"}
        assert all(r["revision"] == head and r["profileDigest"] == result["profileDigest"]
                   and r["exitCode"] == 0 for r in receipts)
        stack = next(r["stack"] for r in receipts if r["suite"] == "integration")
        assert stack["cleanup"] == "verified" and stack["passed"] == CRITERIA
        assert stack["postgres"].startswith("sha256:")
        staged = [json.loads(row[0]) for row in store._db.execute(
            "SELECT receipt_json FROM suite_receipts WHERE attempt = 2 AND suite = 'integration' ORDER BY rowid"
        )]
        assert [r["exitCode"] for r in staged] == [1, 0, 0]
        assert staged[0]["failureId"] == "assertion:AC-6"
        assert staged[0]["stack"]["passed"] == CRITERIA[:5]
        assert all(r["stack"]["cleanup"] == "verified" for r in staged)
        assert all(label.endswith(receipt["executionId"]) for label, receipt in zip(stacks[1:], staged, strict=True))
    finally:
        store.close()


@pytest.mark.parametrize("role,code,output", [
    ("verify", 0, "not JSON"),
    ("recheck", 0, '{"passed": [], "passed": ["AC-6"]}'),
    ("recheck", 0, '{"passed": ["AC-6"], "error": "outage"}'),
    ("verify", 0, '{"passed": ["AC-1"]}'),
    ("verify", 0, json.dumps({"passed": CRITERIA[:5]})),
    ("recheck", 0, '{"passed": ["AC-6"], "failed": "AC-6"}'),
    ("recheck", 1, '{"passed": [], "failed": "AC-6", "category": "assertion"}'),
    ("recheck", 1, '{"passed": [], "failed": "AC-5", "category": "assertion", "actual": 0, "expected": 1}'),
    ("recheck", 1, '{"passed": [], "failed": "AC-6", "category": "setup", "actual": 0, "expected": 1}'),
    ("recheck", 1, '{"passed": ["AC-6"]}'),
    ("verify", 1, 'connection refused'),
])
def test_untrusted_or_incomplete_reports_require_inspection(role, code, output):
    with pytest.raises(AttemptFailure) as error:
        classify(Step(role, code, output, 20))
    assert error.value.kind == "unclassified" and error.value.retryable


def test_only_explicit_assertions_are_repairable():
    report = {"passed": ["AC-1"], "failed": "AC-2", "category": "assertion", "actual": 201, "expected": 200}
    assert classify(Step("verify", 1, json.dumps(report), 15)) == report
    tap = "not ok 1 - order is persisted\n  error: 201 != 200\n  code: 'ERR_ASSERTION'"
    assert client_assertion(Step("client", 1, tap, 10)) == "assertion:client:order is persisted"
    with pytest.raises(AttemptFailure, match="Inconclusive"):
        client_assertion(Step("client", 1, "not ok 1 - order\n  code: 'ECONNRESET'", 10))


@pytest.mark.parametrize("change", ["cleanup", "postgres", "verifier", "passed", "missing", "failed", "pending", "mode", "planDigest", "verifierId", "version"])
def test_delivery_rechecks_stack_evidence(change):
    profile = ResolvedProfile("node-postgres", "node-id", None, "postgres-id", POLICY)
    run = SuiteRun("final", "candidate")
    inputs = {"unit": ["npm", "test"], "integration": ["npm", "run", "test:integration"],
              "testProfile": profile.name}
    evidence = {**POLICY.header(profile.image, profile.postgres),
                "passed": CRITERIA, "steps": [{"role": role, "exitCode": 0, "elapsedMs": 1} for role in POLICY.roles]}
    records = [SuiteReceipt(run, profile, suite, tuple(inputs[suite]), "now", 100, 0, "").record()
               for suite in ("unit", "integration")]
    records[1]["stack"] = evidence
    ctx = SimpleNamespace(claim=SimpleNamespace(inputs=inputs), suite_receipts=lambda key: records,
                          pending_stacks=lambda: {})
    require_final_receipts(ctx, run, "candidate", profile)
    if change == "missing":
        evidence["steps"].pop()
    elif change == "failed":
        evidence["steps"][3]["exitCode"] = 1
    elif change == "pending":
        ctx.pending_stacks = lambda: {"old": "docker"}
    else:
        evidence[change] = "wrong"
    with pytest.raises(AttemptFailure, match="mismatched"):
        require_final_receipts(ctx, run, "candidate", profile)


@pytest.mark.parametrize("second_id", ["AC-6", "AC-3"])
def test_final_confirmation_compares_assertion_identity(repo, workdir, monkeypatch, second_id):
    settings = load_settings({"WORK4ME_RUNNER": "opencode", "WORK4ME_CODING_MODEL": "test/script",
                              "WORK4ME_STATE_DIR": str(workdir), "XDG_CONFIG_HOME": str(workdir / "config")})
    executor = OpenCodeExecutor(replace(settings, order_benchmark=BENCHMARK))
    calls = []
    session = SimpleNamespace(location=f"--git-dir={repo.path}/.git", worktree=f"--work-tree={repo.path}")
    ctx = SimpleNamespace(progress=lambda *args, **kwargs: None)
    suites = SimpleNamespace(profile=ResolvedProfile("node-postgres", "node", None, "pg", POLICY))

    async def fail(ctx, root, run, suites):
        calls.append(run.execution_id)
        ac = "AC-6" if len(calls) == 1 else second_id
        raise AttemptFailure("test", "failed", retryable=True, details={
            "suite": "integration", "exitCode": 1, "command": ["npm", "test"],
            "failureId": "assertion:" + ac, "output": f"order ID {run.execution_id} failed",
        })

    monkeypatch.setattr(executor, "_test", fail)
    verify = executor._verify_candidate(ctx, workdir, session, repo.sha, repo.sha, suites, lambda *args: None)
    if second_id == "AC-6":
        kind, report, suite, verified = asyncio.run(verify)
        assert kind == "test" and suite == "integration" and verified is None
        assert all(execution_id in report for execution_id in calls)
    else:
        with pytest.raises(AttemptFailure, match="changed across clean runs") as error:
            asyncio.run(verify)
        assert error.value.retryable
    assert len(set(calls)) == 2


@pytest.mark.parametrize("trusted,enabled,ref", [(False, True, None), (True, False, None), (True, True, "billing")])
def test_stack_cannot_bypass_or_select_its_own_verifier(workdir, trusted, enabled, ref):
    settings = load_settings({"WORK4ME_RUNNER": "opencode", "WORK4ME_CODING_MODEL": "test/script",
                              "WORK4ME_STATE_DIR": str(workdir), "XDG_CONFIG_HOME": str(workdir / "config"),
                              "WORK4ME_OPENCODE_TESTS": str(enabled).lower()})
    executor = OpenCodeExecutor(replace(settings, order_benchmark=BENCHMARK if trusted else None))
    ctx = SimpleNamespace(plan=None, claim=SimpleNamespace(inputs={"testProfile": "node-postgres", "testEnvRef": ref}))
    with pytest.raises(AttemptFailure) as error:
        asyncio.run(executor.run(ctx))
    assert error.value.kind == "setup" and not error.value.retryable


@pytest.mark.parametrize("change", ["noop", "delete", "skip", "empty", "add"])
def test_stack_checks_are_compared_to_base(repo, change):
    from work4me.check_integrity import require_preserved_checks

    shutil.copytree(BENCHMARK / "app", repo.path, dirs_exist_ok=True, ignore=shutil.ignore_patterns("node_modules"))
    git("add", "-A", cwd=repo.path)
    git("commit", "-qm", "base", cwd=repo.path)
    base = git("rev-parse", "HEAD", cwd=repo.path)
    test = repo.path / "api.test.js"
    if change == "noop":
        package = repo.path / "package.json"
        data = json.loads(package.read_text())
        data["scripts"]["test:integration"] = "true"
        package.write_text(json.dumps(data))
    elif change == "delete":
        test.unlink()
    elif change == "skip":
        test.write_text(test.read_text().replace("test(", "test.skip("))
    elif change == "empty":
        test.write_text("process.exit(0)")
    else:
        test.write_text(test.read_text() + "\ntest('extra', () => assert.ok(true));\n")
    git("add", "-A", cwd=repo.path)
    candidate = git("write-tree", cwd=repo.path)
    inputs = json.loads((repo.path / "work4me.json").read_text())
    check = require_preserved_checks(f"--git-dir={repo.path}/.git", base, candidate, inputs)
    if change == "add":
        asyncio.run(check)
    else:
        with pytest.raises(AttemptFailure, match="required project checks"):
            asyncio.run(check)


@pytest.mark.parametrize("change", ["duplicate", "reorder", "unexpected", "duration", "contradiction"])
def test_ordered_success_evidence_is_strict(change):
    steps = [{"role": role, "exitCode": 0, "elapsedMs": 1} for role in POLICY.roles]
    evidence = {**POLICY.header("node", "pg"), "passed": CRITERIA, "steps": steps}
    if change == "duplicate":
        steps[1] = steps[0]
    elif change == "reorder":
        steps.reverse()
    elif change == "unexpected":
        steps.append({"role": "diagnose", "exitCode": 0, "elapsedMs": 1})
    elif change == "duration":
        steps[0]["elapsedMs"] = False
    else:
        evidence["failed"] = "AC-1"
    assert not POLICY.accepts(evidence, "node", "pg")


def test_mixed_tap_failures_are_inconclusive():
    tap = "not ok 1 - outage\n  code: 'ECONNRESET'\nnot ok 2 - incorrect\n  code: 'ERR_ASSERTION'"
    with pytest.raises(AttemptFailure, match="Inconclusive"):
        client_assertion(Step("client", 1, tap, 10))


def test_changed_verifier_is_rejected_before_install(tmp_path):
    from work4me.verifiers import Verifiers

    async def unexpected_install(*args):
        pytest.fail("changed dependencies must not be installed")

    plan = replace(POLICY.plan, id="another-profile")
    with pytest.raises(AttemptFailure, match="changed since admission"):
        asyncio.run(Verifiers(BENCHMARK).prepare(plan, tmp_path / "trusted", "node", unexpected_install))
