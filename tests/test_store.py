from __future__ import annotations

import json
import sqlite3

import pytest

from work4me.errors import Work4MeError
from work4me.protocol import RetryRequest, parse_request, retry_fingerprint, submit_fingerprint
from work4me.store import RequestRecord, StaleAttempt, Store

SHA = "0123456789abcdef0123456789abcdef01234567"
REPO = "/srv/projects/billing/.git"
SETTINGS = {"runner": "fixture", "codingModel": "model-a"}


def submit(request_id: str, **overrides):
    obj = {
        "version": 1,
        "op": "submit",
        "requestId": request_id,
        "repository": "/srv/projects/billing",
        "baseCommit": SHA,
        "planMd": "# Plan",
        "specMd": "# Spec",
        "testProfile": "ci",
        "unit": ["true"],
        "integration": ["true"],
        **overrides,
    }
    return parse_request(obj)


@pytest.fixture
def store(tmp_path):
    changes: list[int] = []
    s = Store(tmp_path / "work4me.db", on_change=lambda: changes.append(1))
    s.changes = changes  # type: ignore[attr-defined]
    yield s
    s.close()


def test_failed_commit_leaves_store_available_for_retry(store):
    def deny_commit(action, operation, *_):
        if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    request = submit("commit-retry")
    fingerprint = submit_fingerprint(request, REPO)
    store._db.set_authorizer(deny_commit)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            store.create_job(request, REPO, fingerprint, SETTINGS)
    finally:
        store._db.set_authorizer(None)
    assert store.lookup_request(request.request_id) is None
    assert store.create_job(request, REPO, fingerprint, SETTINGS)["jobId"] == "j1"


def create(store: Store, request_id: str, **overrides) -> dict:
    req = submit(request_id, **overrides)
    ack = store.create_job(req, REPO, submit_fingerprint(req, REPO), {"runner": "fixture"})
    assert isinstance(ack, dict)
    return ack


def events(store: Store, job_no: int) -> list[dict]:
    return store.read_follow(job_no, 0, 1000)[0]


def test_interrupted_repair_reuses_its_persisted_reservation(store):
    create(store, "initial")
    assert store.claim_next(SETTINGS).attempt == 1
    store.save_test_candidate(1, 1, SHA, repaired=False)
    assert store.dispatch_repair(1, 1, 1) == 1
    assert store.reconcile_interrupted() == ["j1"]
    retry = parse_request({"version": 1, "op": "retry", "jobId": "j1", "requestId": "resume"})
    store.accept_retry(retry, retry_fingerprint(retry))
    assert store.claim_next(SETTINGS).attempt == 2
    assert store.git_candidate(1) == SHA
    assert store.dispatch_repair(1, 2, 1) == 1
    store.save_test_candidate(1, 2, SHA, repaired=True)
    assert store.dispatch_repair(1, 2, 1) is None
    assert store.snapshot(1)["repairRoundsUsed"] == 1


def test_create_job_is_atomic_and_idempotent(store):
    ack = create(store, "r1", planMd="# Plan ไทย")
    assert ack == {"type": "ack", "op": "submit", "requestId": "r1", "jobId": "j1", "attempt": 1, "state": "queued", "cursor": 1}
    snapshot = store.snapshot(1)
    assert snapshot["state"] == "queued" and snapshot["stage"] is None and snapshot["checkpoint"] == "inputs_accepted"
    assert snapshot["branch"] == "work4me/j1" and snapshot["cursor"] == 1
    [accepted] = events(store, 1)
    assert accepted["kind"] == "accepted" and accepted["state"] == "queued"

    req = submit("r1")
    again = store.create_job(req, REPO, submit_fingerprint(req, REPO), {})
    assert isinstance(again, RequestRecord) and again.job_no == 1 and again.ack == ack
    assert store.snapshot(2) is None

    db = sqlite3.connect(store._db.execute("PRAGMA database_list").fetchone()[2])
    plan = db.execute("SELECT plan_md FROM jobs WHERE job_no = 1").fetchone()[0]
    assert plan == "# Plan ไทย".encode()
    inputs = json.loads(db.execute("SELECT inputs_json FROM jobs").fetchone()[0])
    assert inputs["repository"] == REPO and len(inputs["planSha256"]) == 64


