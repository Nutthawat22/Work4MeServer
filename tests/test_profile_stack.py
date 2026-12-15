"""Phase 7: the supervisor runs resolved plans and recovers from persisted ownership alone."""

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
from work4me.catalog import parse_definition
from work4me.config import load_settings
from work4me.protocol import parse_request, submit_fingerprint
from work4me.runner import AttemptContext, AttemptFailure
from work4me.server import Daemon
from work4me.stack import ORDER_PLAN, ROLES, Docker, ProfileStack, StackError, StackImages, reconcile_stacks
from work4me.store import Store

ROOT = Path(__file__).resolve().parents[1]
NOTES = ROOT / "benchmarks" / "notes-api" / "app"
EXAMPLES = ROOT / "examples" / "profiles"
real = pytest.mark.skipif(os.getenv("WORK4ME_DOCKER_TEST") != "1", reason="requires Docker, Node and PostgreSQL")


def plan(name):
    return parse_definition(json.loads((EXAMPLES / f"{name}.json").read_text()), name).plan


NOTES_PLAN = plan("notes-api-v1")
STATELESS_PLAN = plan("stateless-v1")


def create_job(store, repo, settings, integration=("npm", "run", "test:http")):
    request = parse_request(submit_request(repo, "stack", testProfile="node-postgres", testEnvRef=None,
                                           unit=["npm", "test"], integration=list(integration)))
    common = str(repo.path / ".git")
    store.create_job(request, common, submit_fingerprint(request, common), settings)


@pytest.fixture
def context(repo, workdir):
    store = Store(workdir / "state.db")
    settings = {"runner": "fixture"}
    create_job(store, repo, settings)
    try:
        yield AttemptContext(store, store.claim_next(settings))
    finally:
        store.close()


class Recorder(Docker):
    """Accepts every mutation and answers inventory from what it created."""

    def __init__(self, fail_role=None):
        self.created = {}
        self.runs = []
        self.fail_role = fail_role

    async def engine(self):
        return "engine"

    async def call(self, *args, **kwargs):
        if args[:2] == ("network", "create"):
            self.created[args[-1]] = "f" * 64
            return "f" * 64
        if args[0] == "run":
            name = args[args.index("--name") + 1]
            self.runs.append(args)
            self.created[name] = format(len(self.created), "x").rjust(64, "0")
            return name
        if args[0] == "exec":
            return "1"
        if args[0] == "wait":
            role = args[1].rsplit("-", 1)[-1]
            return "3" if role == self.fail_role else "0"
        if args[0] == "logs":
            return "output"
        if args[0] == "rm":
            self.created = {k: v for k, v in self.created.items() if v != args[-1] and k != args[-1]}
            return ""
        if args[:2] == ("network", "rm"):
            self.created = {k: v for k, v in self.created.items() if v != args[-1]}
            return ""
        if args[0] in ("ps", "network"):
            label = args[args.index("--filter") + 1].rsplit("=", 1)[1]
            network = args[0] == "network"
            return "\n".join(f"{rid} {name}" for name, rid in self.created.items()
                             if label in name and (name == f"w4m-{label}") == network)
        raise AssertionError(args)


def env_of(run_args):
    values = [run_args[i + 1] for i, arg in enumerate(run_args) if arg == "-e"]
    return dict(value.split("=", 1) for value in values)


def test_order_plan_keeps_legacy_names():
    assert set(ORDER_PLAN.roles) == set(ROLES)
    assert ORDER_PLAN.service.database == "orders"


def test_stateless_plan_skips_database_and_injects_plan_values(context, tmp_path):
    docker = Recorder()
    stack = ProfileStack(context, StackImages("node", None), docker, plan=STATELESS_PLAN)
    steps = asyncio.run(stack.run(uuid4().hex, tmp_path))
    assert [s.role for s in steps] == ["probe", "client"]
    roles = [args[args.index("--name") + 1].rsplit("-", 1)[-1] for args in docker.runs]
    assert roles == ["web", "probe", "client"]
    web, probe, client = (env_of(args) for args in docker.runs)
    assert web["PORT"] == "9000" and "DATABASE_URL" not in web
    assert probe["BASE_URL"] == client["BASE_URL"] == "http://web:9000"
    assert (probe["READY_PATH"], probe["READY_STATUS"]) == ("/health", "204")
    assert "--network-alias" in docker.runs[0] and not docker.created
    assert not context._store.pending_stacks()


