"""In-process service tests: concurrency and follow wakeups."""

from __future__ import annotations

import asyncio
import time

import pytest

from work4me.errors import Work4MeError
from work4me.protocol import FollowRequest, RetryRequest, parse_request
from work4me.runner import AttemptContext, AttemptFailure, FixtureExecutor, JobRunner
from work4me.service import ChangeNotifier, JobService
from work4me.store import Store

SHA = "0123456789abcdef0123456789abcdef01234567"


def submit(request_id: str, repository: str = "/srv/billing", **overrides):
    return parse_request(
        {
            "version": 1,
            "op": "submit",
            "requestId": request_id,
            "repository": repository,
            "baseCommit": SHA,
            "planMd": "# Plan",
            "specMd": "# Spec",
            "testProfile": "ci",
            "unit": ["true"],
            "integration": ["true"],
            **overrides,
        }
    )


class FakeGit:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.resolved: list[str] = []

    async def resolve(self, path: str) -> str:
        self.resolved.append(path)
        await asyncio.sleep(self.delay)
        return "/srv/billing/.git"

    async def verify(self, repository: str, sha: str) -> None:
        await asyncio.sleep(self.delay)


def make_service(tmp_path, git: FakeGit, poll: float = 30.0) -> tuple[Store, JobService]:
    notifier = ChangeNotifier()
    store = Store(tmp_path / "work4me.db", on_change=notifier.fire)
    service = JobService(
        store,
        notifier,
        {"runner": "fixture"},
        resolve_repository=git.resolve,
        verify_commit=git.verify,
        follow_poll_interval=poll,
        follow_batch=3,
    )
    return store, service


def test_concurrent_duplicate_submissions_create_one_job(tmp_path):
    async def main():
        store, service = make_service(tmp_path, FakeGit(delay=0.05))
        acks = await asyncio.gather(*(service.submit(submit("same")) for _ in range(5)))
        assert {a["jobId"] for a in acks} == {"j1"}
        assert sorted(a["duplicate"] for a in acks) == [False, True, True, True, True]
        assert store.snapshot(2) is None
        with pytest.raises(Work4MeError) as info:
            await service.submit(submit("same", planMd="# Different"))
        assert info.value.code == "request_conflict"
        # A different spelling of the same repository resolves to the same identity.
        assert (await service.submit(submit("same", repository="/srv/billing/")))["duplicate"] is True
        store.close()

    asyncio.run(main())


def test_replay_does_not_need_git_when_the_path_is_unchanged(tmp_path):
    async def main():
        git = FakeGit()
        store, service = make_service(tmp_path, git)
        await service.submit(submit("r1"))
        assert git.resolved == ["/srv/billing"]

        async def unavailable(path: str) -> str:
            raise AssertionError("replay must not touch Git")

        service._resolve_repository = unavailable
        assert (await service.submit(submit("r1")))["duplicate"] is True
        store.close()

    asyncio.run(main())


def test_follow_wakes_on_commit_without_polling(tmp_path):
    async def main():
        store, service = make_service(tmp_path, FakeGit(), poll=30.0)
        await service.submit(submit("r1"))
        received: list[dict] = []

        async def emit(event):
            received.append(event)

        follower = asyncio.create_task(service.follow(FollowRequest("j1", 1, 0), emit))
        await asyncio.sleep(0.05)
        assert [e["seq"] for e in received] == [1]

        started = time.monotonic()
        claim = store.claim_next({})
        ctx = AttemptContext(store, claim)
        for n in range(4):  # more events than one follow batch
            ctx.progress("implement", f"step {n}", feature_id=f"F{n}")
        ctx.checkpoint("test", "tests_passed", "suites passed")
        ctx.complete({"branch": "work4me/j1"}, "done")
        final = await asyncio.wait_for(follower, 2)
        assert time.monotonic() - started < 1.0
        assert final["state"] == "complete"
        assert [e["seq"] for e in received] == list(range(1, 9))
        store.close()

    asyncio.run(main())


