"""The OpenCode runner's order: AC review, the reviewed commit on the branch, then checks and tests."""

import asyncio
import json
from pathlib import Path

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
        common = str(repo.path / ".git")
        self.store.create_job(request, common, submit_fingerprint(request, common), self.metadata)
        self.runner = JobRunner(self.store, OpenCodeExecutor(settings), self.metadata)

    async def attempt(self):
        await self.runner._run_attempt(self.store.claim_next(self.metadata))
        return self.store.snapshot(1)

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
            assert calls.count("review") == 1 and calls.count("implement") == 2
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
            assert any("Check-fix turn 1 of 3" in m for m in messages)
            assert any(m.startswith("Published the reviewed change to work4me/j1") for m in messages)
            assert job.store.snapshot(1)["reviewedCommit"] == reviewed
        finally:
            job.store.close()

    asyncio.run(run())


def test_failing_checks_keep_the_reviewed_change_and_a_retry_starts_from_it(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    calls = []
    build_passes = []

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
        if argv[-1] == "build" and not build_passes:
            return 2, b"", b"error TS2322\n"
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        job = Job(repo, workdir, request, settings)
        try:
            failed = await job.attempt()
            assert failed["state"] == "failed" and failed["error"]["kind"] == "checks"
            assert "The reviewed change is on work4me/j1" in failed["error"]["message"]
            reviewed = failed["reviewedCommit"]
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == reviewed
            assert git("show", f"{reviewed}:feature.ts", cwd=repo.path) == "turn 1"
            assert calls.count("review") == 1
            assert calls.count("implement") == 1 + CHECK_FIX_ROUNDS
            assert "error TS2322" in (workdir / "j1-attempt-1-checks.md").read_text()

            # A retry starts testing from the reviewed commit: no new implementation or review.
            build_passes.append(True)
            before = len(calls)
            job.retry("retry-1")
            final = await job.attempt()
            assert final["state"] == "complete", final
            assert calls[before:] == []
            tested = final["result"]["commit"]
            assert final["result"]["reviewedCommit"] == reviewed
            assert git("rev-parse", f"{tested}^", cwd=repo.path) == reviewed
            assert git("rev-parse", f"{tested}^{{tree}}", cwd=repo.path) == git("rev-parse", f"{reviewed}^{{tree}}", cwd=repo.path)
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == tested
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


def test_temporary_bypass_goes_from_ac_review_to_success_without_testing(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    monkeypatch.setattr("work4me.opencode.TEST_BYPASS", True)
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
            assert final["result"]["acCoverage"] == ["AC-1"]
            tested = final["result"]["commit"]
            assert git("rev-parse", f"{tested}^", cwd=repo.path) == final["result"]["reviewedCommit"]
            assert "Work4Me tests bypassed for j1" in git("log", "-1", "--format=%B", tested, cwd=repo.path)
        finally:
            job.store.close()

    asyncio.run(run())


def test_ac_check_passes_when_every_ac_is_covered_even_if_the_reviewer_rejects(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    monkeypatch.setattr("work4me.opencode.TEST_BYPASS", True)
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


def test_a_spec_without_ac_ids_still_needs_the_reviewers_approval(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    request = parse_request(submit_request(repo, "no-acs", testProfile="node-npm", testEnvRef=None,
                                           unit=["npm", "run", "lint"], integration=["npm", "run", "build"],
                                           specMd="# Specification\nExport invoices as CSV.\n"))
    monkeypatch.setattr("work4me.opencode.TEST_BYPASS", True)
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
    monkeypatch.setattr("work4me.opencode.TEST_BYPASS", True)

    async def execution(*argv, timeout):
        edit, workspace, _ = _agent(argv)
        if edit:
            (workspace / "feature.ts").write_text("export const x = 1\n")
            return _text("Done")
        return _text("AC-2 is missing when the export fails.\nThe header is fine.\n\nOther notes.\n"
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
            messages = job.messages()
            assert ("AC check round 1 of 3 failed: covered AC-1; missing AC-2, AC-3; reviewer verdict rejected"
                    in messages)
            assert messages[-1].startswith("Failed (review, retryable): AC check failed after 3 review rounds")
        finally:
            job.store.close()

    asyncio.run(run())


def test_a_step_cut_at_the_output_token_limit_fails_with_that_reason(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    limits = []

    async def execution(*argv, timeout):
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
