import asyncio
import json
from pathlib import Path

import pytest

from conftest import git, retry, submit_request
from work4me.catalog import Catalog, load_catalog, parse_definition
from work4me.cli import main
from work4me.config import load_settings
from work4me.errors import ConfigError, NOT_RETRYABLE, Work4MeError
from work4me.protocol import parse_request, submit_fingerprint
from work4me.runner import AttemptFailure, JobRunner
from work4me.service import ChangeNotifier, JobService
from work4me.stack import Docker, StackError
from work4me.store import Store

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "profiles"
NAME = "notes-api-v1"
SETTINGS = {"runner": "opencode", "opencodeTests": True}


def example(name=NAME):
    return json.loads((EXAMPLES / f"{name}.json").read_text())


@pytest.fixture
def profiles(workdir, repo):
    directory = workdir / "profiles"
    directory.mkdir()
    data = example()
    data["repositories"] = [str(repo.path / ".git")]
    (directory / f"{NAME}.json").write_text(json.dumps(data))
    return directory


@pytest.mark.parametrize("name,roles", [
    (NAME, ("db", "schema", "backend", "probe", "client", "diagnose")),
    ("stateless-v1", ("web", "probe", "client", "diagnose")),
])
def test_examples(name, roles):
    data = example(name)
    catalog = load_catalog(EXAMPLES)
    repo = data["repositories"][0]
    plan = catalog.resolve(name, repo, tests=True)
    assert plan.roles == roles
    assert plan.snapshot()["definition"]["cleanupOrder"] == list(reversed(roles))
    data["repositories"].append("/another/.git")
    data.pop("limits", None)
    assert parse_definition(dict(reversed(data.items())), name).plan.snapshot() == plan.snapshot()
    for path, enabled, env in [(repo, False, None), (repo, True, "secret"), (repo + "x", True, None)]:
        with pytest.raises(ConfigError):
            catalog.resolve(name, path, tests=enabled, env_ref=env)


@pytest.mark.parametrize("field,value", [
    ("version", True), ("version", 2), ("id", "wrong"), ("image", "local"),
    ("repositories", []), ("repositories", ["relative"]), ("repositories", ["/a/../b"]),
    ("runtime", "python"), ("services.0.type", "redis"), ("services.0.database", "bad name"),
    ("services", example()["services"] * 2), ("setup.0.id", "backend"), ("setup.0.id", "network"), ("setup.0.argv", "npm test"),
    ("setup.0.argv", []), ("setup.0.argv", ["npm", 1]), ("setup.0.database", "unknown"),
    ("applications", []), ("applications", example()["applications"] * 2),
    ("applications.0.port", False), ("applications.0.port", 65536), ("applications.0.mounts", []),
    ("applications.0.ready.httpPath", "//example"), ("applications.0.ready.httpPath", "/../admin"),
    ("applications.0.ready.status", 301), ("client.target", "db"), ("verification.mode", "unknown"),
    ("limits.totalSeconds", 5), ("limits.readySeconds", 31), ("limits.setupSeconds", 0),
])
def test_invalid_definition(field, value):
    data = example()
    obj = data
    *keys, last = field.split(".")
    for key in keys:
        obj = obj[int(key) if key.isdigit() else key]
    obj[last] = value
    with pytest.raises(ConfigError):
        parse_definition(data, NAME)


def test_verifier_is_registered_and_pinned():
    data = example()
    data["verification"] = {"mode": "independent", "id": "order-retry", "version": 1}
    with pytest.raises(ConfigError):
        parse_definition(data, NAME)
    plans = [parse_definition(data, NAME, order_digest=c * 64).plan for c in "ab"]
    assert plans[0].snapshot()["digest"] != plans[1].snapshot()["digest"]
    assert plans[0].roles[-4:] == ("verify", "probe2", "recheck", "diagnose")


def test_loader_rejects_untrusted_sources(profiles, repo):
    path = profiles / f"{NAME}.json"
    original = path.read_text()
    for content in ["{", '{"version":1,' + original[1:]]:
        path.write_text(content)
        with pytest.raises(ConfigError):
            load_catalog(profiles)
    path.unlink()
    path.symlink_to(EXAMPLES / path.name)
    with pytest.raises(ConfigError):
        load_catalog(profiles)
    path.unlink()
    inside = repo.path / "profiles"
    inside.mkdir()
    (inside / path.name).write_text(original)
    with pytest.raises(ConfigError):
        load_catalog(inside)


