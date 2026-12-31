from __future__ import annotations

import json

import pytest

from work4me.errors import Work4MeError
from work4me.protocol import (
    FollowRequest,
    RetryRequest,
    StatusRequest,
    SubmitRequest,
    decode_json_line,
    encode_json_line,
    parse_request,
    retry_fingerprint,
    submit_fingerprint,
    submit_inputs,
)

SHA = "0123456789abcdef0123456789abcdef01234567"


def submit(**overrides):
    request = {
        "version": 1,
        "op": "submit",
        "requestId": "billing-184-build-1",
        "repository": "/srv/projects/billing",
        "baseCommit": SHA,
        "planMd": "# Plan\nAdd invoice export.",
        "specMd": "# Specification\nExport invoices as CSV.",
        "testProfile": "billing-ci",
        "unit": ["python", "-m", "pytest", "-q", "tests/unit"],
        "integration": ["python", "-m", "pytest", "-q", "tests/integration"],
        "testEnvRef": "billing-integration",
    }
    request.update(overrides)
    return {k: v for k, v in request.items() if v is not ...}


def error_code(obj) -> str:
    with pytest.raises(Work4MeError) as info:
        parse_request(obj)
    return info.value.code


def test_parses_the_design_example():
    req = parse_request(submit())
    assert isinstance(req, SubmitRequest)
    assert req.base_commit == SHA and req.unit[0] == "python" and req.test_env_ref == "billing-integration"
    assert req.prompt is None


def test_optional_fields_and_normalisation():
    req = parse_request(submit(testEnvRef=None, prompt="context", baseCommit=SHA.upper()))
    assert req.test_env_ref is None and req.prompt == "context" and req.base_commit == SHA
    sha256 = "ab" * 32
    assert parse_request(submit(baseCommit=sha256)).base_commit == sha256


def test_resume_review_keeps_older_fingerprints():
    plain, off, on = (parse_request(submit(**extra)) for extra in ({}, {"resumeReview": False}, {"resumeReview": True}))
    assert not plain.resume_review and on.resume_review
    assert "resumeReview" not in submit_inputs(plain, "/r") and submit_inputs(on, "/r")["resumeReview"] is True
    assert submit_fingerprint(plain, "/r") == submit_fingerprint(off, "/r") != submit_fingerprint(on, "/r")


@pytest.mark.parametrize(
    "overrides",
    [
        {"requestId": ""},
        {"requestId": "has space"},
        {"requestId": "x" * 129},
        {"repository": "relative/repo"},
        {"repository": "/srv/\x00repo"},
        {"baseCommit": SHA[:12]},
        {"baseCommit": "g" * 40},
        {"planMd": ""},
        {"specMd": "   \n"},
        {"planMd": 5},
        {"testProfile": "../escape"},
        {"unit": []},
        {"unit": "pytest"},
        {"unit": [""]},
        {"unit": ["pytest", 3]},
        {"integration": ["py\x00test"]},
        {"testEnvRef": "bad ref"},
        {"prompt": 7},
        {"resumeReview": "yes"},
        {"planMd": "\ud800"},
        {"extra": True},
        {"planMd": ...},
        {"requestId": ...},
    ],
)
def test_rejects_invalid_submissions(overrides):
    assert error_code(submit(**overrides)) == "invalid_request"


@pytest.mark.parametrize(
    "obj,code",
    [
        ([], "invalid_request"),
        ({"op": "status", "jobId": "j1"}, "invalid_request"),
        ({"version": "1", "op": "status", "jobId": "j1"}, "invalid_request"),
        ({"version": True, "op": "status", "jobId": "j1"}, "invalid_request"),
        ({"version": 2, "op": "status", "jobId": "j1"}, "unsupported_version"),
        ({"version": 1, "op": "delete", "jobId": "j1"}, "invalid_request"),
        ({"version": 1, "op": "status", "jobId": "j0"}, "invalid_request"),
        ({"version": 1, "op": "status", "jobId": "J1"}, "invalid_request"),
        ({"version": 1, "op": "follow", "jobId": "j1", "afterSeq": -1}, "invalid_request"),
        ({"version": 1, "op": "follow", "jobId": "j1", "afterSeq": 1.5}, "invalid_request"),
        ({"version": 1, "op": "follow", "jobId": "j1", "afterSeq": True}, "invalid_request"),
        ({"version": 1, "op": "retry", "jobId": "j1"}, "invalid_request"),
        ({"version": 1, "op": "retry", "jobId": "j1", "requestId": "r", "planMd": "# new"}, "invalid_request"),
    ],
)
def test_rejects_invalid_operations(obj, code):
    assert error_code(obj) == code


def test_parses_status_follow_and_retry():
    assert parse_request({"version": 1, "op": "status", "jobId": "j42"}) == StatusRequest("j42", 42)
    assert parse_request({"version": 1, "op": "follow", "jobId": "j42"}) == FollowRequest("j42", 42, 0)
    assert parse_request({"version": 1, "op": "follow", "jobId": "j42", "afterSeq": 7}).after_seq == 7
    assert parse_request({"version": 1, "op": "retry", "jobId": "j42", "requestId": "r-2"}) == RetryRequest(
        "r-2", "j42", 42
    )


def test_submit_fingerprint_covers_every_input():
    base = parse_request(submit())
    fp = submit_fingerprint(base, "/srv/projects/billing/.git")
    assert fp == submit_fingerprint(parse_request(submit()), "/srv/projects/billing/.git")
    # The submitted path does not matter, only the canonical repository identity.
    assert fp == submit_fingerprint(parse_request(submit(repository="/elsewhere")), "/srv/projects/billing/.git")
    assert fp != submit_fingerprint(base, "/srv/other/.git")
    changed = [
        {"baseCommit": "f" * 40},
        {"planMd": "# Plan\nAdd invoice export. "},
        {"specMd": "# Specification"},
        {"testProfile": "other"},
        {"unit": ["python", "-m", "pytest", "tests/unit", "-q"]},
        {"integration": ["make", "it"]},
        {"testEnvRef": None},
        {"prompt": ""},
    ]
    fingerprints = {submit_fingerprint(parse_request(submit(**c)), "/srv/projects/billing/.git") for c in changed}
    assert len(fingerprints) == len(changed) and fp not in fingerprints
    # The request ID is the key, not part of the fingerprint.
    assert fp == submit_fingerprint(parse_request(submit(requestId="other")), "/srv/projects/billing/.git")


def test_retry_fingerprint_depends_on_job_only():
    a = retry_fingerprint(RetryRequest("r1", "j1", 1))
    assert a == retry_fingerprint(RetryRequest("r2", "j1", 1))
    assert a != retry_fingerprint(RetryRequest("r1", "j2", 2))


def test_json_lines():
    assert encode_json_line({"a": "x\ny"}) == b'{"a":"x\\ny"}\n'
    assert encode_json_line({"a": "ไทย"}).decode("utf-8") == '{"a":"ไทย"}\n'
    surrogate = encode_json_line({"a": "\ud800"})
    assert surrogate == b'{"a":"\\ud800"}\n'
    with pytest.raises(Work4MeError):
        parse_request(json.loads(surrogate) | {"version": 1, "op": "status", "jobId": "j1"})
    with pytest.raises(ValueError):
        decode_json_line(b'{"a": NaN}')