def test_claims_are_fifo_and_record_progress_checks_the_attempt(store):
    create(store, "r1")
    create(store, "r2")
    first = store.claim_next(SETTINGS)
    assert (first.job_id, first.attempt, first.resume_checkpoint) == ("j1", 1, "inputs_accepted")
    assert store.claim_next(SETTINGS).job_id == "j2"
    assert store.claim_next(SETTINGS) is None

    store.record_progress(1, 1, stage="plan", message="planned", checkpoint="plan_recorded")
    with pytest.raises(ValueError):
        store.record_progress(1, 1, stage="plan", message="again", checkpoint="plan_recorded")
    with pytest.raises(ValueError):
        store.record_progress(1, 1, stage="deliver", message="no", checkpoint="delivery_verified")
    with pytest.raises(StaleAttempt):
        store.record_progress(1, 2, stage="plan", message="wrong attempt")

    store.fail_attempt(1, 1, kind="setup", message="env missing", retryable=True)
    with pytest.raises(StaleAttempt):
        store.record_progress(1, 1, stage="plan", message="late write from a stale runner")
    with pytest.raises(StaleAttempt):
        store.complete_attempt(1, 1, {}, "late")
    snapshot = store.snapshot(1)
    assert snapshot["state"] == "failed" and snapshot["stage"] == "plan" and snapshot["checkpoint"] == "plan_recorded"
    assert snapshot["error"] == {"kind": "setup", "message": "env missing"} and snapshot["retryable"] is True


def test_retry_creates_one_attempt_under_the_same_job(store):
    create(store, "r1")
    store.claim_next(SETTINGS)
    store.record_progress(1, 1, stage="integrate", message="c", checkpoint="candidate_committed")
    store.fail_attempt(1, 1, kind="setup", message="env", retryable=True, stage="test")

    req = RetryRequest("retry-a", "j1", 1)
    ack = store.accept_retry(req, retry_fingerprint(req))
    assert ack["attempt"] == 2 and ack["jobId"] == "j1" and ack["state"] == "queued"
    snapshot = store.snapshot(1)
    assert snapshot["state"] == "queued" and snapshot["stage"] is None and snapshot["checkpoint"] == "candidate_committed"
    assert "error" not in snapshot

    # A second, different retry racing for the same failure is rejected.
    other = RetryRequest("retry-b", "j1", 1)
    with pytest.raises(Work4MeError) as info:
        store.accept_retry(other, retry_fingerprint(other))
    assert info.value.code == "job_not_failed"
    # The duplicate returns the recorded acknowledgement.
    replay = store.accept_retry(req, retry_fingerprint(req))
    assert isinstance(replay, RequestRecord) and replay.ack == ack

    claim = store.claim_next(SETTINGS)
    assert (claim.attempt, claim.resume_checkpoint) == (2, "candidate_committed")
    assert store.snapshot(1)["stage"] == "test"  # the resume stage for candidate_committed
    with pytest.raises(ValueError, match="tests_passed is required"):
        store.complete_attempt(1, 2, {"branch": "work4me/j1"}, "too early")
    store.record_progress(1, 2, stage="test", message="suites passed", checkpoint="tests_passed")
    store.complete_attempt(1, 2, {"branch": "work4me/j1"}, "done")
    final = store.snapshot(1)
    assert final["state"] == "complete" and final["checkpoint"] == "delivery_verified"
    assert final["result"] == {"branch": "work4me/j1"}
    seqs = [e["seq"] for e in events(store, 1)]
    assert seqs == list(range(1, len(seqs) + 1)) and final["cursor"] == seqs[-1]
    assert events(store, 1)[-1]["kind"] == "complete"


def test_retry_rejections(store):
    create(store, "r1")
    missing = RetryRequest("x", "j9", 9)
    with pytest.raises(Work4MeError) as info:
        store.accept_retry(missing, retry_fingerprint(missing))
    assert info.value.code == "job_not_found"

    store.claim_next(SETTINGS)
    store.fail_attempt(1, 1, kind="planning", message="conflict", retryable=False)
    req = RetryRequest("y", "j1", 1)
    with pytest.raises(Work4MeError) as info:
        store.accept_retry(req, retry_fingerprint(req))
    assert info.value.code == "not_retryable"
    # Rejected requests leave no request record behind.
    assert store.lookup_request("x") is None and store.lookup_request("y") is None


