"""SQLite job store.

Every state change commits together with the event that announces it, so a
reader never sees a state without its event or an event without its state. The
store is used from the daemon's event-loop thread only; transactions never span
an `await`, so they never stay open across external work.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .catalog import Catalog
from .errors import ConfigError, JOB_NOT_FAILED, JOB_NOT_FOUND, NOT_RETRYABLE, Work4MeError
from .model import (
    CHECKPOINTS,
    COMPLETE,
    FAILED,
    QUEUED,
    RESUME_STAGE,
    RUNNING,
    STAGES,
    STATES,
    checkpoint_index,
    format_job_id,
    result_branch,
    utc_now,
)
from .protocol import RetryRequest, SubmitRequest, canonical_json, submit_inputs

SCHEMA_VERSION = 2

_RECEIPTS = """
CREATE TABLE suite_receipts (
    job_no INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    execution_id TEXT NOT NULL,
    suite TEXT NOT NULL CHECK (suite IN ('unit', 'integration')),
    receipt_json TEXT NOT NULL,
    PRIMARY KEY (job_no, attempt, execution_id, suite),
    FOREIGN KEY (job_no, attempt) REFERENCES attempts (job_no, attempt)
)
"""


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


_SCHEMA = f"""
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE jobs (
    job_no INTEGER PRIMARY KEY AUTOINCREMENT,
    repository TEXT NOT NULL,
    submitted_repository TEXT NOT NULL,
    base_commit TEXT NOT NULL,
    inputs_json TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    plan_md BLOB NOT NULL,
    spec_md BLOB NOT NULL,
    prompt BLOB,
    result_branch TEXT UNIQUE,
    admission_settings_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN {_in(STATES)}),
    stage TEXT CHECK (stage IS NULL OR stage IN {_in(STAGES)}),
    checkpoint TEXT NOT NULL CHECK (checkpoint IN {_in(CHECKPOINTS)}),
    current_attempt INTEGER NOT NULL,
    repair_rounds_used INTEGER NOT NULL DEFAULT 0,
    last_seq INTEGER NOT NULL DEFAULT 0,
    error_json TEXT,
    retryable INTEGER CHECK (retryable IS NULL OR retryable IN (0, 1)),
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE attempts (
    job_no INTEGER NOT NULL REFERENCES jobs (job_no),
    attempt INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN {_in(STATES)}),
    resume_checkpoint TEXT NOT NULL CHECK (resume_checkpoint IN {_in(CHECKPOINTS)}),
    queued_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    settings_json TEXT,
    error_json TEXT,
    PRIMARY KEY (job_no, attempt)
);
CREATE INDEX attempts_by_state ON attempts (state);
{_RECEIPTS};

CREATE TABLE requests (
    request_id TEXT PRIMARY KEY,
    op TEXT NOT NULL CHECK (op IN ('submit', 'retry')),
    fingerprint TEXT NOT NULL,
    job_no INTEGER NOT NULL REFERENCES jobs (job_no),
    attempt INTEGER NOT NULL,
    ack_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE events (
    job_no INTEGER NOT NULL REFERENCES jobs (job_no),
    seq INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    time TEXT NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN {_in(STATES)}),
    stage TEXT,
    checkpoint TEXT NOT NULL,
    message TEXT NOT NULL,
    feature_id TEXT,
    suite TEXT,
    PRIMARY KEY (job_no, seq)
) WITHOUT ROWID;
"""


class StaleAttempt(Exception):
    """The attempt a runner is writing for is no longer the job's running attempt."""


@dataclass(frozen=True)
class RequestRecord:
    request_id: str
    op: str
    fingerprint: str
    job_no: int
    attempt: int
    ack: dict[str, Any]
    submitted_repository: str
    repository: str


@dataclass(frozen=True)
class Claim:
    job_no: int
    attempt: int
    resume_checkpoint: str
    repository: str
    base_commit: str
    result_branch: str
    plan_md: str
    spec_md: str
    prompt: str | None
    inputs: dict[str, Any]
    settings: dict[str, Any]
    admitted_runner: str | None = None
    profile_snapshot: dict[str, Any] | None = None

    @property
    def job_id(self) -> str:
        return format_job_id(self.job_no)