@pytest.mark.parametrize("change", ["edited", "revoked", "removed", "disabled", "unchanged"])
def test_pinned_job_reopen_and_replay(profiles, repo, workdir, change):
    db = workdir / "jobs.db"
    common = str(repo.path / ".git")
    (repo.path / "package.json").write_text(json.dumps({"scripts": {"db:init": "init", "serve": "serve"}}))
    (repo.path / "package-lock.json").write_text('{"lockfileVersion": 3}')
    git("add", ".", cwd=repo.path)
    git("commit", "-qm", "project inputs", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    req = parse_request(submit_request(repo, "submit", testProfile=NAME, testEnvRef=None))
    original = load_catalog(profiles)
    store = Store(db, catalog=original)
    service = JobService(store, ChangeNotifier(), SETTINGS)
    ack = asyncio.run(service.submit(req))
    assert not ack["duplicate"]
    store.close()
    path = profiles / f"{NAME}.json"
    data = json.loads(path.read_text())
    if change == "edited":
        data["applications"][0]["port"] += 1
    if change == "revoked":
        data["repositories"] = ["/other/.git"]
    path.write_text(json.dumps(data))
    settings = dict(SETTINGS, opencodeTests=change != "disabled")
    current = Catalog() if change == "removed" else load_catalog(profiles)
    store = Store(db, catalog=current)
    service = JobService(store, ChangeNotifier(), settings)
    assert asyncio.run(service.submit(req)) == {**ack, "duplicate": True}
    claim = store.claim_next(settings)
    assert claim.profile_snapshot == original.resolve(NAME, common, tests=True).snapshot()
    class Executor:
        async def run(self, ctx):
            assert ctx.plan.snapshot() == claim.profile_snapshot
            raise AttemptFailure("executed", "Reached executor", retryable=True)

    asyncio.run(JobRunner(store, Executor(), settings)._run_attempt(claim))
    error = store.snapshot(claim.job_no)["error"]
    assert store.snapshot(claim.job_no)["retryable"] == (change == "unchanged")
    assert error["kind"] == ("executed" if change == "unchanged" else "profile")
    store.close()


def test_retry_rechecks_policy(profiles, repo, workdir):
    db = workdir / "jobs.db"
    store = Store(db, catalog=load_catalog(profiles))
    common = str(repo.path / ".git")
    req = parse_request(submit_request(repo, "submit", testProfile=NAME, testEnvRef=None))
    ack = store.create_job(req, common, submit_fingerprint(req, common), SETTINGS)
    store.claim_next(SETTINGS)
    store.reconcile_interrupted()
    store.close()
    request = parse_request(retry(ack["jobId"], "retry"))
    for catalog, enabled in [(Catalog(), True), (load_catalog(profiles), False), (load_catalog(profiles), True)]:
        store = Store(db, catalog=catalog)
        service = JobService(store, ChangeNotifier(), dict(SETTINGS, opencodeTests=enabled))
        if enabled and catalog.contains(NAME):
            assert service.retry(request)["duplicate"] is False
        else:
            with pytest.raises(Work4MeError) as exc:
                service.retry(request)
            assert exc.value.code == NOT_RETRYABLE
            assert store.lookup_request("retry") is None
        store.close()


def test_check_linked_checkout(profiles, repo, workdir, monkeypatch, capsys):
    monkeypatch.setenv("WORK4ME_PROFILE_DIR", str(profiles))
    monkeypatch.setenv("WORK4ME_OPENCODE_TESTS", "true")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(workdir))
    tree = workdir / "linked"
    git("worktree", "add", "--detach", str(tree), cwd=repo.path)
    files = {
        "package.json": {"scripts": dict.fromkeys(["db:init", "serve", "test", "test:http"], "private-script")},
        "package-lock.json": {"lockfileVersion": 3},
        "work4me.json": {"testProfile": NAME, "unit": ["npm", "test"], "integration": ["npm", "run", "test:http"]},
    }
    for name, data in files.items():
        (tree / name).write_text(json.dumps(data))
    git("add", ".", cwd=tree)
    git("commit", "-qm", "inputs", cwd=tree)
    (tree / "package.json").write_text("{}")
    calls = []

    async def inspect(self, *args):
        assert args[:2] == ("image", "inspect")
        calls.append(args[-1])
        return "sha256:" + "a" * 64

    monkeypatch.setattr(Docker, "call", inspect)
    args = ["profiles", "check", NAME, "--repository", str(tree)]
    assert main(args) == 0
    output = capsys.readouterr().out
    assert "private-script" not in output
    report = json.loads(output)
    assert report["commit"] == git("rev-parse", "HEAD", cwd=tree)
    assert report["executionEnabled"] is True
    assert calls == ["node:22-bookworm-slim", "postgres:16-alpine"]
    assert main([*args, "--commit", repo.sha]) == 2
    assert "package.json" in capsys.readouterr().err
    assert len(calls) == 2

    async def unavailable(self, *args):
        raise StackError("private-error")

    monkeypatch.setattr(Docker, "call", unavailable)
    assert main(args) == 2
    assert "private-error" not in capsys.readouterr().err


def test_daemon_loads_only_operator_profiles(profiles, workdir):
    env = {"XDG_CONFIG_HOME": str(workdir), "WORK4ME_RUNNER": "opencode"}
    assert not load_settings(env).catalog.contains(NAME)
    env["WORK4ME_PROFILE_DIR"] = str(profiles)
    settings = load_settings(env)
    assert settings.catalog.contains(NAME)
    assert str(profiles) not in json.dumps(settings.job_settings())
    (profiles / "invalid.json").write_text("{}")
    with pytest.raises(ConfigError, match="WORK4ME_PROFILE_DIR"):
        load_settings(env)


