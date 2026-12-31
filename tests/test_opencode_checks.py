"""The OpenCode runner's order: AC review, the reviewed commit on the branch, then checks and tests."""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import git, submit_request
from work4me.config import load_settings
from work4me.opencode import CHECK_FIX_ROUNDS, OUTPUT_TOKEN_MAX, OpenCodeExecutor
from work4me.protocol import parse_request, submit_fingerprint
from work4me.runner import JobRunner
from work4me.store import Store

PACKAGE = '{"name": "app", "scripts": {"lint": "eslint .", "build": "tsc"}}\n'
LOCK = '{"name": "app", "lockfileVersion": 3, "packages": {}}\n'
APPROVED = "Looks right.\nCOVERED: AC-1\nVERDICT: APPROVED"


def _setup(repo, workdir, monkeypatch):
    (repo.path / "package.json").write_text(PACKAGE)
    (repo.path / "package-lock.json").write_text(LOCK)
    git("add", "-A", cwd=repo.path)
    git("commit", "-qm", "node project", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    request = parse_request(submit_request(repo, "checks-1", testProfile="node-npm", testEnvRef=None,
                                           unit=["npm", "run", "lint"], integration=["npm", "run", "build"],
                                           specMd="# Specification\n- AC-1 Export\n"))
    auth = workdir / "opencode" / "auth.json"
    auth.parent.mkdir()
    auth.write_text('{"openai":{"type":"api","key":"k"}}')
    monkeypatch.setenv("XDG_DATA_HOME", str(workdir))
    settings = load_settings({
        "WORK4ME_RUNNER": "opencode",
        "WORK4ME_STATE_DIR": str(workdir),
        "XDG_CONFIG_HOME": str(workdir / "config"),
        "WORK4ME_CODING_MODEL": "openai/test-model",
    })
    settings.require_daemon()
    monkeypatch.setattr("work4me.opencode.shutil.which", lambda _: "/usr/bin/true")
    return request, settings


def _mount(argv):
    mount = argv[argv.index("--mount") + 1]
    return Path(mount.removeprefix("type=bind,src=").removesuffix(",dst=/workspace"))


def _text(output):
    return 0, json.dumps({"type": "text", "part": {"text": output}}).encode(), b""


def _agent(argv):
    """(edit, workspace, inputs) for an OpenCode call."""
    edit = "--bind" in argv[argv.index("/input") + 1:argv.index("/workspace")]
    return edit, Path(argv[argv.index("/workspace") - 1]), Path(argv[argv.index("/input") - 1])


class Job:
    def __init__(self, repo, workdir, request, settings):
        self.store = Store(workdir / "opencode.db")
        self.metadata = settings.job_settings()
        self.common = str(repo.path / ".git")
        self.submit(request)
        self.runner = JobRunner(self.store, OpenCodeExecutor(settings), self.metadata)

    async def attempt(self, job_no=1):
        await self.runner._run_attempt(self.store.claim_next(self.metadata))
        return self.store.snapshot(job_no)

    def submit(self, request):
        self.store.create_job(request, self.common, submit_fingerprint(request, self.common), self.metadata)

    def retry(self, request_id):
        self.store.accept_retry(parse_request({"version": 1, "op": "retry", "jobId": "j1", "requestId": request_id}),
                                request_id)

    def messages(self):
        return [e["message"] for e in self.store.read_follow(1, 0, 500)[0]]


def test_review_approves_every_ac_then_commits_then_checks_and_fixes(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    calls = []
    prompts = []
    checks_seen = []
    branch_at_first_check = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, inputs = _agent(argv)
            prompts.append(argv[-1])
            if not edit:
                calls.append("review")
                return _text(APPROVED)
            calls.append("implement")
            if calls.count("implement") == 1:
                # Adds a dependency and hand-edits the lock file, as an agent without npm would.
                (workspace / "package.json").write_text(
                    PACKAGE.replace('"scripts"', '"devDependencies": {"vitest": "^3"}, "scripts"'))
                (workspace / "package-lock.json").write_text('{"broken": true}\n')
                (workspace / "feature.ts").write_text("export const x = 1\n")
            else:
                checks_seen.append((inputs / "checks.md").read_text())
                (workspace / "feature.ts").write_text("export const x: number = 1\n")
            return _text("Done")
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        where = _mount(argv)
        if not branch_at_first_check:
            branch_at_first_check.append(git("branch", "--list", "work4me/j1", cwd=repo.path))
        if "--package-lock-only" in argv:
            calls.append("lock")
            assert "vitest" in (where / "package.json").read_text()
            (where / "package-lock.json").write_text('{"regenerated": "vitest"}\n')
            return 0, b"", b""
        if "ci" in argv:
            calls.append("ci")
            (where / "node_modules").mkdir()
            return 0, b"", b""
        calls.append(f"{'check' if where.name.startswith('check-') else 'final'}-{argv[-1]}")
        if argv[-1] == "lint" and "x: number" not in (where / "feature.ts").read_text():
            return 1, b"feature.ts:1 missing type annotation\n", b""
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            reviewed, tested = final["result"]["reviewedCommit"], final["result"]["commit"]
            # The AC review came first and nothing ran in a container before it.
            assert calls[:2] == ["implement", "review"]
            # The reviewed change was on the branch before any check started.
            assert branch_at_first_check == ["work4me/j1"]
            # Commit 1 is what the review approved, lock file as the agent left it.
            assert git("show", f"{reviewed}:package-lock.json", cwd=repo.path) == '{"broken": true}'
            assert git("show", f"{reviewed}:feature.ts", cwd=repo.path) == "export const x = 1"
            # Commit 2 adds the regenerated lock file and the check fix, and the branch moved to it.
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == tested
            assert git("rev-parse", f"{tested}^", cwd=repo.path) == reviewed
            assert git("show", f"{tested}:package-lock.json", cwd=repo.path) == '{"regenerated": "vitest"}'
            assert git("show", f"{tested}:feature.ts", cwd=repo.path) == "export const x: number = 1"
            assert "1 check-fix turn(s)" in git("log", "-1", "--format=%B", tested, cwd=repo.path)
            assert calls.count("review") == 2 and calls.count("implement") == 2
            assert final["repairRoundsUsed"] == 1
            assert calls.count("lock") == 1
            # The checks install once and reuse it after the fix; the final tests install again.
            assert calls.count("ci") == 2
            assert calls.count("final-lint") == calls.count("final-build") == 1
            assert "do not edit package-lock.json" in prompts[0]
            assert "never change the version of a dependency" in prompts[0]
            assert "do not judge the lock file" in prompts[1]
            assert "review already approved" in prompts[2] and "Read /input/checks.md" not in prompts[0]
            assert "feature.ts:1 missing type annotation" in checks_seen[0]
            assert "package-lock.json: regenerated from package.json" in checks_seen[0]
            messages = job.messages()
            assert any("review round 1 of 3" in m for m in messages)
            assert any(f"Check-fix turn 1 of {CHECK_FIX_ROUNDS}" in m for m in messages)
            assert any(m.startswith("Published the reviewed change to work4me/j1") for m in messages)
            assert job.store.snapshot(1)["reviewedCommit"] == reviewed
        finally:
            job.store.close()

    asyncio.run(run())


def test_repair_budget_and_candidate_survive_a_setup_failure(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    calls = []
    build_turns = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, _ = _agent(argv)
            calls.append("implement" if edit else "review")
            if not edit:
                return _text(APPROVED)
            (workspace / "feature.ts").write_text(f"turn {calls.count('implement')}\n")
            return _text("Done")
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        where = _mount(argv)
        if "ci" in argv:
            (where / "node_modules").mkdir()
            return 0, b"", b""
        if argv[-1] == "build":
            turn = (where / "feature.ts").read_text().strip()
            build_turns.append(turn)
            if turn == "turn 2" and build_turns.count(turn) == 1:
                return 125, b"", b"Docker temporarily unavailable"
            return 2, b"", b"error TS2322\n"
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            assert failed["state"] == "failed" and failed["error"]["kind"] == "setup"
            assert failed["repairRoundsUsed"] == 1 and failed["retryable"]
            reviewed = failed["reviewedCommit"]
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == reviewed
            assert git("show", f"{reviewed}:feature.ts", cwd=repo.path) == "turn 1"
            assert "error TS2322" in (workdir / "j1-attempt-1-checks.md").read_text()

            job.store.close()
            job.store = Store(workdir / "opencode.db")
            job.runner = JobRunner(job.store, OpenCodeExecutor(settings), job.metadata)
            job.retry("retry-1")
            exhausted = await job.attempt()
            assert exhausted["state"] == "failed" and exhausted["error"]["kind"] == "checks", exhausted
            assert not exhausted["retryable"] and exhausted["repairRoundsUsed"] == CHECK_FIX_ROUNDS
            assert build_turns[:3] == ["turn 1", "turn 2", "turn 2"]
            assert calls.count("review") == 1
            assert calls.count("implement") == 1 + CHECK_FIX_ROUNDS
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == reviewed
            assert git("show", f"{exhausted['error']['details']['candidate']}:feature.ts",
                       cwd=repo.path) == f"turn {1 + CHECK_FIX_ROUNDS}"
        finally:
            job.store.close()

    asyncio.run(run())


def test_correcting_a_test_env_value_retries_without_a_repair(repo, workdir, monkeypatch):
    _, settings = _setup(repo, workdir, monkeypatch)
    settings.config_path.parent.mkdir(parents=True)
    settings.config_path.write_text("WORK4ME_OPENCODE_TESTS=true\n")
    settings = load_settings({
        "WORK4ME_RUNNER": "opencode",
        "WORK4ME_STATE_DIR": str(workdir),
        "WORK4ME_CODING_MODEL": "openai/test-model",
    }, settings.config_path)
    request = parse_request(submit_request(repo, "env-1", testProfile="node-npm", testEnvRef="billing",
                                           unit=["npm", "run", "lint"], integration=["npm", "run", "build"],
                                           specMd="# Specification\n- AC-1 Export\n"))
    env_dir = settings.config_path.parent / "test-env"
    env_dir.mkdir()
    source = env_dir / "billing.env"
    source.write_text("BILLING_MODE=\n")
    agents = []
    commands = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            assert "BILLING_MODE" not in " ".join(argv)
            edit, workspace, _ = _agent(argv)
            agents.append("implement" if edit else "review")
            if edit:
                (workspace / "feature.ts").write_text("export const x = 1\n")
                return _text("Done")
            return _text(APPROVED)
        commands.append(argv[-1])
        if argv[1] == "image" or "ci" in argv:
            assert "--env-file" not in argv
            return 0, b"sha256:image", b""
        environment = Path(argv[argv.index("--env-file") + 1])
        assert environment.read_text() == "BILLING_MODE=sandbox\n"
        assert environment.stat().st_mode & 0o777 == 0o600
        assert not environment.is_relative_to(_mount(argv))
        assert not (_mount(argv) / environment.name).exists()
        return 0, b"mode=sandbox", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            assert failed["state"] == "failed" and failed["retryable"] is True
            assert failed["stage"] == "test"
            assert failed["error"]["kind"] == "setup"
            assert failed["error"]["details"] == {"testEnvRef": "billing", "missingVariables": ["BILLING_MODE"]}
            assert failed["repairRoundsUsed"] == 0
            reviewed = failed["reviewedCommit"]
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == reviewed
            assert commands == [settings.node_image]

            source.write_text("BILLING_MODE=sandbox\n")
            job.retry("retry-env")
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert final["result"]["unit"] == final["result"]["integration"] == "passed"
            assert final["result"]["reviewedCommit"] == reviewed
            assert final["result"]["reviewFile"] == str(workdir / "j1-attempt-1-review.md")
            assert final["repairRoundsUsed"] == 0
            assert agents == ["implement", "review"]
            assert commands.count("lint") == commands.count("build") == 2
            result = final["result"]
            receipts = job.store.suite_receipts(1, 2, result["testExecutionId"])
            assert {r["suite"] for r in receipts} == {"unit", "integration"}
            for receipt in receipts:
                assert receipt["phase"] == "final" and receipt["revision"] == result["commit"]
                assert receipt["profileDigest"] == result["profileDigest"]
                assert receipt["output"] == "mode=[redacted]" and receipt["testEnvRef"] == "billing"
                assert receipt["elapsedMs"] >= 0 and receipt["exitCode"] == 0
            assert git("rev-parse", f"{final['result']['commit']}^", cwd=repo.path) == reviewed
        finally:
            job.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("stalls", [False, True])
def test_final_failure_feeds_repair_and_tests_exact_delivery(repo, workdir, monkeypatch, stalls):
    request, settings = _setup(repo, workdir, monkeypatch)
    edits = []
    calls = []
    final_shas = []
    repair_reviews = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, inputs = _agent(argv)
            if not edit:
                if "/input/repair.diff" in argv[-1]:
                    repair_reviews.append((inputs / "repair.diff").read_text())
                return _text(APPROVED)
            if edits:
                assert "Final integration" in (inputs / "checks.md").read_text()
                assert "integration assertion failed" in (inputs / "check-history.md").read_text()
                if len(edits) > 1:
                    assert "Changes from repair turn 1" in (inputs / "check-history.md").read_text()
            edits.append(True)
            if len(edits) == 1:
                (workspace / "feature.ts").write_text("draft\n")
            elif not stalls:
                (workspace / "feature.ts").write_text("fixed\n")
            return _text("Done")
        if argv[1] == "image" or "ci" in argv:
            return 0, b"sha256:image", b""
        where = _mount(argv)
        if where.name.startswith("check-"):
            calls.append(argv[-1])
        else:
            final_shas.append(git("rev-parse", "HEAD", cwd=where))
            if argv[-1] == "build" and (where / "feature.ts").read_text() == "draft\n":
                return 1, b"integration assertion failed", b""
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            result = await job.attempt()
            assert calls[:4] == ["lint", "build", "build", "lint"]
            assert len(set(final_shas[:4])) == 1
            if stalls:
                assert result["state"] == "failed" and "stalled" in result["error"]["message"], result
                assert result["repairRoundsUsed"] == 2
                assert result["reviewedCommit"] == git("rev-parse", "work4me/j1", cwd=repo.path)
            else:
                assert result["state"] == "complete", result
                assert result["repairRoundsUsed"] == 1
                assert len(repair_reviews) == 1 and "+fixed" in repair_reviews[0]
                assert final_shas[-2:] == [result["result"]["commit"]] * 2
        finally:
            job.store.close()

    asyncio.run(run())


def test_lock_regeneration_falls_back_to_legacy_peer_deps(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    attempts = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, _ = _agent(argv)
            if not edit:
                return _text(APPROVED)
            (workspace / "package.json").write_text(
                PACKAGE.replace('"scripts"', '"devDependencies": {"jsdom": "^26"}, "scripts"'))
            return _text("Done")
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        where = _mount(argv)
        if "--package-lock-only" in argv:
            attempts.append("--legacy-peer-deps" in argv)
            if "--legacy-peer-deps" not in argv:
                return 1, b"", b"npm error Cannot read properties of null (reading 'edgesOut')\n"
            (where / "package-lock.json").write_text('{"legacy": true}\n')
            return 0, b"", b""
        if "ci" in argv:
            (where / "node_modules").mkdir()
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert attempts == [False, True]
            assert git("show", "work4me/j1:package-lock.json", cwd=repo.path) == '{"legacy": true}'
            assert "with --legacy-peer-deps" in (workdir / "j1-attempt-1-checks.md").read_text()
        finally:
            job.store.close()

    asyncio.run(run())


def test_explicit_bypass_goes_from_ac_review_to_success_without_testing(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    settings = replace(settings, opencode_tests=False)
    calls = []

    async def execution(*argv, timeout):
        assert argv[0] == "bwrap", f"nothing but OpenCode runs while testing is bypassed: {argv[:2]}"
        edit, workspace, _ = _agent(argv)
        calls.append("implement" if edit else "review")
        if edit:
            (workspace / "feature.ts").write_text("export const x = 1\n")
            return _text("Done")
        return _text(APPROVED)

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert calls == ["implement", "review"]
            assert final["result"]["unit"] == final["result"]["integration"] == "bypassed"
            assert "testExecutionId" not in final["result"] and "profileDigest" not in final["result"]
            assert final["result"]["acCoverage"] == ["AC-1"]
            tested = final["result"]["commit"]
            assert git("rev-parse", f"{tested}^", cwd=repo.path) == final["result"]["reviewedCommit"]
            assert "Work4Me tests bypassed for j1" in git("log", "-1", "--format=%B", tested, cwd=repo.path)
        finally:
            job.store.close()

    asyncio.run(run())


def test_ac_check_passes_when_every_ac_is_covered_even_if_the_reviewer_rejects(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    settings = replace(settings, opencode_tests=False)
    calls = []

    async def execution(*argv, timeout):
        edit, workspace, _ = _agent(argv)
        calls.append("implement" if edit else "review")
        if edit:
            (workspace / "feature.ts").write_text("export const x = 1\n")
            return _text("Done")
        return _text("The plan's test suite is thinner than asked.\nCOVERED: AC-1\nVERDICT: REJECTED")

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert calls == ["implement", "review"]
            assert final["result"]["acCoverage"] == ["AC-1"]
            assert final["result"]["reviewVerdict"] == "rejected"
            review = (workdir / "j1-attempt-1-review.md").read_text()
            assert "thinner than asked" in review and "so the AC check passed" in review
            assert final["result"]["reviewFile"] == str(workdir / "j1-attempt-1-review.md")
            # The reviewer's findings travel with the committed change.
            reviewed = final["result"]["reviewedCommit"]
            assert "thinner than asked" in git("show", f"{reviewed}:.e2e/implement/spec.md", cwd=repo.path)
        finally:
            job.store.close()

    asyncio.run(run())


def test_a_cancelled_ac_does_not_block_the_ac_check(repo, workdir, monkeypatch):
    _, settings = _setup(repo, workdir, monkeypatch)
    request = parse_request(submit_request(repo, "cancelled-ac", testProfile="node-npm", testEnvRef=None,
                                           unit=["npm", "run", "lint"], integration=["npm", "run", "build"],
                                           specMd="# Specification\n- AC-1 Export\n- AC-15 [obsolete; reason: The "
                                                  "requester accepts it]: Given isInUse\n- AC-2 Undo, as AC-15 did\n"))
    settings = replace(settings, opencode_tests=False)
    prompts = []

    async def execution(*argv, timeout):
        edit, workspace, _ = _agent(argv)
        if edit:
            (workspace / "feature.ts").write_text(f"turn {len(prompts)}\n")
            return _text("Done")
        prompts.append(argv[-1])
        return _text("AC-2 is missing.\nCOVERED: AC-1\nVERDICT: REJECTED" if len(prompts) == 1
                     else "Good.\nCOVERED: AC-1, AC-15, AC-2\nVERDICT: APPROVED")

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert final["result"]["acCoverage"] == ["AC-1", "AC-2"]
            assert ("AC check round 1 of 3 failed: covered AC-1; missing AC-2; reviewer verdict rejected"
                    in job.messages())
            assert all("obsolete and out of scope: AC-15." in prompt for prompt in prompts)
        finally:
            job.store.close()

    asyncio.run(run())


def test_a_spec_without_ac_ids_still_needs_the_reviewers_approval(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    request = parse_request(submit_request(repo, "no-acs", testProfile="node-npm", testEnvRef=None,
                                           unit=["npm", "run", "lint"], integration=["npm", "run", "build"],
                                           specMd="# Specification\nExport invoices as CSV.\n"))
    settings = replace(settings, opencode_tests=False)
    reviews = []

    async def execution(*argv, timeout):
        edit, workspace, _ = _agent(argv)
        if edit:
            (workspace / "feature.ts").write_text(f"turn {len(reviews)}\n")
            return _text("Done")
        reviews.append(argv)
        return _text("COVERED: none\nVERDICT: REJECTED" if len(reviews) == 1 else "Fine.\nCOVERED: none\nVERDICT: APPROVED")

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert len(reviews) == 2
            assert final["result"]["reviewVerdict"] == "approved"
        finally:
            job.store.close()

    asyncio.run(run())


def test_a_failed_ac_check_names_the_missing_criteria_with_details(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    request = parse_request(submit_request(repo, "missing-acs", testProfile="node-npm", testEnvRef=None,
                                           unit=["npm", "run", "lint"], integration=["npm", "run", "build"],
                                           specMd="# Specification\n- AC-1 Export\n- AC-2 Retry\n- AC-3 Undo\n"))
    reviews = []

    async def execution(*argv, timeout):
        if argv[0] == "docker":
            return 0, b"sha256:image", b""
        edit, workspace, _ = _agent(argv)
        if edit:
            (workspace / "feature.ts").write_text("export const x = 1\n")
            return _text("Done")
        reviews.append(argv)
        return _text("AC-2 is missing when the export fails.\nThe header is fine.\n\n"
                     f"Notes from round {len(reviews)}.\n"
                     "COVERED: AC-1\nVERDICT: REJECTED")

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "failed" and final["retryable"] is True
            error = final["error"]
            assert error["kind"] == "review"
            assert error["message"].startswith("AC check failed after 3 review rounds: AC-2, AC-3 not covered "
                                               "(covered: AC-1). Reviewer: AC-2 is missing when the export fails. "
                                               "The header is fine. Full review: ")
            details = error["details"]
            assert details["missingCriteria"] == ["AC-2", "AC-3"] and details["coveredCriteria"] == ["AC-1"]
            assert details["reviewerVerdict"] == "rejected"
            assert details["reviewFile"] == str(workdir / "j1-attempt-1-review.md")
            assert [r["missing"] for r in details["roundHistory"]] == [["AC-2", "AC-3"]] * 3
            # Every round keeps its own review, and reviewFile holds the last one.
            files = [Path(r["reviewFile"]) for r in details["roundHistory"]]
            assert files == [workdir / f"j1-attempt-1-review-round-{n}.md" for n in (1, 2, 3)]
            assert all(f"Notes from round {n}." in path.read_text() for n, path in enumerate(files, 1))
            assert Path(details["reviewFile"]).read_text() == files[-1].read_text()
            messages = job.messages()
            assert ("AC check round 1 of 3 failed: covered AC-1; missing AC-2, AC-3; reviewer verdict rejected"
                    in messages)
            assert messages[-1].startswith("Failed (review, retryable): AC check failed after 3 review rounds")
        finally:
            job.store.close()

    asyncio.run(run())


def _saved_rounds(repo):
    return git("for-each-ref", "--format=%(objectname)", "refs/work4me/reviews", cwd=repo.path).split()


def test_a_retry_after_a_failed_review_continues_from_the_last_round(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    settings = replace(settings, opencode_tests=False)
    seen = []
    reviews = []

    async def execution(*argv, timeout):
        edit, workspace, inputs = _agent(argv)
        if edit:
            feature = workspace / "feature.ts"
            before = feature.read_text() if feature.exists() else ""
            seen.append((before, (inputs / "review.md").read_text() if (inputs / "review.md").exists() else None))
            feature.write_text(f"{before}turn {len(seen)}\n")
            return _text("Done")
        reviews.append((inputs / "changes.diff").read_text())
        return _text(f"Finding {len(reviews)}.\nCOVERED: none\nVERDICT: REJECTED" if len(reviews) < 4 else APPROVED)

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            assert failed["state"] == "failed" and failed["error"]["kind"] == "review"
            # The saved round is not a candidate and passed no review.
            assert job.store.git_candidate(1) is None and job.store.reviewed_commit(1) is None
            [saved] = _saved_rounds(repo)
            assert git("rev-parse", f"{saved}^", cwd=repo.path) == repo.sha
            assert git("branch", "--list", "work4me/j1", cwd=repo.path) == ""

            job.retry("retry-1")
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert seen[0] == ("", None)
            before, review = seen[3]
            assert before == "turn 1\nturn 2\nturn 3\n" and "Finding 3." in review
            # The review still covers the whole change against the submitted base.
            assert all(f"+turn {n}" in reviews[3] for n in (1, 2, 3, 4))
            assert git("rev-parse", f"{final['result']['reviewedCommit']}^", cwd=repo.path) == repo.sha
            assert f"Continuing from the code and review j1 saved at {saved}" in job.messages()
            assert _saved_rounds(repo) == []
        finally:
            job.store.close()

    asyncio.run(run())


def test_open_blocking_findings_fail_the_review_until_they_are_fixed(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    settings = replace(settings, opencode_tests=False)
    covered = "\nCOVERED: AC-1\nVERDICT: "
    answers = [
        "BLOCKING [data loss]: Deleting a draft removes the order.\nNOTE: The header is long." + covered + "APPROVED",
        "F1: NOT FIXED\nBLOCKING [AC-1]: The export drops the last row." + covered + "REJECTED",
        "F1: NOT FIXED\nF2: FIXED\nNOTE: The log has a typo." + covered + "APPROVED",
        # The retry: only a new minor finding is left.
        "F1: FIXED\nNOTE: The test name is vague." + covered + "REJECTED",
    ]
    prompts = []
    latest = []
    turns = []

    async def execution(*argv, timeout):
        edit, workspace, inputs = _agent(argv)
        if edit:
            turns.append(argv[-1])
            (workspace / f"turn-{len(turns)}.ts").write_text("export {}\n")
            return _text("Done")
        prompts.append(argv[-1])
        path = inputs / "latest.diff"
        latest.append(path.read_text() if path.exists() else None)
        return _text(answers[len(prompts) - 1])

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            error = failed["error"]
            assert failed["state"] == "failed" and error["kind"] == "review" and failed["retryable"]
            assert error["message"].startswith("Review failed after 3 rounds: blocking findings are still open. "
                                               "Reviewer: F1 [data loss] Deleting a draft removes the order. Full")
            details = error["details"]
            assert details["check"] == "blocking_findings" and details["missingCriteria"] == []
            assert [f["id"] for f in details["openFindings"]] == ["F1"]
            assert details["notes"] == ["The header is long.", "The log has a typo."]
            assert [[(f["id"], f["status"]) for f in r["findings"]] for r in details["roundHistory"]] == [
                [("F1", "open")], [("F1", "not fixed"), ("F2", "open")], [("F1", "not fixed"), ("F2", "fixed")]]
            assert ("AC check round 1 of 3 failed: covered AC-1; missing none; reviewer verdict approved; "
                    "open findings F1") in job.messages()

            job.retry("retry-1")
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert ["findings open: F1." in p for p in prompts] == [False, True, False, True]
            assert "findings open: F1, F2." in prompts[2]
            # Later rounds look at the last changes. The first round of an attempt reviews everything.
            assert ["/input/latest.diff" in p for p in prompts] == [False, True, True, False]
            assert "turn-3.ts" in latest[2] and "turn-2.ts" not in latest[2]
            assert "open blocking findings first" in turns[3] and "open blocking findings first" not in turns[0]
            review = Path(final["result"]["reviewFile"]).read_text()
            assert "- F1 (fixed): [data loss] Deleting a draft removes the order." in review
            assert all(f"- {note}" in review for note in (
                "The header is long.", "The log has a typo.", "The test name is vague."))
        finally:
            job.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("overrides, continues", [
    ({"resumeReview": True}, True),
    ({}, False),
    ({"resumeReview": True, "specMd": "# Specification\n- AC-1 Export as CSV\n"}, False),
])
def test_a_new_job_continues_only_when_asked_and_only_for_the_same_spec(repo, workdir, monkeypatch, overrides, continues):
    request, settings = _setup(repo, workdir, monkeypatch)
    started_from = []
    reviews = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, _ = _agent(argv)
            if not edit:
                reviews.append(argv)
                return _text(APPROVED)
            feature = workspace / "feature.ts"
            started_from.append(feature.read_text() if feature.exists() else "")
            feature.write_text(f"{started_from[-1]}turn {len(started_from)}\n")
            return _text("Done")
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        if "ci" in argv:
            (_mount(argv) / "node_modules").mkdir()
            return 0, b"", b""
        # Docker fails the first job after its review has passed.
        return (125, b"", b"Docker unavailable") if len(started_from) == 1 else (0, b"", b"")

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            assert failed["error"]["kind"] == "setup" and failed["reviewedCommit"]
            fields = {"testProfile": "node-npm", "testEnvRef": None, "unit": ["npm", "run", "lint"],
                      "integration": ["npm", "run", "build"], "specMd": "# Specification\n- AC-1 Export\n"}
            job.submit(parse_request(submit_request(repo, "second", **{**fields, **overrides})))
            final = await job.attempt(2)
            assert final["state"] == "complete", final
            assert started_from == ["", "turn 1\n" if continues else ""]
            # The second job had its own review and ran both suites.
            assert len(reviews) == 2 and final["result"]["unit"] == final["result"]["integration"] == "passed"
        finally:
            job.store.close()

    asyncio.run(run())


@pytest.mark.skipif(os.getenv("WORK4ME_DOCKER_TEST") != "1", reason="requires Docker and node:22-bookworm-slim")
def test_real_docker_repair_and_delivery(repo, workdir, monkeypatch):
    _, settings = _setup(repo, workdir, monkeypatch)
    request = parse_request(submit_request(
        repo, "docker-repair", testProfile="node-npm", testEnvRef=None,
        unit=["npm", "test"], integration=["npm", "run", "integration"],
        specMd="# Specification\n- AC-1 Return 42\n",
    ))
    reviews = []

    async def agent(self, profile, workspace, inputs, *, edit, prompt):
        if not edit:
            reviews.append(prompt)
            return APPROVED
        source = workspace / "answer.js"
        if not source.exists():
            (workspace / "package.json").write_text(json.dumps({"name": "app", "scripts": {
                "test": "node -e \"require('assert').strictEqual(require('./answer'), 42)\"",
                "integration": "node -e \"require('assert').strictEqual(require('./answer') + 1, 43)\"",
            }}))
            source.write_text("module.exports = 41\n")
        else:
            assert "AssertionError" in (inputs / "checks.md").read_text()
            source.write_text("module.exports = 42\n")
        return "Done"

    monkeypatch.setattr(OpenCodeExecutor, "_agent", agent)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            result = final["result"]
            assert result["unit"] == result["integration"] == "passed"
            assert final["repairRoundsUsed"] == 1 and len(reviews) == 2
            head = git("rev-parse", "work4me/j1", cwd=repo.path)
            assert head == result["commit"] == result["testedCommit"]
            records = [json.loads(row[0]) for row in job.store._db.execute("SELECT receipt_json FROM suite_receipts")]
            staged = [r for r in records if r["phase"] == "staged"]
            assert len(staged) == 4 and any(r["exitCode"] != 0 for r in staged)
            # Lockfile synchronization precedes the first check. Its tree is a private
            # candidate, which can already differ from the reviewed parent.
            trees = git("for-each-ref", "--format=%(tree)", "refs/work4me/candidates/", cwd=repo.path).splitlines()
            assert len(set(trees)) == 2 and {r["revision"] for r in staged} == set(trees)
            delivered_tree = git("rev-parse", f"{head}^{{tree}}", cwd=repo.path)
            assert {r["suite"] for r in staged if r["revision"] == delivered_tree and r["exitCode"] == 0} == {
                "unit", "integration",
            }
            assert result["testExecutionId"] not in {r["executionId"] for r in staged}
            receipts = job.store.suite_receipts(1, 1, result["testExecutionId"])
            assert {r["suite"] for r in receipts} == {"unit", "integration"}
            assert all(r["revision"] == head and r["exitCode"] == 0 for r in receipts)
            assert git("show", f"{head}:answer.js", cwd=repo.path) == "module.exports = 42"
            assert git("show", f"{head}^:answer.js", cwd=repo.path) == "module.exports = 41"
            for suite in ("unit", "integration"):
                assert f"{suite} command passed on {head}" in job.messages()
        finally:
            job.store.close()

    asyncio.run(run())


def test_stale_base_lock_and_peer_resolution_do_not_consume_repairs(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    installs = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, _ = _agent(argv)
            if edit:
                (workspace / "feature.ts").write_text("export const x = 1\n")
            return _text(APPROVED)
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        where = _mount(argv)
        if "--package-lock-only" in argv:
            (where / "package-lock.json").write_text('{"synced": true}\n')
        if "ci" in argv:
            installs.append("--legacy-peer-deps" in argv)
            if (where / "package-lock.json").read_text() == LOCK:
                return 1, b"", b"npm error package.json and package-lock.json must be in sync"
            if not installs[-1]:
                return 1, b"", b"npm error code ERESOLVE"
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert final["repairRoundsUsed"] == 0
            assert installs == [False, False, True, False, True]
            assert git("show", "work4me/j1:package-lock.json", cwd=repo.path) == '{"synced": true}'
        finally:
            job.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("scenario", ["rejected", "inconsistent"])
def test_unverified_repairs_never_advance_reviewed_branch(repo, workdir, monkeypatch, scenario):
    request, settings = _setup(repo, workdir, monkeypatch)
    failures = []
    reviews = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, inputs = _agent(argv)
            if not edit:
                if "/input/repair.diff" in argv[-1]:
                    reviews.append((inputs / "repair.diff").read_text())
                    return _text("Regression in AC-1\nVERDICT: REJECTED")
                return _text(APPROVED)
            source = workspace / "feature.ts"
            if source.exists():
                if reviews:
                    assert "Regression in AC-1" in (inputs / "checks.md").read_text()
                (workspace / ".e2e/implement/spec.md").unlink()
                source.write_text("fixed\n")
            else:
                source.write_text("draft\n")
            return _text("Done")
        if argv[1] == "image" or "ci" in argv:
            return 0, b"sha256:image", b""
        where = _mount(argv)
        assert (where / ".e2e/implement/spec.md").is_file()
        if scenario == "inconsistent" and where.name == "unit":
            failures.append(True)
            return 1, f"assertion {len(failures)} failed".encode(), b""
        if scenario == "rejected":
            assert where.name.startswith("check-")
            if (where / "feature.ts").read_text() == "draft\n":
                return 1, b"needs repair", b""
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            final = await job.attempt()
            assert final["state"] == "failed", final
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == final["reviewedCommit"]
            if scenario == "rejected":
                assert reviews and final["error"]["kind"] == "repair_review", final
                assert not final["retryable"] and "stalled" in final["error"]["message"]
            else:
                assert len(failures) == 2 and final["retryable"], final
                assert final["repairRoundsUsed"] == 0
                assert "changed across clean runs" in final["error"]["message"]
        finally:
            job.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("field,value", [
    ("revision", "wrong-sha"), ("testProfile", "other"), ("profileDigest", "wrong"),
    ("image", "other-image"), ("suite", "unit"), ("command", ["other"]),
    ("phase", "staged"), ("exitCode", 1), ("executionId", "other"),
    ("testEnvRef", "other"), ("missing", None), ("changed_before_publish", None),
])
def test_mismatched_receipts_block_delivery(repo, workdir, monkeypatch, field, value):
    request, settings = _setup(repo, workdir, monkeypatch)

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit, workspace, _ = _agent(argv)
            if edit:
                (workspace / "feature.ts").write_text("export const x = 1\n")
            return _text(APPROVED)
        return 0, b"sha256:image", b""

    monkeypatch.setattr("work4me.opencode._process", execution)
    job = Job(repo, workdir, request, settings)
    read = job.store.suite_receipts
    reads = []

    def altered(*args):
        receipts = read(*args)
        reads.append(args)
        if field == "changed_before_publish" and len(reads) == 1:
            return receipts
        if field in ("missing", "changed_before_publish"):
            return receipts[:1]
        next(r for r in receipts if r["suite"] == "integration")[field] = value
        return receipts

    monkeypatch.setattr(job.store, "suite_receipts", altered)
    try:
        final = asyncio.run(job.attempt())
        assert final["state"] == "failed" and final["error"]["kind"] == "verification", final
        assert final["repairRoundsUsed"] == 0 and final["retryable"]
        assert git("rev-parse", "work4me/j1", cwd=repo.path) == final["reviewedCommit"]
        assert final["checkpoint"] == ("tests_passed" if field == "changed_before_publish" else "candidate_committed")
    finally:
        job.store.close()


def test_a_step_cut_at_the_output_token_limit_fails_with_that_reason(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    limits = []

    async def execution(*argv, timeout):
        if argv[0] == "docker":
            return 0, b"sha256:image", b""
        limits.append(argv[argv.index("OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX") + 1])
        # The model wrote a note, then its last step ended at the limit without an edit.
        events = ({"type": "text", "part": {"text": "I will read the files first."}},
                  {"type": "step_finish", "part": {"reason": "length"}})
        return 0, "\n".join(json.dumps(event) for event in events).encode(), b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            assert failed["state"] == "failed"
            assert failed["error"]["kind"] == "agent"
            assert "reached its output token limit" in failed["error"]["message"]
            assert limits == [str(OUTPUT_TOKEN_MAX)]
        finally:
            job.store.close()

    asyncio.run(run())


def test_first_use_pulls_missing_default_once(repo, workdir, monkeypatch):
    _, settings = _setup(repo, workdir, monkeypatch)
    calls = []

    async def execution(*argv, timeout):
        calls.append(argv[1])
        assert argv[-1] == settings.node_image
        if len(calls) == 1:
            return 1, b"", b"Error response from daemon: No such image: node:22-bookworm-slim"
        if argv[1] == "pull":
            return 0, b"downloaded", b""
        return 0, b"sha256:cached\n", b""

    monkeypatch.setattr("work4me.opencode._process", execution)
    executor = OpenCodeExecutor(settings)
    assert asyncio.run(executor._image_id()) == "sha256:cached"
    assert asyncio.run(executor._image_id()) == "sha256:cached"
    assert calls == ["image", "pull", "image", "image"]


@pytest.mark.parametrize("custom,diagnostic,expected", [
    (False, b"permission denied", ["image"]),
    (True, b"No such image", ["image"]),
    (False, b"No such image", ["image", "pull"]),
])
def test_image_setup_failure_precedes_coding(repo, workdir, monkeypatch, custom, diagnostic, expected):
    request, settings = _setup(repo, workdir, monkeypatch)
    if custom:
        settings = replace(settings, node_image="private/local:test")
    calls = []

    async def execution(*argv, timeout):
        calls.append(argv[1])
        return 1, b"", diagnostic if argv[1] == "image" else b"registry unavailable"

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            assert failed["error"]["kind"] == "setup"
            assert calls == expected
            detail = "registry unavailable" if "pull" in expected else diagnostic.decode()
            assert detail in failed["error"]["message"]
        finally:
            job.store.close()

    asyncio.run(run())