def test_notes_plan_binds_database_and_setup(context, tmp_path):
    docker = Recorder()
    stack = ProfileStack(context, StackImages("node", "pg"), docker, plan=NOTES_PLAN)
    steps = asyncio.run(stack.run(uuid4().hex, tmp_path))
    assert [s.role for s in steps] == ["schema", "probe", "client"]
    db, schema, backend, *_ = docker.runs
    assert "POSTGRES_DB=notes" in db and db[db.index("--network-alias") + 1] == "db"
    assert env_of(schema)["DATABASE_URL"].endswith("@db/notes")
    assert env_of(backend)["PORT"] == "8080" and env_of(backend)["DATABASE_URL"].startswith("postgres://app:")
    assert not docker.created


def test_failed_project_check_diagnoses_within_plan(context, tmp_path):
    docker = Recorder(fail_role="client")
    stack = ProfileStack(context, StackImages("node", None), docker, plan=STATELESS_PLAN)
    steps = asyncio.run(stack.run(uuid4().hex, tmp_path))
    assert [(s.role, s.exit_code) for s in steps] == [("probe", 0), ("client", 3), ("diagnose", 0)]


def test_plan_guards(context, tmp_path):
    with pytest.raises(ValueError):
        ProfileStack(context, StackImages("node", None), Recorder(), plan=NOTES_PLAN)
    stack = ProfileStack(context, StackImages("node", None), Recorder(), plan=STATELESS_PLAN)

    async def hook(active):
        pass

    with pytest.raises(ValueError, match="independent"):
        asyncio.run(stack.run(uuid4().hex, tmp_path, hook))


def test_cleanup_order_is_journaled_before_creation(context, tmp_path):
    seen = []

    class Snapshot(Recorder):
        async def call(self, *args, **kwargs):
            if args[:2] == ("network", "create"):
                seen.append(context._store.pending_stack_records())
            return await super().call(*args, **kwargs)

    asyncio.run(ProfileStack(context, StackImages("node", "pg"), Snapshot(), plan=NOTES_PLAN)
                .run(uuid4().hex, tmp_path))
    (engine, order), = seen[0].values()
    assert engine == "engine" and order == list(NOTES_PLAN.roles[::-1])


def test_recovery_uses_persisted_order_without_profile(context):
    token = context.begin_stack(uuid4().hex, "engine", NOTES_PLAN.roles[::-1])
    docker = Recorder()
    prefix = f"w4m-{token}"
    docker.created = {prefix: "f" * 64, f"{prefix}-db": "1" * 64, f"{prefix}-schema": "2" * 64,
                      f"{prefix}-backend": "3" * 64, "w4m-unrelated-db": "4" * 64}
    # The legacy role list cannot name a profile's setup role, so it must refuse.
    with pytest.raises(StackError, match="Ambiguous"):
        from work4me.stack import cleanup
        asyncio.run(cleanup(docker, token, "engine"))
    asyncio.run(reconcile_stacks(context._store, docker))
    assert docker.created == {"w4m-unrelated-db": "4" * 64}
    assert not context._store.pending_stacks()


@pytest.mark.parametrize("value", ['{"engine":"engine"}', '{"engine":"engine","cleanupOrder":["network"]}',
                                   '{"engine":"engine","cleanupOrder":["a","a"]}', "{broken"])
def test_invalid_ownership_record_preserves_journal(context, value):
    token = context.begin_stack(uuid4().hex, "engine")
    with context._store._write() as db:
        db.execute("UPDATE meta SET value = ? WHERE key = ?", (value, f"stack_pending:{token}"))
    with pytest.raises(StackError):
        asyncio.run(reconcile_stacks(context._store, Recorder()))
    assert token in context._store.pending_stacks()


def test_legacy_token_only_record_still_recovers(context):
    token = context.begin_stack(uuid4().hex, "engine")
    assert context._store.pending_stack_records() == {token: ("engine", None)}
    docker = Recorder()
    docker.created = {f"w4m-{token}-migrate": "1" * 64}
    asyncio.run(reconcile_stacks(context._store, docker))
    assert not docker.created and not context._store.pending_stacks()


