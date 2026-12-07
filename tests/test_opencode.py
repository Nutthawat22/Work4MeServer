import asyncio
import json
from pathlib import Path

import pytest

from conftest import git, submit_request
from work4me.config import load_settings
from work4me.opencode import OpenCodeExecutor
from work4me.protocol import parse_request, submit_fingerprint
from work4me.runner import JobRunner
from work4me.store import Store


@pytest.mark.parametrize("profile_mode", ["legacy", "standalone", "standalone-auth"])
def test_retry_tests_same_reviewed_commit_before_publishing(repo, workdir, monkeypatch, profile_mode):
    for name in ("package.json", "package-lock.json"):
        (repo.path / name).write_text("{}\n")
    git("add", "-A", cwd=repo.path)
    git("commit", "-qm", "node project", cwd=repo.path)
    original = repo.path
    shallow = workdir / "shallow"
    git("clone", "--no-local", "--depth", "1", str(original), str(shallow), cwd=workdir)
    repo.path = shallow
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    request = parse_request(submit_request(repo, "opencode-1", testProfile="node-npm", testEnvRef=None,
                                           unit=["npm", "run", "lint"], integration=["npm", "run", "build"],
                                           specMd="# Specification\n- AC-1 Export\n- AC-2 Search\n- AC-3 Paging\n"))
    global_auth = workdir / "opencode" / "auth.json"
    global_auth.parent.mkdir()
    global_auth.write_text('{"openai":{"type":"api","key":"global-key"}}')
    monkeypatch.setenv("XDG_DATA_HOME", str(workdir))
    variables = {
        "WORK4ME_RUNNER": "opencode",
        "WORK4ME_STATE_DIR": str(workdir),
        "XDG_CONFIG_HOME": str(workdir / "config"),
    }
    provider_config = {"model": "custom/test-model", "provider": {"custom": {"options": {"apiKey": "test-key"}}}}
    if profile_mode == "legacy":
        variables["WORK4ME_CODING_MODEL"] = "openai/test-model"
    else:
        config_path = workdir / "opencode.json"
        config_path.write_text(json.dumps(provider_config))
        variables["WORK4ME_OPENCODE_CONFIG"] = str(config_path)
        variables["WORK4ME_ORCHESTRATOR_MODEL"] = "custom/review-model"
    if profile_mode == "standalone-auth":
        auth = workdir / "auth.json"
        auth.write_text('{"custom":{"type":"api","key":"explicit-key"}}')
        variables["WORK4ME_OPENCODE_AUTH"] = str(auth)
    settings = load_settings(variables)
    settings.require_daemon()
    calls = []
    reviews = []
    argv_prompts = []
    seen_note = []

    async def execution(*argv, timeout):
        if argv[0] == "bwrap":
            calls.append("agent")
            edit = "--bind" in argv[argv.index("/input") + 1:argv.index("/workspace")]
            profile = Path(argv[argv.index("/profile") - 1])
            profile_auth = profile / "data/opencode/auth.json"
            permissions = json.loads(argv[argv.index("OPENCODE_CONFIG_CONTENT") + 1])
            assert permissions["permission"]["edit"] == ("allow" if edit else "deny")
            assert permissions["share"] == "disabled"
            model = argv[argv.index("--model") + 1]
            if profile_mode == "legacy":
                assert "OPENCODE_CONFIG" not in argv
                assert model == "openai/test-model"
                assert profile_auth.read_text() == global_auth.read_text()
            else:
                config_arg = argv[argv.index("OPENCODE_CONFIG") + 1]
                assert json.loads((profile / Path(config_arg).relative_to("/profile")).read_text()) == provider_config
                assert model == ("custom/test-model" if edit else "custom/review-model")
                assert "test-key" not in " ".join(argv)
                if profile_mode == "standalone-auth":
                    assert profile_auth.read_text() == auth.read_text()
                else:
                    assert not profile_auth.exists()
            if edit:
                path = Path(argv[argv.index("/workspace") - 1])
                if reviews:
                    assert "Read /input/review.md" in argv[-1]
                if len(reviews) == 2:
                    inputs = Path(argv[argv.index("/input") - 1])
                    assert "Work4Me: this approval leaves AC-2 uncovered" in (inputs / "review.md").read_text()
                    seen_note.append(True)
                (path / "feature.txt").write_text("implemented\n")
                output = "Done"
            else:
                argv_prompts.append(argv[-1])
                output = ("Fix the first draft.\nVERDICT: REJECTED",
                          # An approval that misses AC-2: Work4Me turns it into a rejection.
                          "Reviewed feature.txt.\nCOVERED: AC-1, AC-3\nVERDICT: APPROVED",
                          "Reviewed feature.txt.\nCOVERED: AC-1, AC-2, AC-3\nVERDICT: APPROVED")[len(reviews)]
                reviews.append(output)
            return 0, json.dumps({"type": "text", "part": {"text": output}}).encode(), b""
        if argv[1] == "image":
            return 0, b"sha256:image", b""
        mount = argv[argv.index("--mount") + 1]
        where = Path(mount.removeprefix("type=bind,src=").removesuffix(",dst=/workspace"))
        if "ci" in argv:
            (where / "node_modules").mkdir()
            calls.append("ci")
            return 0, b"", b""
        if where.name.startswith("check-"):
            # Work4Me's checks after each implementation turn pass.
            calls.append(f"check-{argv[-1]}")
            return 0, b"", b""
        if argv[-1] == "build" and calls.count("build") == 0:
            calls.append("build")
            return 1, b"", b""
        calls.append(argv[-1])
        return 0, b"", b""

    monkeypatch.setattr("work4me.opencode._process", execution)
    monkeypatch.setattr("work4me.opencode.shutil.which", lambda _: "/usr/bin/true")

    async def run():
        store = Store(workdir / "opencode.db")
        try:
            metadata = settings.job_settings()
            common = str(repo.path / ".git")
            store.create_job(request, common, submit_fingerprint(request, common), metadata)
            runner = JobRunner(store, OpenCodeExecutor(settings), metadata)
            await runner._run_attempt(store.claim_next(metadata))
            failed = store.snapshot(1)
            assert failed["state"] == "failed"
            assert failed["checkpoint"] == "candidate_committed"
            assert failed["error"]["kind"] == "test"
            candidate = store.git_candidate(1)
            # The reviewed change is on the branch even though the tests failed.
            assert failed["reviewedCommit"] == candidate
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == candidate

            store.accept_retry(parse_request({"version": 1, "op": "retry", "jobId": "j1", "requestId": "repair"}), "retry")
            await runner._run_attempt(store.claim_next(metadata))
            final = store.snapshot(1)
            assert final["state"] == "complete", final
            tested = final["result"]["commit"]
            assert final["result"]["reviewedCommit"] == candidate
            assert final["result"]["testedCommit"] == tested != candidate
            assert git("rev-parse", f"{tested}^", cwd=repo.path) == candidate
            assert git("rev-parse", f"{tested}^{{tree}}", cwd=repo.path) == git("rev-parse", f"{candidate}^{{tree}}", cwd=repo.path)
            assert "Work4Me tests passed for j1" in git("log", "-1", "--format=%B", tested, cwd=repo.path)
            assert final["result"]["fixture"] is False
            assert final["result"]["acCoverage"] == ["AC-1", "AC-2", "AC-3"]
            assert "COVERED:" in argv_prompts[-1] and "not implemented" in argv_prompts[-1]
            review = (workdir / "j1-attempt-1-review.md").read_text()
            assert "COVERED: AC-1, AC-2, AC-3" in review
            assert git("rev-parse", "work4me/j1", cwd=repo.path) == tested
            assert git("rev-parse", "HEAD", cwd=repo.path) == repo.sha
            assert git("branch", "--list", "work4me/j1", cwd=original) == ""
            assert git("show", "work4me/j1:feature.txt", cwd=repo.path) == "implemented"
            assert calls.count("agent") == 6
            assert seen_note == [True]
            assert calls.count("lint") == calls.count("build") == 2
            # Checks run once, only after the review approved every criterion; the retry reuses their result.
            assert calls.count("check-lint") == calls.count("check-build") == 1
            assert calls.index("check-lint") > len(calls) - 1 - calls[::-1].index("agent")
            assert "runs `npm run lint` and `npm run build` itself" in argv_prompts[-1]
        finally:
            store.close()

    asyncio.run(run())