def test_reconcile_interrupted_marks_running_attempts_failed(store):
    create(store, "r1")
    create(store, "r2")
    store.claim_next(SETTINGS)
    store.record_progress(1, 1, stage="integrate", message="i", checkpoint="feature_integrated")
    assert store.reconcile_interrupted() == ["j1"]
    snapshot = store.snapshot(1)
    assert snapshot["state"] == "failed" and snapshot["checkpoint"] == "feature_integrated"
    assert snapshot["error"]["kind"] == "interrupted" and snapshot["retryable"] is True
    assert store.snapshot(2)["state"] == "queued"
    assert store.reconcile_interrupted() == []


def test_change_callback_fires_only_after_committed_changes(store):
    before = len(store.changes)
    assert store.claim_next(SETTINGS) is None
    assert len(store.changes) == before
    create(store, "r1")
    assert len(store.changes) == before + 1
    with pytest.raises(StaleAttempt):
        store.record_progress(1, 1, stage="plan", message="not running yet")
    assert len(store.changes) == before + 1
    assert len(events(store, 1)) == 1  # the failed write rolled back


def test_reopening_preserves_state(tmp_path):
    path = tmp_path / "work4me.db"
    store = Store(path)
    create(store, "r1")
    store.close()
    reopened = Store(path)
    assert reopened.snapshot(1)["state"] == "queued"
    assert reopened.lookup_request("r1").job_no == 1
    ack = create(reopened, "r2")
    assert ack["jobId"] == "j2"
    reopened.close()


def test_settings_are_recorded_on_each_attempt(store):
    create(store, "r1")
    first = store.claim_next({"codingModel": "model-a"})
    assert first.settings == {"codingModel": "model-a"}
    store.fail_attempt(1, 1, kind="setup", message="env", retryable=True)
    req = RetryRequest("r1-retry", "j1", 1)
    store.accept_retry(req, retry_fingerprint(req))
    store.claim_next({"codingModel": "model-b"})
    rows = store._db.execute("SELECT attempt, settings_json FROM attempts ORDER BY attempt").fetchall()
    assert [(r[0], json.loads(r[1])) for r in rows] == [(1, {"codingModel": "model-a"}), (2, {"codingModel": "model-b"})]
    admitted = store._db.execute("SELECT admission_settings_json FROM jobs").fetchone()[0]
    assert json.loads(admitted) == {"runner": "fixture"}


def test_an_interrupted_resumed_attempt_still_reports_a_stage(store):
    create(store, "r1")
    store.claim_next(SETTINGS)
    store.record_progress(1, 1, stage="integrate", message="c", checkpoint="candidate_committed")
    store.fail_attempt(1, 1, kind="setup", message="env", retryable=True, stage="test")
    req = RetryRequest("r1-retry", "j1", 1)
    store.accept_retry(req, retry_fingerprint(req))
    assert store.snapshot(1)["stage"] is None  # queued
    store.claim_next(SETTINGS)
    assert store.reconcile_interrupted() == ["j1"]
    snapshot = store.snapshot(1)
    assert (snapshot["state"], snapshot["stage"], snapshot["checkpoint"]) == ("failed", "test", "candidate_committed")


def test_unknown_failure_stage_does_not_abort_the_write(store):
    create(store, "r1")
    store.claim_next(SETTINGS)
    store.fail_attempt(1, 1, kind="setup", message="x", retryable=True, stage="testing")
    assert store.snapshot(1)["stage"] == "prepare"


def test_v1_upgrade_preserves_jobs_and_scopes_receipts_to_attempt(tmp_path):
    path = tmp_path / "state.db"
    original = Store(path)
    create(original, "legacy")
    original.close()
    db = sqlite3.connect(path)
    with db:
        db.execute("DROP TABLE suite_receipts")
        db.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    db.close()

    upgraded = Store(path)
    receipt = {"executionId": "run", "suite": "unit", "exitCode": 1}
    try:
        assert upgraded.claim_next(SETTINGS).job_id == "j1"
        upgraded.record_receipt(1, 1, receipt)
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.record_receipt(1, 1, {**receipt, "exitCode": 0})
    finally:
        upgraded.close()
    reopened = Store(path)
    try:
        assert reopened.suite_receipts(1, 1, "run") == [receipt]
        assert reopened.suite_receipts(1, 1, "other") == []
        assert reopened.suite_receipts(1, 2, "run") == []
        assert reopened.reconcile_interrupted() == ["j1"]
        with pytest.raises(StaleAttempt):
            reopened.record_receipt(1, 1, {**receipt, "suite": "integration"})
    finally:
        reopened.close()