class Store:
    def __init__(self, path: Path, on_change: Callable[[], None] | None = None, *, catalog: Catalog = Catalog()) -> None:
        self.catalog = catalog
        self._on_change = on_change
        self._changed = False
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=True)
        self._db.row_factory = sqlite3.Row
        os.chmod(path, 0o600)
        self._db.execute("PRAGMA busy_timeout = 5000")
        mode = self._db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if mode.lower() != "wal":
            raise RuntimeError(f"SQLite refused WAL mode for {path} (got {mode})")
        # FULL makes each acknowledged commit durable before the reply is sent.
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def close(self) -> None:
        self._db.close()

    # -- transactions -------------------------------------------------------

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        self._changed = False
        try:
            yield self._db
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                with suppress(sqlite3.Error):
                    self._db.execute("ROLLBACK")
            self._changed = False
            raise
        if self._changed and self._on_change is not None:
            self._changed = False
            self._on_change()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN")
        try:
            yield self._db
        finally:
            self._db.execute("COMMIT")

    def _migrate(self) -> None:
        with self._write() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone()
            if not exists:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
                return
            row = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            version = int(row["value"]) if row else None
            if version == 1:
                db.execute(_RECEIPTS)
                db.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
                return
            if version != SCHEMA_VERSION:
                raise RuntimeError(f"unsupported state database schema version {version}; expected {SCHEMA_VERSION}")

    # -- events -------------------------------------------------------------

    def _append_event(
        self,
        db: sqlite3.Connection,
        job_no: int,
        *,
        attempt: int,
        kind: str,
        message: str,
        feature_id: str | None = None,
        suite: str | None = None,
    ) -> int:
        """Append an event describing the job row as it is now, inside the current transaction."""
        job = db.execute(
            "SELECT state, stage, checkpoint, last_seq FROM jobs WHERE job_no = ?", (job_no,)
        ).fetchone()
        seq = job["last_seq"] + 1
        now = utc_now()
        db.execute(
            "INSERT INTO events (job_no, seq, attempt, time, kind, state, stage, checkpoint, message, feature_id, suite)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_no, seq, attempt, now, kind, job["state"], job["stage"], job["checkpoint"], message, feature_id, suite),
        )
        db.execute("UPDATE jobs SET last_seq = ?, updated_at = ? WHERE job_no = ?", (seq, now, job_no))
        self._changed = True
        return seq

    # -- admission ----------------------------------------------------------

    def lookup_request(self, request_id: str) -> RequestRecord | None:
        with self._read() as db:
            return self._request(db, request_id)

    def _request(self, db: sqlite3.Connection, request_id: str) -> RequestRecord | None:
        row = db.execute(
            "SELECT r.*, j.submitted_repository, j.repository FROM requests r"
            " JOIN jobs j ON j.job_no = r.job_no WHERE r.request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            return None
        return RequestRecord(
            request_id=row["request_id"],
            op=row["op"],
            fingerprint=row["fingerprint"],
            job_no=row["job_no"],
            attempt=row["attempt"],
            ack=json.loads(row["ack_json"]),
            submitted_repository=row["submitted_repository"],
            repository=row["repository"],
        )

    def create_job(
        self, req: SubmitRequest, repository: str, fingerprint: str, settings: dict[str, Any]
    ) -> dict[str, Any] | RequestRecord:
        """Persist a new job, its first attempt, the request and the acceptance event atomically.

        `settings` are the admitting daemon's settings. Each attempt also
        records the settings of the daemon that runs it, when it is claimed.

        Returns the acknowledgement, or the existing record if the request ID
        was claimed after the caller's first lookup.
        """
        with self._write() as db:
            existing = self._request(db, req.request_id)
            if existing is not None:
                return existing
            now = utc_now()
            if settings.get("runner") == "opencode" and self.catalog.contains(req.test_profile):
                plan = self.catalog.resolve(req.test_profile, repository, tests=settings.get("opencodeTests", False),
                                            env_ref=req.test_env_ref)
                settings = {**settings, "profileSnapshot": plan.snapshot()}
            inputs = submit_inputs(req, repository)
            inputs_json = canonical_json(inputs).decode("utf-8")
            cursor = db.execute(
                "INSERT INTO jobs (repository, submitted_repository, base_commit, inputs_json, request_fingerprint,"
                " plan_md, spec_md, prompt, admission_settings_json, state, stage, checkpoint, current_attempt,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'inputs_accepted', 1, ?, ?)",
                (
                    repository,
                    req.repository,
                    req.base_commit,
                    inputs_json,
                    fingerprint,
                    req.plan_md.encode("utf-8"),
                    req.spec_md.encode("utf-8"),
                    None if req.prompt is None else req.prompt.encode("utf-8"),
                    json.dumps(settings, sort_keys=True),
                    QUEUED,
                    now,
                    now,
                ),
            )
            job_no = cursor.lastrowid
            assert job_no is not None
            job_id = format_job_id(job_no)
            db.execute("UPDATE jobs SET result_branch = ? WHERE job_no = ?", (result_branch(job_no), job_no))
            db.execute(
                "INSERT INTO attempts (job_no, attempt, request_id, state, resume_checkpoint, queued_at)"
                " VALUES (?, 1, ?, ?, 'inputs_accepted', ?)",
                (job_no, req.request_id, QUEUED, now),
            )
            seq = self._append_event(
                db,
                job_no,
                attempt=1,
                kind="accepted",
                message=f"Accepted request {req.request_id}: pinned {req.base_commit[:12]} in {repository}",
            )
            ack = {
                "type": "ack",
                "op": "submit",
                "requestId": req.request_id,
                "jobId": job_id,
                "attempt": 1,
                "state": QUEUED,
                "cursor": seq,
            }
            db.execute(
                "INSERT INTO requests (request_id, op, fingerprint, job_no, attempt, ack_json, created_at)"
                " VALUES (?, 'submit', ?, ?, 1, ?, ?)",
                (req.request_id, fingerprint, job_no, json.dumps(ack), now),
            )
            return ack

    def accept_retry(self, req: RetryRequest, fingerprint: str, *, tests_enabled: bool = True) -> dict[str, Any] | RequestRecord:
        """Create the next attempt for a retryable failed job and requeue it, atomically."""
        with self._write() as db:
            existing = self._request(db, req.request_id)
            if existing is not None:
                return existing
            job = db.execute("SELECT * FROM jobs WHERE job_no = ?", (req.job_no,)).fetchone()
            if job is None:
                raise Work4MeError(JOB_NOT_FOUND, f"job {req.job_id} does not exist", jobId=req.job_id)
            if job["state"] != FAILED:
                raise Work4MeError(
                    JOB_NOT_FAILED,
                    f"job {req.job_id} is {job['state']}; only a failed job can be retried",
                    jobId=req.job_id,
                    state=job["state"],
                )
            if not job["retryable"]:
                raise Work4MeError(
                    NOT_RETRYABLE,
                    f"job {req.job_id} failed with a non-retryable error; submit a new job",
                    jobId=req.job_id,
                    error=json.loads(job["error_json"]) if job["error_json"] else None,
                )
            pinned = json.loads(job["admission_settings_json"]).get("profileSnapshot")
            if pinned is not None:
                try:
                    self.catalog.recheck(pinned, json.loads(job["inputs_json"])["testProfile"],
                                         job["repository"], tests=tests_enabled)
                except ConfigError as exc:
                    raise Work4MeError(NOT_RETRYABLE, f"{exc}. Submit a new job", jobId=req.job_id) from exc
            now = utc_now()
            attempt = job["current_attempt"] + 1
            checkpoint = job["checkpoint"]
            db.execute(
                "INSERT INTO attempts (job_no, attempt, request_id, state, resume_checkpoint, queued_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (req.job_no, attempt, req.request_id, QUEUED, checkpoint, now),
            )
            db.execute(
                "UPDATE jobs SET state = ?, stage = NULL, current_attempt = ?, error_json = NULL,"
                " retryable = NULL WHERE job_no = ?",
                (QUEUED, attempt, req.job_no),
            )
            seq = self._append_event(
                db,
                req.job_no,
                attempt=attempt,
                kind="retry_accepted",
                message=f"Accepted retry {req.request_id}: attempt {attempt} resumes after {checkpoint}",
            )
            ack = {
                "type": "ack",
                "op": "retry",
                "requestId": req.request_id,
                "jobId": req.job_id,
                "attempt": attempt,
                "state": QUEUED,
                "cursor": seq,
            }
            db.execute(
                "INSERT INTO requests (request_id, op, fingerprint, job_no, attempt, ack_json, created_at)"
                " VALUES (?, 'retry', ?, ?, ?, ?, ?)",
                (req.request_id, fingerprint, req.job_no, attempt, json.dumps(ack), now),
            )
            return ack

    # -- runner transitions -------------------------------------------------

    def claim_next(self, settings: dict[str, Any]) -> Claim | None:
        """Move the oldest queued attempt to running and return what the runner needs.

        `settings` are the effective non-secret settings the attempt runs with;
        they are recorded on the attempt. The job enters the stage implied by
        its resume checkpoint, so a running or failed attempt always has a stage.
        """
        with self._write() as db:
            row = db.execute(
                "SELECT a.job_no, a.attempt, a.resume_checkpoint FROM attempts a"
                " JOIN jobs j ON j.job_no = a.job_no AND j.current_attempt = a.attempt"
                " WHERE a.state = ? AND j.state = ? ORDER BY a.rowid LIMIT 1",
                (QUEUED, QUEUED),
            ).fetchone()
            if row is None:
                return None
            job_no, attempt = row["job_no"], row["attempt"]
            now = utc_now()
            db.execute(
                "UPDATE attempts SET state = ?, started_at = ?, settings_json = ? WHERE job_no = ? AND attempt = ?",
                (RUNNING, now, json.dumps(settings, sort_keys=True), job_no, attempt),
            )
            db.execute(
                "UPDATE jobs SET state = ?, stage = ? WHERE job_no = ?",
                (RUNNING, RESUME_STAGE[row["resume_checkpoint"]], job_no),
            )
            self._append_event(
                db,
                job_no,
                attempt=attempt,
                kind="started",
                message=f"Attempt {attempt} started after checkpoint {row['resume_checkpoint']}",
            )
            job = db.execute("SELECT * FROM jobs WHERE job_no = ?", (job_no,)).fetchone()
            return Claim(
                job_no=job_no,
                attempt=attempt,
                resume_checkpoint=row["resume_checkpoint"],
                repository=job["repository"],
                base_commit=job["base_commit"],
                result_branch=job["result_branch"],
                plan_md=job["plan_md"].decode("utf-8"),
                spec_md=job["spec_md"].decode("utf-8"),
                prompt=None if job["prompt"] is None else job["prompt"].decode("utf-8"),
                inputs=json.loads(job["inputs_json"]),
                settings=settings,
                admitted_runner=json.loads(job["admission_settings_json"]).get("runner"),
                profile_snapshot=json.loads(job["admission_settings_json"]).get("profileSnapshot"),
            )

    def _running_job(self, db: sqlite3.Connection, job_no: int, attempt: int) -> sqlite3.Row:
        job = db.execute("SELECT * FROM jobs WHERE job_no = ?", (job_no,)).fetchone()
        if job is None or job["state"] != RUNNING or job["current_attempt"] != attempt:
            raise StaleAttempt(f"{format_job_id(job_no)} attempt {attempt} is no longer running")
        return job

    def begin_stack(self, job_no: int, attempt: int, execution_id: str, engine: str,
                    cleanup_order: Sequence[str] | None = None) -> str:
        """Journal ownership before the first Docker mutation, even if its reply is lost.

        The cleanup order is persisted with the engine so that recovery never needs the
        profile that created the stack. Without one, recovery uses the legacy order roles.
        """
        with self._write() as db:
            self._running_job(db, job_no, attempt)
            db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('stack_owner', ?)", (uuid4().hex,))
            owner = db.execute("SELECT value FROM meta WHERE key = 'stack_owner'").fetchone()[0]
            token = f"{owner}-j{job_no}-a{attempt}-{execution_id}"
            value = engine if cleanup_order is None else json.dumps(
                {"engine": engine, "cleanupOrder": list(cleanup_order)}, separators=(",", ":"))
            db.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f"stack_pending:{token}", value))
            return token

    def pending_stacks(self) -> dict[str, str]:
        """Map each unfinished ownership token to the Docker engine that created it."""
        return {token: engine for token, (engine, _) in self.pending_stack_records().items()}

    def pending_stack_records(self) -> dict[str, tuple[str, list[str] | None]]:
        """Map each unfinished token to (engine, persisted cleanup order or None for legacy stacks).

        A record that cannot be decoded keeps its raw value as the engine, so cleanup
        fails closed on an engine mismatch instead of guessing resource names.
        """
        with self._read() as db:
            rows = db.execute("SELECT key, value FROM meta WHERE key GLOB 'stack_pending:*'").fetchall()
        records: dict[str, tuple[str, list[str] | None]] = {}
        for row in rows:
            token, value = row["key"].removeprefix("stack_pending:"), row["value"]
            order = None
            if value.startswith("{"):
                try:
                    data = json.loads(value)
                    value, order = data["engine"], data["cleanupOrder"]
                except (ValueError, KeyError, TypeError):
                    order = []
            records[token] = (value, order)
        return records

    def finish_stack(self, token: str) -> None:
        with self._write() as db:
            db.execute("DELETE FROM meta WHERE key = ?", (f"stack_pending:{token}",))

    def record_receipt(self, job_no: int, attempt: int, receipt: dict[str, Any]) -> None:
        with self._write() as db:
            self._running_job(db, job_no, attempt)
            db.execute(
                "INSERT INTO suite_receipts (job_no, attempt, execution_id, suite, receipt_json) VALUES (?, ?, ?, ?, ?)",
                (job_no, attempt, receipt["executionId"], receipt["suite"], json.dumps(receipt)),
            )

    def suite_receipts(self, job_no: int, attempt: int, execution_id: str) -> list[dict[str, Any]]:
        with self._read() as db:
            rows = db.execute(
                "SELECT receipt_json FROM suite_receipts WHERE job_no = ? AND attempt = ? AND execution_id = ?",
                (job_no, attempt, execution_id),
            )
            return [json.loads(row["receipt_json"]) for row in rows]

    def git_candidate(self, job_no: int) -> str | None:
        with self._read() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (f"git_candidate:{job_no}",)).fetchone()
        return row["value"] if row else None

    def record_git_candidate(self, job_no: int, attempt: int, commit: str) -> None:
        with self._write() as db:
            self._running_job(db, job_no, attempt)
            db.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f"git_candidate:{job_no}", commit))

    def save_test_candidate(self, job_no: int, attempt: int, commit: str, *, repaired: bool) -> None:
        with self._write() as db:
            self._running_job(db, job_no, attempt)
            db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"git_candidate:{job_no}", commit))
            if repaired:
                db.execute("DELETE FROM meta WHERE key = ?", (f"repair_pending:{job_no}",))

    def dispatch_repair(self, job_no: int, attempt: int, limit: int) -> int | None:
        """Reserve a repair once. After interruption, redispatch that round on the saved tree."""
        with self._write() as db:
            job = self._running_job(db, job_no, attempt)
            used = job["repair_rounds_used"]
            key = f"repair_pending:{job_no}"
            if db.execute("SELECT 1 FROM meta WHERE key = ?", (key,)).fetchone():
                return used
            if used >= limit:
                return None
            round_no = used + 1
            db.execute("UPDATE jobs SET repair_rounds_used = ? WHERE job_no = ?", (round_no, job_no))
            db.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, str(round_no)))
            self._append_event(db, job_no, attempt=attempt, kind="progress",
                               message=f"Reserved code repair turn {round_no} of {limit}")
            return round_no

    def repair_rounds_used(self, job_no: int) -> int:
        with self._read() as db:
            return db.execute("SELECT repair_rounds_used FROM jobs WHERE job_no = ?", (job_no,)).fetchone()[0]

    def reviewed_commit(self, job_no: int) -> str | None:
        """The reviewed commit already published on the job's branch, if any."""
        with self._read() as db:
            return self._reviewed_commit(db, job_no)

    @staticmethod
    def _reviewed_commit(db: sqlite3.Connection, job_no: int) -> str | None:
        row = db.execute("SELECT value FROM meta WHERE key = ?", (f"reviewed_commit:{job_no}",)).fetchone()
        return row["value"] if row else None

    def record_reviewed_commit(self, job_no: int, attempt: int, commit: str) -> None:
        with self._write() as db:
            self._running_job(db, job_no, attempt)
            db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"reviewed_commit:{job_no}", commit))

    def record_progress(
        self,
        job_no: int,
        attempt: int,
        *,
        stage: str,
        message: str,
        checkpoint: str | None = None,
        feature_id: str | None = None,
        suite: str | None = None,
    ) -> int:
        """Record progress for the running attempt, optionally advancing the verified checkpoint."""
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage}")
        with self._write() as db:
            job = self._running_job(db, job_no, attempt)
            kind = "progress"
            if checkpoint is not None:
                if checkpoint_index(checkpoint) <= checkpoint_index(job["checkpoint"]):
                    raise ValueError(f"checkpoint {checkpoint} does not advance past {job['checkpoint']}")
                if checkpoint == "delivery_verified":
                    raise ValueError("delivery_verified is recorded by complete_attempt")
                db.execute("UPDATE jobs SET stage = ?, checkpoint = ? WHERE job_no = ?", (stage, checkpoint, job_no))
                kind = "checkpoint"
            else:
                db.execute("UPDATE jobs SET stage = ? WHERE job_no = ?", (stage, job_no))
            return self._append_event(
                db, job_no, attempt=attempt, kind=kind, message=message, feature_id=feature_id, suite=suite
            )

    def fail_attempt(
        self,
        job_no: int,
        attempt: int,
        *,
        kind: str,
        message: str,
        retryable: bool,
        stage: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> int:
        with self._write() as db:
            job = self._running_job(db, job_no, attempt)
            if stage not in STAGES:
                stage = job["stage"] or RESUME_STAGE[job["checkpoint"]]
            error: dict[str, Any] = {"kind": kind, "message": message}
            if details:
                error["details"] = details
            now = utc_now()
            db.execute(
                "UPDATE jobs SET state = ?, stage = ?, error_json = ?, retryable = ? WHERE job_no = ?",
                (FAILED, stage, json.dumps(error), int(retryable), job_no),
            )
            db.execute(
                "UPDATE attempts SET state = ?, ended_at = ?, error_json = ? WHERE job_no = ? AND attempt = ?",
                (FAILED, now, json.dumps(error), job_no, attempt),
            )
            retry_hint = "retryable" if retryable else "not retryable"
            return self._append_event(
                db, job_no, attempt=attempt, kind="failed", message=f"Failed ({kind}, {retry_hint}): {message}"
            )

    def cancel_queued(self, job_no: int, message: str) -> bool:
        """Fail a queued job's waiting attempt as cancelled. False if the job is not queued."""
        with self._write() as db:
            job = db.execute("SELECT * FROM jobs WHERE job_no = ?", (job_no,)).fetchone()
            if job is None or job["state"] != QUEUED:
                return False
            attempt = job["current_attempt"]
            error = {"kind": "cancelled", "message": message}
            now = utc_now()
            db.execute(
                "UPDATE jobs SET state = ?, stage = ?, error_json = ?, retryable = 1 WHERE job_no = ?",
                (FAILED, RESUME_STAGE[job["checkpoint"]], json.dumps(error), job_no),
            )
            db.execute(
                "UPDATE attempts SET state = ?, ended_at = ?, error_json = ? WHERE job_no = ? AND attempt = ?",
                (FAILED, now, json.dumps(error), job_no, attempt),
            )
            self._append_event(
                db, job_no, attempt=attempt, kind="failed", message=f"Failed (cancelled, retryable): {message}"
            )
            return True

    def complete_attempt(self, job_no: int, attempt: int, result: dict[str, Any], message: str) -> int:
        """Persist the delivery receipt, `delivery_verified`, the terminal event and `complete` together.

        Only a job whose verified checkpoint is `tests_passed` can complete.
        """
        with self._write() as db:
            job = self._running_job(db, job_no, attempt)
            if job["checkpoint"] != "tests_passed":
                raise ValueError(f"cannot complete from checkpoint {job['checkpoint']}; tests_passed is required")
            now = utc_now()
            db.execute(
                "UPDATE jobs SET state = ?, stage = 'deliver', checkpoint = 'delivery_verified', result_json = ?,"
                " error_json = NULL, retryable = NULL WHERE job_no = ?",
                (COMPLETE, json.dumps(result, sort_keys=True), job_no),
            )
            db.execute(
                "UPDATE attempts SET state = ?, ended_at = ? WHERE job_no = ? AND attempt = ?",
                (COMPLETE, now, job_no, attempt),
            )
            return self._append_event(db, job_no, attempt=attempt, kind="complete", message=message)

    def reconcile_interrupted(self) -> list[str]:
        """At startup, fail attempts that were running when the previous daemon stopped."""
        failed: list[str] = []
        rows = self._db.execute("SELECT job_no, current_attempt FROM jobs WHERE state = ?", (RUNNING,)).fetchall()
        for row in rows:
            job_no, attempt = row["job_no"], row["current_attempt"]
            with self._write() as db:
                job = self._running_job(db, job_no, attempt)
                message = (
                    f"The service stopped while attempt {attempt} was running. "
                    f"A retry resumes after checkpoint {job['checkpoint']}."
                )
                error = {"kind": "interrupted", "message": message}
                now = utc_now()
                db.execute(
                    "UPDATE jobs SET state = ?, stage = ?, error_json = ?, retryable = 1 WHERE job_no = ?",
                    (FAILED, job["stage"] or RESUME_STAGE[job["checkpoint"]], json.dumps(error), job_no),
                )
                db.execute(
                    "UPDATE attempts SET state = ?, ended_at = ?, error_json = ? WHERE job_no = ? AND attempt = ?",
                    (FAILED, now, json.dumps(error), job_no, attempt),
                )
                self._append_event(db, job_no, attempt=attempt, kind="failed", message=f"Failed (interrupted): {message}")
            failed.append(format_job_id(job_no))
        return failed

    # -- queries ------------------------------------------------------------

    def snapshot(self, job_no: int) -> dict[str, Any] | None:
        with self._read() as db:
            return self._snapshot(db, job_no)

    def _snapshot(self, db: sqlite3.Connection, job_no: int) -> dict[str, Any] | None:
        job = db.execute("SELECT * FROM jobs WHERE job_no = ?", (job_no,)).fetchone()
        if job is None:
            return None
        snapshot: dict[str, Any] = {
            "type": "job",
            "jobId": format_job_id(job_no),
            "state": job["state"],
            "stage": job["stage"],
            "checkpoint": job["checkpoint"],
            "attempt": job["current_attempt"],
            "repairRoundsUsed": job["repair_rounds_used"],
            "branch": job["result_branch"],
            "cursor": job["last_seq"],
        }
        reviewed = self._reviewed_commit(db, job_no)
        if reviewed is not None:
            # The change passed review and is on `branch`, whatever happens in testing.
            snapshot["reviewedCommit"] = reviewed
        if job["state"] == COMPLETE:
            snapshot["result"] = json.loads(job["result_json"])
        if job["state"] == FAILED:
            snapshot["error"] = json.loads(job["error_json"])
            snapshot["retryable"] = bool(job["retryable"])
        return snapshot

    def attempt_snapshot(self, job_no: int, attempt: int) -> dict[str, Any] | None:
        """The job snapshot as of `attempt`'s last event.

        Equals `snapshot()` while `attempt` is current. Once a retry has moved
        the job on, it reports the earlier attempt's own outcome, with
        `supersededByAttempt` naming the job's current attempt.
        """
        with self._read() as db:
            snapshot = self._snapshot(db, job_no)
            if snapshot is None or snapshot["attempt"] == attempt:
                return snapshot
            row = db.execute(
                "SELECT state, error_json FROM attempts WHERE job_no = ? AND attempt = ?", (job_no, attempt)
            ).fetchone()
            last = db.execute(
                "SELECT seq, stage, checkpoint FROM events WHERE job_no = ? AND attempt = ? ORDER BY seq DESC LIMIT 1",
                (job_no, attempt),
            ).fetchone()
            if row is None or last is None:
                return None
            result = {k: v for k, v in snapshot.items() if k not in ("result", "error", "retryable")}
            result.update(
                state=row["state"],
                stage=last["stage"],
                checkpoint=last["checkpoint"],
                attempt=attempt,
                cursor=last["seq"],
                supersededByAttempt=snapshot["attempt"],
            )
            if row["state"] == FAILED:
                # A later attempt exists only because a retry of this failure was accepted.
                result["error"] = json.loads(row["error_json"])
                result["retryable"] = True
            return result

    def read_follow(self, job_no: int, after_seq: int, limit: int) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Events after `after_seq` and the job snapshot, from one consistent read."""
        with self._read() as db:
            snapshot = self._snapshot(db, job_no)
            if snapshot is None:
                return [], None
            rows = db.execute(
                "SELECT * FROM events WHERE job_no = ? AND seq > ? ORDER BY seq LIMIT ?",
                (job_no, after_seq, limit),
            ).fetchall()
            return [_event_payload(row) for row in rows], snapshot


def _event_payload(row: sqlite3.Row) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "event",
        "jobId": format_job_id(row["job_no"]),
        "seq": row["seq"],
        "time": row["time"],
        "attempt": row["attempt"],
        "kind": row["kind"],
        "state": row["state"],
        "stage": row["stage"],
        "checkpoint": row["checkpoint"],
        "message": row["message"],
    }
    if row["feature_id"] is not None:
        event["featureId"] = row["feature_id"]
    if row["suite"] is not None:
        event["suite"] = row["suite"]
    return event