# Docker lane --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def notes_apps(tmp_path_factory):
    """The failing baseline and the reference patch, each with locked dependencies."""
    root = tmp_path_factory.mktemp("notes")
    baseline = shutil.copytree(NOTES, root / "baseline", ignore=shutil.ignore_patterns("node_modules"))
    subprocess.run(["docker", "run", "--rm", "--pull", "never", "--user", f"{os.getuid()}:{os.getgid()}",
                    "-e", "HOME=/tmp", "-v", f"{baseline}:/app", "-w", "/app", "node:22-bookworm-slim",
                    "npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], timeout=150, check=True)
    reference = shutil.copytree(baseline, root / "reference", symlinks=True)
    subprocess.run(["git", "apply", NOTES.parent / "reference.patch"], cwd=reference, check=True)
    return {"baseline": baseline, "reference": reference}


@pytest.fixture(scope="module")
def notes_app(notes_apps):
    return notes_apps["reference"]


@pytest.fixture
def stateless_app(tmp_path):
    app = tmp_path / "web"
    app.mkdir()
    (app / "package.json").write_text(json.dumps({"name": "web", "private": True, "type": "module",
                                                  "scripts": {"start": "node server.js"}}))
    (app / "server.js").write_text(
        "import { createServer } from 'node:http';\n"
        "createServer((req, res) => { res.writeHead(req.url === '/health' ? 204 : 200); res.end('hi'); })"
        ".listen(Number(process.env.PORT), '0.0.0.0');\n")
    (app / "check.mjs").write_text(
        "const r = await fetch(process.env.BASE_URL + '/');\n"
        "if (r.status !== 200 || await r.text() !== 'hi') process.exit(1);\n")
    return app


async def assert_clean(docker, stack):
    assert not await docker.call("ps", "-aq", "--filter", "label=" + stack.label)
    assert not await docker.call("network", "ls", "-q", "--filter", "label=" + stack.label)
    assert not stack.ctx._store.pending_stacks()


@real
def test_notes_reference_passes_twice_on_fresh_data(context, notes_app):
    async def run():
        docker = Docker()
        images = await StackImages.for_plan(docker, NOTES_PLAN)
        for _ in range(2):
            # schema.js uses CREATE TABLE without IF NOT EXISTS, so a reused database would fail setup.
            stack = ProfileStack(context, images, docker, plan=NOTES_PLAN)
            steps = await stack.run(uuid4().hex, notes_app)
            assert [(s.role, s.exit_code) for s in steps] == [("schema", 0), ("probe", 0), ("client", 0)], steps
            await assert_clean(docker, stack)

    asyncio.run(run())


@real
def test_notes_baseline_fails_the_intended_assertion(context, notes_apps):
    async def run():
        docker = Docker()
        stack = ProfileStack(context, await StackImages.for_plan(docker, NOTES_PLAN), docker, plan=NOTES_PLAN)
        steps = await stack.run(uuid4().hex, notes_apps["baseline"])
        assert [(s.role, bool(s.exit_code)) for s in steps] == [
            ("schema", False), ("probe", False), ("client", True), ("diagnose", False)], steps
        client = steps[2]
        # Only the persistence check fails. The 404 contract already holds in the baseline.
        assert "not ok 1 - updates a note and returns the latest text on a later read" in client.output
        assert "ok 2 - a missing note returns 404" in client.output
        assert "'first'" in client.output and "'second'" in client.output
        await assert_clean(docker, stack)

    asyncio.run(run())


@real
def test_concurrent_notes_executions_are_isolated(context, notes_app):
    context.claim.inputs["integration"] = ["node", "-e", "setInterval(() => {}, 1000)"]

    async def node(container, script):
        return await docker.call("exec", container, "node", "-e", script, timeout=20)

    docker = Docker()

    async def run():
        images = await StackImages.for_plan(docker, NOTES_PLAN)
        stacks = [ProfileStack(context, images, docker, plan=NOTES_PLAN) for _ in range(2)]
        tasks = [asyncio.create_task(stack.run(uuid4().hex, notes_app)) for stack in stacks]
        try:
            async with asyncio.timeout(90):
                while not all("client" in stack.ids for stack in stacks):
                    for task in tasks:
                        if task.done():
                            await task
                            pytest.fail("A stack stopped before its client started")
                    await asyncio.sleep(0.1)
            a, b = stacks
            assert a.network != b.network and a.label != b.label
            assert {a._admin, a._app, a._reader}.isdisjoint({b._admin, b._app, b._reader})
            for stack in stacks:
                assert await docker.call("network", "inspect", "-f", "{{.Internal}}", stack.network) == "true"
                config = json.loads(await docker.call("inspect", stack.ids["backend"]))[0]
                assert not config["HostConfig"]["PortBindings"]
                assert list(config["NetworkSettings"]["Networks"]) == [stack.network]

            # A note written through A's backend is invisible through B's backend.
            created = await node(a.ids["client"], """
                const r = await fetch(process.env.BASE_URL + '/notes', {method: 'POST',
                  headers: {'Content-Type': 'application/json'}, body: JSON.stringify({text: 'only-a'})});
                console.log((await r.json()).id);""")
            read = "fetch(process.env.BASE_URL + '/notes/%s').then(r => console.log(r.status))" % int(created)
            assert await node(a.ids["client"], read) == "200"
            assert await node(b.ids["client"], read) == "404"

            # A cannot reach B's database by address. Its own database is the positive control.
            def connect(host):
                return f"""
                const s = require('node:net').connect({{host: '{host}', port: 5432, timeout: 3000}});
                s.on('connect', () => {{ console.log('reachable'); s.destroy(); }});
                s.on('timeout', () => {{ console.log('unreachable'); s.destroy(); }});
                s.on('error', () => console.log('unreachable'));"""

            ip = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
            own, other = [await docker.call("inspect", "-f", ip, stack.ids["db"]) for stack in stacks]
            assert own and other and own != other
            assert await node(a.ids["client"], connect(own)) == "reachable"
            assert await node(a.ids["client"], connect(other)) == "unreachable"
            assert await node(a.ids["client"], """
                require('node:dns').lookup('db', (e, address) => console.log(address));""") == own
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with pytest.raises(asyncio.CancelledError):
                    await task
        for stack in stacks:
            await assert_clean(docker, stack)

    asyncio.run(run())


@real
def test_stateless_stack_has_no_database(context, stateless_app):
    context.claim.inputs["integration"] = ["node", "check.mjs"]

    async def run():
        docker = Docker()
        images = await StackImages.for_plan(docker, STATELESS_PLAN)
        assert images.postgres is None
        stack = ProfileStack(context, images, docker, plan=STATELESS_PLAN)
        steps = await stack.run(uuid4().hex, stateless_app)
        assert [(s.role, s.exit_code) for s in steps] == [("probe", 0), ("client", 0)], steps
        assert set(stack.ids) == {"web", "probe", "client"}
        await assert_clean(docker, stack)

    asyncio.run(run())


@real
@pytest.mark.parametrize("role", ["schema", "client"])
def test_cancel_during_setup_and_testing(context, notes_app, role):
    sleeper = ("node", "-e", "setInterval(() => {}, 1000)")
    blocking = NOTES_PLAN
    if role == "schema":
        from dataclasses import replace
        blocking = replace(NOTES_PLAN, setup=(replace(NOTES_PLAN.setup[0], argv=sleeper),))
    else:
        context.claim.inputs["integration"] = list(sleeper)

    async def run():
        docker = Docker()
        stack = ProfileStack(context, await StackImages.for_plan(docker, blocking), docker, plan=blocking)
        task = asyncio.create_task(stack.run(uuid4().hex, notes_app))
        try:
            async with asyncio.timeout(60):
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
    # No WORK4ME_PROFILE_DIR: the profile that created the stack is gone at recovery time.
    return load_settings({"WORK4ME_RUNNER": "fixture", "WORK4ME_STATE_DIR": str(state),
                          "XDG_CONFIG_HOME": str(state / "config")})


async def crash_target(state, app):
    import work4me.server as server

    class PauseAfterSetup(Docker):
        async def call(self, *args, **kwargs):
            result = await super().call(*args, **kwargs)
            if args[0] == "run" and args[args.index("--name") + 1].endswith("-backend"):
                print(result, flush=True)
                await asyncio.Event().wait()  # Docker created the backend; the caller never sees it.
            return result

    class Executor:
        async def run(self, ctx):
            docker = PauseAfterSetup()
            stack = ProfileStack(ctx, await StackImages.for_plan(docker, NOTES_PLAN), docker, plan=NOTES_PLAN)
            await stack.run(uuid4().hex, Path(app))

    server.build_executor = lambda *args: Executor()
    await Daemon(daemon_settings(state)).serve()


@real
def test_restart_without_profile_removes_only_owned_resources(repo, workdir, notes_app):
    state = workdir / "crash"
    state.mkdir(mode=0o700)
    settings = daemon_settings(state)
    store = Store(settings.database_path)
    create_job(store, repo, settings.job_settings())
    store.close()

    async def run():
        docker = Docker()
        control = await docker.call("run", "-d", "--pull", "never", "--network", "none",
                                    "--label", "work4me.stack=unrelated", "--name", f"w4m-unrelated-{uuid4().hex}-db",
                                    "node:22-bookworm-slim", "sleep", "120")
        child = None
        try:
            child = await asyncio.create_subprocess_exec(sys.executable, __file__, str(state), str(notes_app),
                                                         stdout=asyncio.subprocess.PIPE)
            created = (await asyncio.wait_for(child.stdout.readline(), 90)).decode().strip()
            assert len(created) == 64
            child.kill()
            await child.wait()
            before = Store(settings.database_path)
            (token, (_, order)), = before.pending_stack_records().items()
            before.close()
            assert order == list(NOTES_PLAN.roles[::-1])
            owned = await docker.call("ps", "-a", "--no-trunc", "-q", "--filter", f"label=work4me.stack={token}")
            assert created in owned and len(owned.split()) == 3  # db, schema, backend
            daemon = Daemon(settings)
            daemon.request_stop()
            await daemon.serve()
            after = Store(settings.database_path)
            try:
                assert after.pending_stacks() == {}
                assert after.snapshot(1)["error"]["kind"] == "interrupted"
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


if __name__ == "__main__":
    asyncio.run(crash_target(Path(sys.argv[1]), sys.argv[2]))


@real
def test_project_executor_records_assertion_and_final_evidence(context, notes_apps, tmp_path):
    from work4me.profiles import SuiteRun, require_final_receipts
    from work4me.stack_suites import StackExecutor

    context.claim.inputs["testProfile"] = NOTES_PLAN.id

    async def offline(workspace, image, network, *command, environment=None):
        return 0, await docker.call("run", "--rm", "--network", network, "-v", f"{workspace}:/app",
                                    "-w", "/app", image, *command, timeout=30)

    docker = Docker()

    async def run():
        images = await StackImages.for_plan(docker, NOTES_PLAN)
        executor = StackExecutor(context, images, docker, offline, NOTES_PLAN)
        baseline = notes_apps["baseline"]
        failed = await executor.execute(SuiteRun("staged", "tree"), "integration", baseline, baseline)
        assert failed.failure_id == "assertion:client:updates a note and returns the latest text on a later read"
        assert failed.stack["steps"][-1]["role"] == "diagnose"
        reference = notes_apps["reference"]
        final = SuiteRun("final", "candidate")
        unit = shutil.copytree(reference, tmp_path / "unit", ignore=shutil.ignore_patterns("node_modules"))
        await executor.execute(final, "unit", unit, reference)
        receipt = await executor.execute(final, "integration", reference, reference)
        assert receipt.stack["mode"] == "project" and receipt.stack["verifier"] is None
        assert receipt.stack["passed"] == []
        assert [s["role"] for s in receipt.stack["steps"]] == ["schema", "probe", "client"]
        require_final_receipts(context, final, "candidate", executor.profile)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["command", "snapshot", "mode", "missing", "postgres", "verifier"])
def test_stateless_final_gate_binds_project_checks(context, change, monkeypatch):
    from work4me.profiles import ResolvedProfile, SuiteReceipt, SuiteRun, require_final_receipts
    from work4me.stack_evidence import StackPolicy

    inputs = context.claim.inputs
    inputs["testProfile"] = STATELESS_PLAN.id
    policy = StackPolicy(STATELESS_PLAN, ())
    profile = ResolvedProfile(STATELESS_PLAN.id, "node", None, policy=policy)
    run = SuiteRun("final", "candidate")
    records = [SuiteReceipt(run, profile, suite, tuple(inputs[suite]), "now", 100, 0, "").record()
               for suite in ("unit", "integration")]
    evidence = {**policy.header("node", None), "passed": [],
                "steps": [{"role": role, "exitCode": 0, "elapsedMs": 1} for role in ("probe", "client")]}
    records[1]["stack"] = evidence
    monkeypatch.setattr(context, "suite_receipts", lambda key: records)
    require_final_receipts(context, run, "candidate", profile)
    if change == "command":
        records[1]["command"] = ["true"]
    elif change == "snapshot":
        from dataclasses import replace
        context.claim = replace(context.claim, profile_snapshot=NOTES_PLAN.snapshot())
    elif change == "missing":
        del records[1]["stack"]
    else:
        evidence[change] = "independent"
    with pytest.raises(AttemptFailure, match="mismatched"):
        require_final_receipts(context, run, "candidate", profile)