@pytest.mark.parametrize("reason", ["disabled", "runner", "denied", "environment", "script", "command", "profile"])
def test_stack_admission_rejects_unusable_inputs_before_enqueue(profiles, repo, workdir, reason):
    settings = dict(SETTINGS)
    if reason == "disabled":
        settings["opencodeTests"] = False
    if reason == "runner":
        settings["runner"] = "fixture"
    if reason == "denied":
        (profiles / f"{NAME}.json").write_text(json.dumps(example()))
    scripts = dict.fromkeys(["db:init", "serve", "test", "test:http"], "node check.js")
    if reason == "script":
        del scripts["serve"]
    checks = {"testProfile": NAME, "unit": ["npm", "test"], "integration": ["npm", "run", "test:http"]}
    (repo.path / "package.json").write_text(json.dumps({"scripts": scripts}))
    (repo.path / "package-lock.json").write_text('{"lockfileVersion": 3}')
    (repo.path / "work4me.json").write_text(json.dumps(checks))
    git("add", ".", cwd=repo.path)
    git("commit", "-qm", "inputs", cwd=repo.path)
    repo.sha = git("rev-parse", "HEAD", cwd=repo.path)
    if reason == "command":
        checks["integration"] = ["true"]
    if reason == "profile":
        checks["testProfile"] = "missing-profile"
    req = parse_request(submit_request(repo, "reject", testEnvRef="billing" if reason == "environment" else None,
                                       **checks))
    store = Store(workdir / "admission.db", catalog=load_catalog(profiles))
    try:
        with pytest.raises(Work4MeError) as exc:
            asyncio.run(JobService(store, ChangeNotifier(), settings).submit(req))
        assert exc.value.code == "invalid_request"
        assert store.lookup_request("reject") is None and store.claim_next(settings) is None
    finally:
        store.close()


def test_profile_directory_in_linked_checkout_is_rejected(profiles, repo, workdir):
    linked = workdir / "linked"
    git("worktree", "add", "--detach", str(linked), cwd=repo.path)
    directory = profiles.rename(linked / "profiles")
    store = Store(workdir / "linked.db", catalog=load_catalog(directory))
    req = parse_request(submit_request(repo, "linked", testProfile=NAME, testEnvRef=None))
    try:
        with pytest.raises(Work4MeError, match="outside authorized checkouts"):
            asyncio.run(JobService(store, ChangeNotifier(), SETTINGS).submit(req))
        assert store.lookup_request("linked") is None
    finally:
        store.close()


def test_single_app_pins_survive_multi_app_upgrade():
    assert parse_definition(example(), NAME).plan.snapshot()["digest"] == (
        "240636c66bbe93307e40d878c47071bc0404cb8b39999e388fb059299429f047"
    )


def test_application_graph_is_canonical_and_shared_dependencies_run_once():
    data = example("notes-web-v1")
    web, api = data["applications"]
    web["dependsOn"] = ["search", "audit"]
    data["applications"].extend([{**web, "id": name, "dependsOn": ["backend"]} for name in web["dependsOn"]])
    plan = parse_definition(data, data["id"]).plan
    assert [app.id for app in plan.applications] == ["backend", "audit", "search", "web"]
    assert plan.application.id == "web"
    assert plan.snapshot()["definition"]["cleanupOrder"] == list(reversed(plan.roles))
    web["dependsOn"].reverse()
    data["applications"].reverse()
    assert parse_definition(data, data["id"]).plan.snapshot() == plan.snapshot()
    api["port"] += 1
    assert parse_definition(data, data["id"]).plan.snapshot() != plan.snapshot()


@pytest.mark.parametrize("depends", ["backend", [None], ["db"], ["web"], ["backend", "backend"], []])
def test_invalid_dependencies_fail_during_resolution(depends):
    data = example("notes-web-v1")
    data["applications"][0]["dependsOn"] = depends
    with pytest.raises(ConfigError):
        parse_definition(data, data["id"])


def test_cycle_and_generated_role_collisions_fail_during_resolution():
    data = example("notes-web-v1")
    data["applications"][1]["dependsOn"] = ["web"]
    with pytest.raises(ConfigError, match="Cycle"):
        parse_definition(data, data["id"])
    for name in ("probe-1", "diagnose-1"):
        data = example("notes-web-v1")
        data["setup"][0]["id"] = name
        with pytest.raises(ConfigError, match="collides"):
            parse_definition(data, data["id"])


@pytest.mark.parametrize("value", [None, False, "firefox", "custom:latest", {"image": "custom"}])
def test_browser_client_is_operator_registered(value):
    data = example("notes-browser-v1")
    data["client"]["browser"] = value
    with pytest.raises(ConfigError, match="chromium"):
        parse_definition(data, data["id"])


def test_browser_selection_changes_pinned_plan():
    data = example("notes-browser-v1")
    browser = parse_definition(data, data["id"]).plan
    del data["client"]["browser"]
    http = parse_definition(data, data["id"]).plan
    assert browser.roles == http.roles
    assert browser.browser_image and http.browser_image is None
    assert browser.snapshot()["digest"] != http.snapshot()["digest"]
