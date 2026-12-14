"""Exercise the stack supervisor independently of profile admission and repair policy."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from conftest import submit_request
from work4me.config import load_settings
from work4me.protocol import parse_request, submit_fingerprint
from work4me.runner import AttemptContext, AttemptFailure
from work4me.server import Daemon
from work4me.stack import Docker, NodePostgresStack, StackError, StackImages, reconcile_stacks
from work4me.store import Store

BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks" / "order-retry"
real = pytest.mark.skipif(os.getenv("WORK4ME_DOCKER_TEST") != "1", reason="requires Docker, Node and PostgreSQL")


def create_job(store, repo, command, settings):
    request = parse_request(submit_request(repo, "stack", testProfile="node-postgres", testEnvRef=None,
                                           unit=["npm", "test"], integration=command))
    common = str(repo.path / ".git")
    store.create_job(request, common, submit_fingerprint(request, common), settings)


@pytest.fixture
def context(repo, workdir):
    store = Store(workdir / "state.db")
    settings = {"runner": "fixture"}
    create_job(store, repo, ["npm", "run", "test:integration"], settings)
    try:
        yield AttemptContext(store, store.claim_next(settings))
    finally:
        store.close()


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = tmp_path_factory.mktemp("stack")
    app = shutil.copytree(BENCHMARK / "app", root / "app", ignore=shutil.ignore_patterns("node_modules"))
    subprocess.run(["git", "apply", BENCHMARK / "reference.patch"], cwd=app, check=True)
    subprocess.run(["docker", "run", "--rm", "--pull", "never", "--user", f"{os.getuid()}:{os.getgid()}",
                    "-e", "HOME=/tmp", "-v", f"{app}:/app", "-w", "/app", "node:22-bookworm-slim",
                    "npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], timeout=150, check=True)
    verifier = root / "verifier"
    verifier.mkdir()
    shutil.copyfile(BENCHMARK / "verify.mjs", verifier / "verify.mjs")
    shutil.copytree(app / "node_modules", verifier / "node_modules", symlinks=True)
    return app, verifier


async def assert_clean(docker, stack):
    assert not await docker.call("ps", "-aq", "--filter", "label=" + stack.label)
    assert not await docker.call("network", "ls", "-q", "--filter", "label=" + stack.label)
    assert not stack.ctx._store.pending_stacks()


@real
def test_reference_stack(context, project):
    app, verifier = project

    async def check(stack):
        first = await stack.verify(verifier)
        assert first.exit_code == 0, first
        report = json.loads(first.output)
        assert report["passed"] == [f"AC-{i}" for i in range(1, 6)]
        second = await stack.verify(verifier, original=json.dumps(report["original"]))
        assert second.exit_code == 0 and json.loads(second.output)["passed"] == ["AC-6"]
        config = json.loads(await stack.docker.call("inspect", stack.ids["api"]))[0]
        assert not config["HostConfig"]["PortBindings"]
        assert not any(m["Destination"] == "/var/run/docker.sock" for m in config["Mounts"])
        assert await stack.docker.call("network", "inspect", "-f", "{{.Internal}}", stack.network) == "true"

    async def run():
        docker = Docker()
        stack = NodePostgresStack(context, await StackImages.resolve(docker), docker)
        steps = await stack.run(uuid4().hex, app, check)
        assert [s.role for s in steps] == ["migrate", "seed", "probe", "client", "verify", "probe2", "recheck"]
        assert all(s.exit_code == 0 for s in steps)
        await assert_clean(docker, stack)

    asyncio.run(run())


@real
@pytest.mark.parametrize("role", ["db", "client"])
def test_cancel_during_startup_and_client(context, project, role):
    async def run():
        docker = Docker()
        context.claim.inputs["integration"] = ["node", "-e", "setInterval(() => {}, 1000)"]
        stack = NodePostgresStack(context, await StackImages.resolve(docker), docker)
        task = asyncio.create_task(stack.run(uuid4().hex, project[0]))
        try:
            async with asyncio.timeout(45):
                while role not in stack.ids:
                    if task.done():
                        await task
                        pytest.fail(f"{role} never started")
                    await asyncio.sleep(0.05)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await assert_clean(docker, stack)

    asyncio.run(run())


def daemon_settings(state):
    return load_settings({"WORK4ME_RUNNER": "fixture", "WORK4ME_STATE_DIR": str(state),
                          "XDG_CONFIG_HOME": str(state / "config")})


async def crash_target(state):
    # Use the real daemon, store and job runner. Inject the pending profile only in this process.
    import work4me.server as server

    class PauseAfterCreate(Docker):
        async def call(self, *args, **kwargs):
            result = await super().call(*args, **kwargs)
            if args[0] == "run":
                print(result, flush=True)
                await asyncio.Event().wait()  # Docker has created the DB, caller has no ID yet.
            return result

    class Executor:
        async def run(self, ctx):
            docker = PauseAfterCreate()
            stack = NodePostgresStack(ctx, await StackImages.resolve(docker), docker)
            await stack.run(uuid4().hex, state)

    server.build_executor = lambda *args: Executor()
    await Daemon(daemon_settings(state)).serve()


@real
def test_daemon_restart_recovers_unacknowledged_creation(repo, workdir):
    state = workdir / "crash"
    state.mkdir(mode=0o700)
    settings = daemon_settings(state)
    store = Store(settings.database_path)
    create_job(store, repo, ["npm", "test"], settings.job_settings())
    store.close()

    async def run():
        docker = Docker()
        control = await docker.call("run", "-d", "--pull", "never", "--network", "none",
                                    "--label", "work4me.stack=unrelated", "node:22-bookworm-slim", "sleep", "120")
        child = None
        try:
            child = await asyncio.create_subprocess_exec(sys.executable, __file__, str(state),
                                                         stdout=asyncio.subprocess.PIPE)
            created = (await asyncio.wait_for(child.stdout.readline(), 40)).decode().strip()
            assert len(created) == 64
            child.kill()
            await child.wait()
            before = Store(settings.database_path)
            token, = before.pending_stacks()
            before.close()
            assert created in await docker.call("ps", "--no-trunc", "-q", "--filter", f"label=work4me.stack={token}")
            daemon = Daemon(settings)
            daemon.request_stop()  # Let startup recovery finish, then exit without another job.
            await daemon.serve()
            after = Store(settings.database_path)
            try:
                assert after.pending_stacks() == {}
                assert after.snapshot(1)["error"]["kind"] == "interrupted"
                assert after.snapshot(1)["retryable"]
            finally:
                after.close()
            for listing in (("ps", "-aq"), ("network", "ls", "-q")):
                assert not await docker.call(*listing, "--filter", f"label=work4me.stack={token}")
            assert await docker.call("inspect", "-f", "{{.State.Running}}", control) == "true"
        finally:
            if child and child.returncode is None:
                child.kill()
                await child.wait()
            await docker.call("rm", "-f", control)
            remaining = Store(settings.database_path)
            try:
                await reconcile_stacks(remaining)
            finally:
                remaining.close()

    asyncio.run(run())


def test_ambiguous_inventory_preserves_journal_and_resources(context):
    token = context.begin_stack(uuid4().hex, "original")

    class Ambiguous(Docker):
        async def engine(self):
            return "original"

        async def call(self, *args, **kwargs):
            assert args[0] == "ps"
            return "a" * 64 + " unexpected-name"

    with pytest.raises(StackError, match="Ambiguous"):
        asyncio.run(reconcile_stacks(context._store, Ambiguous()))
    assert context._store.pending_stacks() == {token: "original"}


def test_overall_deadline_and_cleanup_failure(context, tmp_path):
    class Stuck(Docker):
        unavailable = True

        async def engine(self):
            return "original"

        async def call(self, *args, **kwargs):
            if args[:2] == ("network", "create"):
                return "created"
            if args[0] == "run":
                return "db"
            if args[0] == "exec":
                await asyncio.Event().wait()
            if args[0] == "logs":
                return "database offline"
            if self.unavailable:
                raise StackError("inventory unavailable")
            return ""

    async def run():
        docker = Stuck()
        for unavailable in (False, True):
            docker.unavailable = unavailable
            stack = NodePostgresStack(context, StackImages("node", "db"), docker, deadline=0.05)
            with pytest.raises(AttemptFailure) as error:
                await stack.run(uuid4().hex, tmp_path)
            assert error.value.retryable
            assert error.value.kind == ("cleanup" if unavailable else "setup")
            assert bool(context._store.pending_stacks()) == unavailable
            if not unavailable:
                assert error.value.details["phase"] == "database readiness"
        docker.unavailable = False
        await reconcile_stacks(context._store, docker)
        assert not context._store.pending_stacks()

    asyncio.run(run())


def test_wrong_docker_engine_cannot_clear_pending_intent(context):
    token = context.begin_stack(uuid4().hex, "original")

    class Different(Docker):
        async def call(self, *args, **kwargs):
            assert args[0] == "info"
            return "different"

    with pytest.raises(StackError, match="engine changed"):
        asyncio.run(reconcile_stacks(context._store, Different()))
    assert context._store.pending_stacks() == {token: "original"}


def test_migration_failure_redacts_credentials_and_cleans_up(context, tmp_path):
    class BrokenMigration(Docker):
        async def call(self, *args, **kwargs):
            if args[0] == "info":
                return "engine"
            if args[0] == "run":
                return args[args.index("--name") + 1]
            if args[0] == "exec":
                return "1"
            if args[0] == "wait":
                return "1"
            if args[0] == "logs":
                return f"failed to migrate {stack._app} {stack._admin} {stack._reader}"
            return ""

    stack = NodePostgresStack(context, StackImages("node", "db"), BrokenMigration())
    with pytest.raises(AttemptFailure) as error:
        asyncio.run(stack.run(uuid4().hex, tmp_path))
    assert error.value.kind == "setup" and error.value.retryable
    assert error.value.details["phase"] == "migrate"
    assert error.value.details["logs"]["migrate"] == "failed to migrate [redacted] [redacted] [redacted]"
    assert not context._store.pending_stacks()
    assert context.repair_rounds_used() == 0


def test_cancellation_during_cleanup_waits_for_verified_removal(context, tmp_path):
    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()

        class PausedCleanup(Docker):
            async def call(self, *args, **kwargs):
                if args[0] == "info":
                    return "engine"
                if args[:2] == ("network", "create"):
                    raise StackError("creation failed")
                if args[0] == "ps":
                    entered.set()
                    await resume.wait()
                return ""

        stack = NodePostgresStack(context, StackImages("node", "db"), PausedCleanup())
        task = asyncio.create_task(stack.run(uuid4().hex, tmp_path))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert context._store.pending_stacks()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not context._store.pending_stacks()

    asyncio.run(run())


if __name__ == "__main__":
    asyncio.run(crash_target(Path(sys.argv[1])))
