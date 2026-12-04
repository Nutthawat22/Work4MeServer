"""Public job vocabulary shared by the service, store and runners."""

from __future__ import annotations

import re
from datetime import UTC, datetime

PROTOCOL_VERSION = 1

QUEUED = "queued"
RUNNING = "running"
FAILED = "failed"
COMPLETE = "complete"
STATES = (QUEUED, RUNNING, FAILED, COMPLETE)
TERMINAL_STATES = frozenset({FAILED, COMPLETE})

STAGES = ("prepare", "plan", "implement", "integrate", "test", "deliver")

# Event kinds that end an attempt.
TERMINAL_EVENT_KINDS = frozenset({"failed", "complete"})

# Ordered: a later checkpoint implies every earlier one was verified.
CHECKPOINTS = (
    "inputs_accepted",
    "plan_recorded",
    "feature_integrated",
    "candidate_committed",
    "tests_passed",
    "delivery_verified",
)

# The stage an attempt enters when it resumes after each verified checkpoint, so
# a running (and therefore any failed) attempt always reports a stage.
RESUME_STAGE = {
    "inputs_accepted": "prepare",
    "plan_recorded": "implement",
    "feature_integrated": "implement",
    "candidate_committed": "test",
    "tests_passed": "deliver",
}

DOCUMENT_PATHS = (".e2e/implement/plan.md", ".e2e/implement/spec.md")

_JOB_ID = re.compile(r"j([1-9][0-9]{0,15})")


def checkpoint_index(checkpoint: str) -> int:
    return CHECKPOINTS.index(checkpoint)


def format_job_id(job_no: int) -> str:
    return f"j{job_no}"


def parse_job_id(job_id: str) -> int | None:
    match = _JOB_ID.fullmatch(job_id)
    return int(match.group(1)) if match else None


def result_branch(job_no: int) -> str:
    return f"work4me/{format_job_id(job_no)}"


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
