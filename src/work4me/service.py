"""Job operations: submit, status, follow, retry and cancel."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from . import gitrepo
from .profile_check import validate_inputs
from .errors import ConfigError, INVALID_REQUEST, JOB_NOT_FOUND, REQUEST_CONFLICT, Work4MeError
from .model import QUEUED, RUNNING, TERMINAL_EVENT_KINDS, TERMINAL_STATES, format_job_id
from .protocol import (
    CancelRequest,
    FollowRequest,
    Request,
    RetryRequest,
    StatusRequest,
    SubmitRequest,
    retry_fingerprint,
    submit_fingerprint,
)
from .store import RequestRecord, Store

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class ChangeNotifier:
    """Wakes followers after any committed job change.

    A follower takes `waiter()` *before* reading rows, so a commit that lands
    between its read and its wait still sets the event it waits on.
    """

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def waiter(self) -> asyncio.Event:
        return self._event

    def fire(self) -> None:
        event, self._event = self._event, asyncio.Event()
        event.set()


class JobService:
    def __init__(
        self,
        store: Store,
        notifier: ChangeNotifier,
        job_settings: dict[str, Any],
        on_enqueue: Callable[[], None] = lambda: None,
        *,
        cancel_running: Callable[[int], bool] = lambda job_no: False,
        cancel_timeout: float = 60.0,
        resolve_repository: Callable[[str], Awaitable[str]] = gitrepo.resolve_repository,
        verify_commit: Callable[[str, str], Awaitable[None]] = gitrepo.verify_commit,
        follow_poll_interval: float = 1.0,
        follow_batch: int = 500,
    ) -> None:
        self._store = store
        self._notifier = notifier
        self._job_settings = job_settings
        self._on_enqueue = on_enqueue
        self._cancel_running = cancel_running
        self._cancel_timeout = cancel_timeout
        self._resolve_repository = resolve_repository
        self._verify_commit = verify_commit
        self._poll = follow_poll_interval
        self._batch = follow_batch

    async def handle(self, req: Request) -> dict[str, Any]:
        if isinstance(req, SubmitRequest):
            return await self.submit(req)
        if isinstance(req, RetryRequest):
            return self.retry(req)
        if isinstance(req, StatusRequest):
            return self.status(req.job_no)
        if isinstance(req, CancelRequest):
            return await self.cancel(req)
        raise TypeError("follow streams events; call follow()")

    # -- submit -------------------------------------------------------------

    async def submit(self, req: SubmitRequest) -> dict[str, Any]:
        record = self._store.lookup_request(req.request_id)
        if record is not None:
            return await self._replay_submit(record, req)
        # Replay is independent of the current daemon's profile settings.
        configured = self._store.catalog.contains(req.test_profile)
        if req.test_profile == "node-postgres":
            if not self._job_settings.get("orderBenchmark") or not self._job_settings.get("opencodeTests"):
                raise Work4MeError(INVALID_REQUEST, "node-postgres requires an enabled OpenCode order benchmark",
                                   field="testProfile")
            if req.test_env_ref is not None:
                raise Work4MeError(INVALID_REQUEST, "node-postgres uses a private test environment", field="testEnvRef")
        elif configured:
            if self._job_settings.get("runner") != "opencode":
                raise Work4MeError(INVALID_REQUEST, "Stack profiles require OpenCode", field="testProfile")
        elif self._job_settings.get("runner") == "opencode" and req.test_profile != "node-npm":
            raise Work4MeError(INVALID_REQUEST, "Unsupported OpenCode test profile", field="testProfile")
        repository = await self._resolve_repository(req.repository)
        await self._verify_commit(repository, req.base_commit)
        if configured:
            try:
                plan = self._store.catalog.resolve(req.test_profile, repository,
                                                   tests=self._job_settings.get("opencodeTests", False),
                                                   env_ref=req.test_env_ref)
                await validate_inputs(repository, req.base_commit, plan, (req.unit, req.integration),
                                      directory=self._store.catalog.directory)
            except ConfigError as exc:
                raise Work4MeError(INVALID_REQUEST, str(exc), field="testProfile") from exc
        fingerprint = submit_fingerprint(req, repository)
        outcome = self._store.create_job(req, repository, fingerprint, self._job_settings)
        if isinstance(outcome, RequestRecord):
            # Another connection claimed this request ID while we were checking Git.
            return await self._replay_submit(outcome, req)
        self._on_enqueue()
        return {**outcome, "duplicate": False}

    async def _replay_submit(self, record: RequestRecord, req: SubmitRequest) -> dict[str, Any]:
        job_id = format_job_id(record.job_no)
        if record.op != "submit":
            raise Work4MeError(
                REQUEST_CONFLICT,
                f"requestId {req.request_id} was already used for a retry of job {job_id}",
                requestId=req.request_id,
                jobId=job_id,
            )
        if req.repository == record.submitted_repository:
            repository = record.repository
        else:
            try:
                repository = await self._resolve_repository(req.repository)
            except Work4MeError:
                repository = None
        if repository is None or submit_fingerprint(req, repository) != record.fingerprint:
            raise Work4MeError(
                REQUEST_CONFLICT,
                f"requestId {req.request_id} was already used with different inputs for job {job_id}",
                requestId=req.request_id,
                jobId=job_id,
            )
        return self._replayed_ack(record)

    def _replayed_ack(self, record: RequestRecord) -> dict[str, Any]:
        snapshot = self._store.snapshot(record.job_no)
        assert snapshot is not None
        return {**record.ack, "state": snapshot["state"], "duplicate": True}

    # -- retry --------------------------------------------------------------

    def retry(self, req: RetryRequest) -> dict[str, Any]:
        fingerprint = retry_fingerprint(req)
        outcome = self._store.accept_retry(req, fingerprint,
                                           tests_enabled=self._job_settings.get("opencodeTests", False))
        if isinstance(outcome, RequestRecord):
            if outcome.op != "retry" or outcome.fingerprint != fingerprint:
                raise Work4MeError(
                    REQUEST_CONFLICT,
                    f"requestId {req.request_id} was already used for a different request "
                    f"({outcome.op} of job {format_job_id(outcome.job_no)})",
                    requestId=req.request_id,
                    jobId=format_job_id(outcome.job_no),
                )
            return self._replayed_ack(outcome)
        self._on_enqueue()
        return {**outcome, "duplicate": False}

    # -- cancel -------------------------------------------------------------

    async def cancel(self, req: CancelRequest) -> dict[str, Any]:
        """Stop a queued or running job and return its snapshot once it is terminal.

        The attempt fails with error kind `cancelled` and stays retryable. A job
        that is already terminal is returned unchanged.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._cancel_timeout
        requested = False
        while True:
            waiter = self._notifier.waiter()
            snapshot = self.status(req.job_no)
            if snapshot["state"] in TERMINAL_STATES:
                return snapshot
            if snapshot["state"] == QUEUED and self._store.cancel_queued(req.job_no, "Cancelled by the caller"):
                return self.status(req.job_no)
            if snapshot["state"] == RUNNING and not requested:
                requested = self._cancel_running(req.job_no)
            remaining = deadline - loop.time()
            if remaining <= 0:
                return snapshot
            try:
                await asyncio.wait_for(waiter.wait(), min(self._poll, remaining))
            except TimeoutError:
                pass

    # -- status and follow --------------------------------------------------

    def status(self, job_no: int) -> dict[str, Any]:
        snapshot = self._store.snapshot(job_no)
        if snapshot is None:
            raise _not_found(job_no)
        return snapshot

    async def follow(self, req: FollowRequest, emit: Emit) -> dict[str, Any]:
        """Replay events after `req.after_seq`, then stream new ones until the observed attempt ends.

        The observed attempt is the job's current attempt when the follow
        starts. The follow returns that attempt's terminal snapshot right after
        emitting its terminal event, even if a retry has already started the
        next attempt. A later retry continues the same sequence, so a new
        follow from the returned cursor picks up the next attempt.
        """
        cursor = req.after_seq
        observed: int | None = None
        while True:
            waiter = self._notifier.waiter()
            events, snapshot = self._store.read_follow(req.job_no, cursor, self._batch)
            if snapshot is None:
                raise _not_found(req.job_no)
            if observed is None:
                observed = snapshot["attempt"]
            for event in events:
                await emit(event)
                cursor = event["seq"]
                if event["attempt"] == observed and event["kind"] in TERMINAL_EVENT_KINDS:
                    final = self._store.attempt_snapshot(req.job_no, observed)
                    assert final is not None
                    return final
            if len(events) == self._batch:
                continue
            if (
                snapshot["state"] in TERMINAL_STATES
                and snapshot["attempt"] == observed
                and cursor >= snapshot["cursor"]
            ):
                return snapshot
            try:
                await asyncio.wait_for(waiter.wait(), self._poll)
            except TimeoutError:
                pass


def _not_found(job_no: int) -> Work4MeError:
    job_id = format_job_id(job_no)
    return Work4MeError(JOB_NOT_FOUND, f"job {job_id} does not exist", jobId=job_id)