def test_follow_of_unknown_job_and_status(tmp_path):
    async def main():
        store, service = make_service(tmp_path, FakeGit())

        async def emit(event):
            raise AssertionError("no events expected")

        with pytest.raises(Work4MeError) as info:
            await service.follow(FollowRequest("j3", 3, 0), emit)
        assert info.value.code == "job_not_found"
        with pytest.raises(Work4MeError):
            service.status(3)
        store.close()

    asyncio.run(main())


def test_runner_records_executor_failures(tmp_path):
    class Exploding:
        async def run(self, ctx):
            ctx.progress("prepare", "about to fail")
            raise RuntimeError("boom")

    class Classified:
        async def run(self, ctx):
            raise AttemptFailure("setup", "no sandbox runtime", retryable=True, stage="test")

    class Silent:
        async def run(self, ctx):
            return None

    async def main():
        store, service = make_service(tmp_path, FakeGit())
        for n, executor in enumerate((Exploding(), Classified(), Silent()), start=1):
            await service.submit(submit(f"r{n}"))
            runner = JobRunner(store, executor, {})
            await runner._run_attempt(store.claim_next({}))
        assert store.snapshot(1)["error"] == {"kind": "unclassified", "message": "RuntimeError: boom"}
        assert store.snapshot(1)["stage"] == "prepare"
        assert store.snapshot(2)["error"]["kind"] == "setup" and store.snapshot(2)["stage"] == "test"
        assert store.snapshot(3)["error"]["kind"] == "internal"
        assert all(store.snapshot(n)["retryable"] for n in (1, 2, 3))
        store.close()

    asyncio.run(main())


def test_fixture_resumes_after_the_recorded_checkpoint(tmp_path):
    async def main():
        store, service = make_service(tmp_path, FakeGit())
        prompt = 'work4me-fixture: {"failBefore": "candidate_committed", "attempts": [1]}'
        await service.submit(submit("r1", prompt=prompt))
        runner = JobRunner(store, FixtureExecutor(step_delay=0), {})
        await runner._run_attempt(store.claim_next({}))
        failed = store.snapshot(1)
        assert failed["state"] == "failed" and failed["checkpoint"] == "feature_integrated"

        service.retry(RetryRequest("r1-retry", "j1", 1))
        await runner._run_attempt(store.claim_next({}))
        events = store.read_follow(1, 0, 1000)[0]
        second = [e for e in events if e["attempt"] == 2 and e["kind"] == "progress"]
        assert [e["stage"] for e in second] == ["integrate", "test", "test", "deliver"]
        assert store.snapshot(1)["state"] == "complete"
        store.close()

    asyncio.run(main())


def test_invalid_fixture_directive_fails_without_retry(tmp_path):
    async def main():
        store, service = make_service(tmp_path, FakeGit())
        await service.submit(submit("r1", prompt="work4me-fixture: {not json"))
        await JobRunner(store, FixtureExecutor(0), {})._run_attempt(store.claim_next({}))
        snapshot = store.snapshot(1)
        assert snapshot["error"]["kind"] == "invalid_fixture" and snapshot["retryable"] is False
        store.close()

    asyncio.run(main())


