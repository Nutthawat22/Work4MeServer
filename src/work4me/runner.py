"""The job runner and the deterministic fixture executor.

The runner claims one queued attempt at a time and hands it to an executor.
Executors report progress through `AttemptContext`; every write checks that the
attempt is still the job's running attempt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from .errors import ConfigError
from .git_delivery import GitDeliveryError, build_candidate, publish_candidate, publish_tested
from .model import CHECKPOINTS, DOCUMENT_PATHS, STAGES, checkpoint_index
from .store import Claim, StaleAttempt, Store

log = logging.getLogger(__name__)

T = TypeVar("T")


class AttemptFailure(Exception):
    """An executor's classified failure. The runner records it and fails the attempt."""

    def __init__(self, kind: str, message: str, *, retryable: bool, stage: str | None = None,
                 details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retryable = retryable
        self.stage = stage
        #: Structured facts about the failure, stored on the error as `details` when given.
        self.details = details


class AttemptContext:
    def __init__(self, store: Store, claim: Claim) -> None:
        self._store = store
        self.claim = claim
        self.finished = False

    @property
    def job_id(self) -> str:
        return self.claim.job_id

    @property
    def attempt(self) -> int:
        return self.claim.attempt

    def progress(self, stage: str, message: str, *, feature_id: str | None = None, suite: str | None = None) -> None:
        self._store.record_progress(
            self.claim.job_no, self.claim.attempt, stage=stage, message=message, feature_id=feature_id, suite=suite
        )

    def checkpoint(self, stage: str, checkpoint: str, message: str) -> None:
        self._store.record_progress(
            self.claim.job_no, self.claim.attempt, stage=stage, message=message, checkpoint=checkpoint
        )

    def complete(self, result: dict[str, Any], message: str) -> None:
        self._store.complete_attempt(self.claim.job_no, self.claim.attempt, result, message)
        self.finished = True

    async def ensure_git_candidate(self) -> str:
        candidate = self._store.git_candidate(self.claim.job_no)
        if candidate is None:
            candidate = await build_candidate(self.claim)
            self._store.record_git_candidate(self.claim.job_no, self.claim.attempt, candidate)
        return candidate

    def begin_stack(self, execution_id: str, engine: str, cleanup_order: Sequence[str] | None = None) -> str:
        return self._store.begin_stack(self.claim.job_no, self.attempt, execution_id, engine, cleanup_order)

    def pending_stacks(self) -> dict[str, str]:
        return {token: engine for token, (engine, _) in self.pending_stack_records().items()}

    def pending_stack_records(self) -> dict[str, tuple[str, list[str] | None]]:
        return {token: record for token, record in self._store.pending_stack_records().items()
                if f"-{self.job_id}-" in token}

    def finish_stack(self, token: str) -> None:
        self._store.finish_stack(token)

    def record_receipt(self, receipt: dict[str, Any]) -> None:
        self._store.record_receipt(self.claim.job_no, self.attempt, receipt)

    def suite_receipts(self, execution_id: str) -> list[dict[str, Any]]:
        return self._store.suite_receipts(self.claim.job_no, self.attempt, execution_id)

    def git_candidate(self) -> str | None:
        return self._store.git_candidate(self.claim.job_no)

    def record_git_candidate(self, commit: str) -> None:
        self._store.record_git_candidate(self.claim.job_no, self.claim.attempt, commit)

    def save_test_candidate(self, commit: str, *, repaired: bool = False) -> None:
        self._store.save_test_candidate(self.claim.job_no, self.claim.attempt, commit, repaired=repaired)

    def dispatch_repair(self, limit: int) -> int | None:
        return self._store.dispatch_repair(self.claim.job_no, self.claim.attempt, limit)

    def repair_rounds_used(self) -> int:
        return self._store.repair_rounds_used(self.claim.job_no)

    def reviewed_commit(self) -> str | None:
        return self._store.reviewed_commit(self.claim.job_no)

    def record_reviewed_commit(self, commit: str) -> None:
        self._store.record_reviewed_commit(self.claim.job_no, self.claim.attempt, commit)


class Executor(Protocol):
    async def run(self, ctx: AttemptContext) -> None: ...


class JobRunner:
    def __init__(
        self,
        store: Store,
        executor: Executor,
        settings: dict[str, Any],
        *,
        poll_interval: float = 1.0,
        max_backoff: float = 5.0,
    ) -> None:
        self._store = store
        self._executor = executor
        self._settings = settings
        self._poll = poll_interval
        self._max_backoff = max_backoff
        self._wake = asyncio.Event()
        self._current: tuple[int, asyncio.Task[None]] | None = None
        self._cancel_requested: int | None = None

    def wake(self) -> None:
        self._wake.set()

    def request_cancel(self, job_no: int) -> bool:
        """Stop the executor of `job_no` if it is the running attempt. The attempt then fails as cancelled."""
        if self._current is None or self._current[0] != job_no or self._current[1].done():
            return False
        self._cancel_requested = job_no
        self._current[1].cancel()
        return True

    async def _persist(self, what: str, write: Callable[[], T]) -> T:
        """Run a store write, retrying database errors (locked, I/O, full) with backoff.

        The runner must not abandon an attempt in `running`, and one failed
        write must not stop the daemon, so it waits for the store to recover.
        """
        delay = 0.05
        while True:
            try:
                return write()
            except sqlite3.Error as exc:
                log.error("cannot %s: %s; retrying in %.2fs", what, exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, self._max_backoff)

    async def run_forever(self) -> None:
        while True:
            self._wake.clear()
            claim = await self._persist("claim the next attempt", lambda: self._store.claim_next(self._settings))
            if claim is None:
                try:
                    await asyncio.wait_for(self._wake.wait(), self._poll)
                except TimeoutError:
                    pass
                continue
            await self._run_attempt(claim)

    async def _run_attempt(self, claim: Claim) -> None:
        ctx = AttemptContext(self._store, claim)
        self._cancel_requested = None
        log.info("%s attempt %d started after %s", claim.job_id, claim.attempt, claim.resume_checkpoint)
        try:
            runner = claim.settings.get("runner")
            if claim.admitted_runner != runner and "opencode" in (claim.admitted_runner, runner):
                raise AttemptFailure("setup", f"Restart the daemon with the job's runner ({claim.admitted_runner})",
                                     retryable=True)
            if claim.profile_snapshot is not None:
                try:
                    self._store.catalog.recheck(claim.profile_snapshot, claim.inputs["testProfile"], claim.repository,
                                                tests=claim.settings.get("opencodeTests", False))
                except ConfigError as exc:
                    raise AttemptFailure("profile", f"{exc}. Submit a new job", retryable=False) from exc
                raise AttemptFailure("profile", "Generic profile execution is not enabled", retryable=True)
            execution = asyncio.create_task(self._executor.run(ctx), name=f"work4me-{claim.job_id}")
            self._current = (claim.job_no, execution)
            try:
                await execution
            finally:
                self._current = None
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self._cancel_requested != claim.job_no or (current is not None and current.cancelling()):
                # Shutdown. Startup reconciliation fails the attempt at its last checkpoint.
                raise
            self._cancel_requested = None
            await self._fail(ctx, "cancelled", "Cancelled by the caller", True, None)
            return
        except StaleAttempt as exc:
            log.warning("%s: %s", claim.job_id, exc)
            return
        except AttemptFailure as failure:
            if self._cancel_requested == claim.job_no:
                self._cancel_requested = None
                await self._fail(ctx, "cancelled", f"Cancelled by the caller ({failure.message})", True, None)
                return
            await self._fail(ctx, failure.kind, failure.message, failure.retryable, failure.stage, failure.details)
            return
        except Exception as exc:
            log.exception("%s attempt %d raised an unclassified error", claim.job_id, claim.attempt)
            await self._fail(ctx, "unclassified", f"{type(exc).__name__}: {exc}", True, None)
            return
        if not ctx.finished:
            await self._fail(ctx, "internal", "the executor returned without completing the job", True, None)
            return
        log.info("%s attempt %d complete", claim.job_id, claim.attempt)

    async def _fail(self, ctx: AttemptContext, kind: str, message: str, retryable: bool, stage: str | None,
                    details: dict[str, Any] | None = None) -> None:
        try:
            await self._persist(
                f"record the failure of {ctx.job_id} attempt {ctx.attempt}",
                lambda: self._store.fail_attempt(
                    ctx.claim.job_no, ctx.claim.attempt, kind=kind, message=message, retryable=retryable, stage=stage,
                    details=details,
                ),
            )
            log.info("%s attempt %d failed (%s): %s", ctx.job_id, ctx.attempt, kind, message)
            if details:
                log.info("%s attempt %d failure details: %s", ctx.job_id, ctx.attempt, json.dumps(details))
        except StaleAttempt as exc:
            log.warning("%s: %s", ctx.job_id, exc)


# -- fixture ----------------------------------------------------------------

FIXTURE_DIRECTIVE = "work4me-fixture:"

# Each phase ends at the checkpoint it verifies. A resumed attempt skips every
# phase at or before the job's recorded checkpoint.
_FIXTURE_PHASES: tuple[tuple[str, tuple[tuple[str, str, dict[str, str]], ...]], ...] = (
    (
        "plan_recorded",
        (
            ("prepare", "Prepared the fixture workspace (no Git changes)", {}),
            ("plan", "Recorded fixture plan with features F1 and F2", {}),
        ),
    ),
    (
        "feature_integrated",
        (
            ("implement", "Fixture feature F1 implemented", {"feature_id": "F1"}),
            ("implement", "Fixture feature F2 implemented", {"feature_id": "F2"}),
            ("integrate", "Integrated fixture features F1 and F2", {}),
        ),
    ),
    ("candidate_committed", (("integrate", "Committed fixture candidate with completion documents", {}),)),
    (
        "tests_passed",
        (
            ("test", "Fixture unit suite passed", {"suite": "unit"}),
            ("test", "Fixture integration suite passed", {"suite": "integration"}),
        ),
    ),
    ("delivery_verified", (("deliver", "Verified fixture delivery", {}),)),
)


@dataclass(frozen=True)
class FixtureDirective:
    """Test control parsed from a `work4me-fixture: {...}` line in the job prompt."""

    fail_before: str | None = None
    kind: str = "setup"
    message: str = "fixture failure"
    retryable: bool = True
    attempts: tuple[int, ...] = (1,)
    step_delay: float | None = None

    @classmethod
    def from_prompt(cls, prompt: str | None) -> FixtureDirective:
        for line in (prompt or "").splitlines():
            if line.strip().startswith(FIXTURE_DIRECTIVE):
                return cls._parse(line.strip()[len(FIXTURE_DIRECTIVE) :])
        return cls()

    @classmethod
    def _parse(cls, text: str) -> FixtureDirective:
        def bad(reason: str) -> AttemptFailure:
            return AttemptFailure("invalid_fixture", f"invalid fixture directive: {reason}", retryable=False)

        try:
            data = json.loads(text)
        except ValueError as exc:
            raise bad(str(exc)) from None
        if not isinstance(data, dict):
            raise bad("expected a JSON object")
        unknown = set(data) - {"failBefore", "kind", "message", "retryable", "attempts", "stepDelay"}
        if unknown:
            raise bad(f"unknown keys {sorted(unknown)}")
        fail_before = data.get("failBefore")
        if fail_before is not None and fail_before not in CHECKPOINTS[1:]:
            raise bad(f"failBefore must be one of {CHECKPOINTS[1:]}")
        attempts = data.get("attempts", [1])
        if not isinstance(attempts, list) or not all(isinstance(a, int) for a in attempts):
            raise bad("attempts must be a list of integers")
        delay = data.get("stepDelay")
        if delay is not None and (not isinstance(delay, (int, float)) or not 0 <= delay <= 60):
            raise bad("stepDelay must be between 0 and 60")
        return cls(
            fail_before=fail_before,
            kind=str(data.get("kind", "setup")),
            message=str(data.get("message", "fixture failure")),
            retryable=bool(data.get("retryable", True)),
            attempts=tuple(attempts),
            step_delay=None if delay is None else float(delay),
        )


class FixtureExecutor:
    """Simulate coding and tests, optionally publishing a real Git commit."""

    def __init__(self, step_delay: float, *, deliver_git: bool = False) -> None:
        self._step_delay = step_delay
        self._deliver_git = deliver_git

    async def run(self, ctx: AttemptContext) -> None:
        directive = FixtureDirective.from_prompt(ctx.claim.prompt)
        delay = self._step_delay if directive.step_delay is None else directive.step_delay
        resume = checkpoint_index(ctx.claim.resume_checkpoint)
        for target, steps in _FIXTURE_PHASES:
            if checkpoint_index(target) <= resume:
                continue
            stage = steps[-1][0]
            for step_stage, message, extra in steps:
                await asyncio.sleep(delay)
                ctx.progress(step_stage, message, **extra)
            await asyncio.sleep(delay)
            if directive.fail_before == target and ctx.attempt in directive.attempts:
                raise AttemptFailure(directive.kind, directive.message, retryable=directive.retryable, stage=stage)
            if self._deliver_git and target == "candidate_committed":
                try:
                    # Like the OpenCode runner: the reviewed change is on the branch before testing.
                    candidate = await ctx.ensure_git_candidate()
                    if ctx.reviewed_commit() != candidate:
                        await publish_candidate(ctx.claim, candidate)
                        ctx.record_reviewed_commit(candidate)
                except GitDeliveryError as exc:
                    raise AttemptFailure("git", str(exc), retryable=True, stage=stage) from exc
            if target == "delivery_verified":
                result = {
                    "branch": ctx.claim.result_branch,
                    "commit": ctx.claim.base_commit,
                    "documents": list(DOCUMENT_PATHS),
                    "unit": "passed",
                    "integration": "passed",
                    "fixture": True,
                }
                if self._deliver_git:
                    try:
                        candidate = await ctx.ensure_git_candidate()
                        if ctx.reviewed_commit() != candidate:
                            await publish_candidate(ctx.claim, candidate)
                            ctx.record_reviewed_commit(candidate)
                        tested = await publish_tested(ctx.claim, candidate, candidate,
                                                      f"Work4Me fixture tests passed for {ctx.job_id}\n")
                    except GitDeliveryError as exc:
                        raise AttemptFailure("git", str(exc), retryable=True, stage=stage) from exc
                    result.update(commit=tested, reviewedCommit=candidate, testedCommit=tested, gitDelivered=True)
                    ctx.complete(result, f"Published {ctx.claim.result_branch} with fixture documents and simulated tests")
                else:
                    ctx.complete(result, f"Delivered {ctx.claim.result_branch} (fixture result; no Git changes)")
                return
            ctx.checkpoint(stage, target, f"Verified checkpoint {target} (fixture)")


def build_executor(runner: str, step_delay: float) -> Executor:
    if runner in ("fixture", "git-fixture"):
        return FixtureExecutor(step_delay, deliver_git=runner == "git-fixture")
    raise ValueError(f"unknown runner {runner}")


assert all(stage in STAGES for _, steps in _FIXTURE_PHASES for stage, _, _ in steps)
