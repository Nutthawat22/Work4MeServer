"""Work4Me's checks between implementation turns: lock regeneration, check-fix turns and their limit."""

import asyncio
import json
from pathlib import Path

from conftest import git, submit_request
from work4me.config import load_settings
from work4me.opencode import CHECK_FIX_ROUNDS, OpenCodeExecutor
from work4me.protocol import parse_request, submit_fingerprint
from work4me.runner import JobRunner
from work4me.store import Store

PACKAGE = '{"name": "app", "scripts": {"lint": "eslint .", "build": "tsc"}}\n'
LOCK = '{"name": "app", "lockfileVersion": 3, "packages": {}}\n'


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


async def _run_once(repo, workdir, request, settings):
    store = Store(workdir / "opencode.db")
    metadata = settings.job_settings()
    common = str(repo.path / ".git")
    store.create_job(request, common, submit_fingerprint(request, common), metadata)
    runner = JobRunner(store, OpenCodeExecutor(settings), metadata)
    await runner._run_attempt(store.claim_next(metadata))
    return store


def test_failed_check_goes_back_to_the_implementer_without_using_a_review_round(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    calls = []
    implement_prompts = []
    checks_seen = []
    review_prompts = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit = "--bind" in argv[argv.index("/input") + 1:argv.index("/workspace")]
            workspace = Path(argv[argv.index("/workspace") - 1])
            inputs = Path(argv[argv.index("/input") - 1])
            if edit:
                implement_prompts.append(argv[-1])
                calls.append("implement")
                if len(implement_prompts) == 1:
                    # Adds a dependency and hand-edits the lock file, as an agent without npm would.
                    (workspace / "package.json").write_text(PACKAGE.replace('"scripts"', '"devDependencies": {"vitest": "^3"}, "scripts"'))
                    (workspace / "package-lock.json").write_text('{"broken": true}\n')
                    (workspace / "feature.ts").write_text("export const x = 1\n")
                else:
                    checks_seen.append((inputs / "checks.md").read_text())
                    (workspace / "feature.ts").write_text("export const x: number = 1\n")
                return _text("Done")
            calls.append("review")
            review_prompts.append(argv[-1])
            assert not (inputs / "checks.md").exists()
            return _text("Looks right.\nCOVERED: AC-1\nVERDICT: APPROVED")
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        where = _mount(argv)
        if "--package-lock-only" in argv:
            calls.append("lock")
            assert "vitest" in (where / "package.json").read_text()
            (where / "package-lock.json").write_text('{"regenerated": "vitest"}\n')
            return 0, b"", b""
        if "ci" in argv:
            calls.append("ci")
            (where / "node_modules").mkdir()
            return 0, b"", b""
        if where.name.startswith("check-"):
            calls.append(f"check-{argv[-1]}")
            if argv[-1] == "lint" and "x: number" not in (where / "feature.ts").read_text():
                return 1, b"feature.ts:1 missing type annotation\n", b""
            return 0, b"", b""
        calls.append(argv[-1])
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        store = await _run_once(repo, workdir, request, settings)
        try:
            final = store.snapshot(1)
            assert final["state"] == "complete", final
            reviewed = final["result"]["reviewedCommit"]
            tested = final["result"]["commit"]
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == tested
            assert git("rev-parse", f"{tested}^", cwd=repo.path) == reviewed
            # Work4Me's regenerated lock file is what got reviewed and committed.
            assert git("show", f"{reviewed}:package-lock.json", cwd=repo.path) == '{"regenerated": "vitest"}'
            assert calls.count("lock") == 1
            # Two installs: the first checks, then the final tests. The second checks reuse the first install.
            assert calls.count("ci") == 2
            assert calls.count("implement") == 2 and calls.count("review") == 1
            assert "Read /input/checks.md" in implement_prompts[1]
            assert "do not edit package-lock.json" in implement_prompts[0]
            assert "feature.ts:1 missing type annotation" in checks_seen[0]
            assert "package-lock.json: regenerated from package.json" in checks_seen[0]
            assert "already ran `npm run lint` and `npm run build`" in review_prompts[0]
            events = [e["message"] for e in store.read_follow(1, 0, 200)[0]]
            assert any("check-fix turn 2" in m for m in events)
            assert any("review round 1 of 3" in m for m in events)
            assert any("Published the reviewed change to work4me/j1" in m for m in events)
            assert "passed" in (workdir / "j1-attempt-1-checks.md").read_text()
        finally:
            store.close()

    asyncio.run(run())


def test_checks_that_keep_failing_end_the_attempt_before_review(repo, workdir, monkeypatch):
    request, settings = _setup(repo, workdir, monkeypatch)
    calls = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            edit = "--bind" in argv[argv.index("/input") + 1:argv.index("/workspace")]
            assert edit, "a change that never passes the checks must not be reviewed"
            calls.append("implement")
            (Path(argv[argv.index("/workspace") - 1]) / "feature.ts").write_text(f"turn {len(calls)}\n")
            return _text("Done")
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        where = _mount(argv)
        if "ci" in argv:
            (where / "node_modules").mkdir()
            return 0, b"", b""
        if argv[-1] == "build":
            return 2, b"", b"error TS2322\n"
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)

    async def run():
        store = await _run_once(repo, workdir, request, settings)
        try:
            failed = store.snapshot(1)
            assert failed["state"] == "failed"
            assert failed["error"]["kind"] == "checks"
            assert "reviewedCommit" not in failed
            assert calls.count("implement") == 1 + CHECK_FIX_ROUNDS
            assert git("branch", "--list", "work4me/j1", cwd=repo.path) == ""
            assert "error TS2322" in (workdir / "j1-attempt-1-checks.md").read_text()
        finally:
            store.close()

    asyncio.run(run())