def test_follow_stops_at_the_observed_attempt_when_a_retry_lands_first(tmp_path):
    async def main():
        store, service = make_service(tmp_path, FakeGit(), poll=30.0)
        await service.submit(submit("r1"))
        store.claim_next({})
        received: list[dict] = []

        async def emit(event):
            received.append(event)

        follower = asyncio.create_task(service.follow(FollowRequest("j1", 1, 0), emit))
        await asyncio.sleep(0.05)
        assert [e["kind"] for e in received] == ["accepted", "started"]
        # The failure and an accepted retry commit before the follower runs again.
        store.fail_attempt(1, 1, kind="setup", message="env missing", retryable=True, stage="test")
        service.retry(RetryRequest("r1-retry", "j1", 1))
        final = await asyncio.wait_for(follower, 2)
        assert received[-1]["kind"] == "failed" and received[-1]["attempt"] == 1
        assert final["state"] == "failed" and final["attempt"] == 1 and final["supersededByAttempt"] == 2
        assert final["error"] == {"kind": "setup", "message": "env missing"} and final["retryable"] is True
        assert final["cursor"] == received[-1]["seq"] and final["stage"] == "test"
        assert "result" not in final

        # A follow from that cursor observes the new attempt.
        claim = store.claim_next({})
        ctx = AttemptContext(store, claim)
        ctx.checkpoint("test", "plan_recorded", "planned")
        ctx.checkpoint("test", "tests_passed", "passed")
        ctx.complete({"branch": "work4me/j1"}, "done")
        more: list[dict] = []

        async def collect(event):
            more.append(event)

        final2 = await service.follow(FollowRequest("j1", 1, final["cursor"]), collect)
        assert final2["state"] == "complete" and final2["attempt"] == 2 and "supersededByAttempt" not in final2
        assert more[0]["kind"] == "retry_accepted" and more[-1]["kind"] == "complete"
        store.close()

    asyncio.run(main())


def test_runner_survives_database_errors(tmp_path):
    import sqlite3

    class FlakyStore(Store):
        claim_failures = 2
        fail_failures = 2

        def claim_next(self, settings):
            if self.claim_failures:
                self.claim_failures -= 1
                raise sqlite3.OperationalError("database is locked")
            return super().claim_next(settings)

        def fail_attempt(self, *args, **kwargs):
            if self.fail_failures:
                self.fail_failures -= 1
                raise sqlite3.OperationalError("disk I/O error")
            return super().fail_attempt(*args, **kwargs)

    class Failing:
        async def run(self, ctx):
            raise AttemptFailure("setup", "no sandbox", retryable=True, stage="testing")  # not a real stage

    async def main():
        notifier = ChangeNotifier()
        store = FlakyStore(tmp_path / "work4me.db", on_change=notifier.fire)
        git = FakeGit()
        service = JobService(store, notifier, {}, resolve_repository=git.resolve, verify_commit=git.verify)
        await service.submit(submit("r1"))
        runner = JobRunner(store, Failing(), {}, poll_interval=0.01, max_backoff=0.02)
        task = asyncio.create_task(runner.run_forever())
        for _ in range(200):
            if store.snapshot(1)["state"] == "failed":
                break
            await asyncio.sleep(0.01)
        assert not task.done()  # the runner is still alive
        task.cancel()
        snapshot = store.snapshot(1)
        assert snapshot["state"] == "failed" and snapshot["error"]["message"] == "no sandbox"
        assert snapshot["stage"] == "prepare"  # the invalid stage fell back to the attempt's stage
        assert store.claim_failures == 0 and store.fail_failures == 0
        store.close()

    asyncio.run(main())


def test_stack_admission_and_replay_after_profile_disabled(tmp_path):
    fake = FakeGit()
    store = Store(tmp_path / "state.db")

    def service(enabled, tests=True):
        return JobService(store, ChangeNotifier(), {"runner": "opencode", "orderBenchmark": enabled,
                          "opencodeTests": tests}, resolve_repository=fake.resolve, verify_commit=fake.verify)

    async def run():
        request = submit("stack", testProfile="node-postgres")
        for api, req in [(service(False), request), (service(True, False), request),
                         (service(True), submit("other", testProfile="unknown")),
                         (service(True), submit("env", testProfile="node-postgres", testEnvRef="billing"))]:
            with pytest.raises(Work4MeError) as err:
                await api.submit(req)
            assert err.value.code == "invalid_request"
            assert store.lookup_request(req.request_id) is None
        assert not fake.resolved
        ack = await service(True).submit(request)
        replay = await service(False).submit(request)
        assert replay["duplicate"] and ack["jobId"] == replay["jobId"] == "j1"

    try:
        asyncio.run(run())
    finally:
        store.close()
