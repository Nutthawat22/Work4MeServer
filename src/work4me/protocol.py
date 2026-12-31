"""Job request validation and request fingerprints.

A request is the JSON object a caller sends in one ACP prompt text block. The
ACP bridge forwards it unchanged; the service validates it here.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from typing import Any

from .errors import INVALID_REQUEST, UNSUPPORTED_VERSION, Work4MeError
from .model import PROTOCOL_VERSION, parse_job_id

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_PROMPT_BYTES = 1024 * 1024
MAX_PATH_BYTES = 4096
MAX_ARGV_ITEMS = 256
MAX_ARG_BYTES = 64 * 1024
MAX_ARGV_TOTAL_BYTES = 1024 * 1024
MAX_SEQ = 2**53

_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")

_FIELDS = {
    "submit": frozenset(
        {
            "version",
            "op",
            "requestId",
            "repository",
            "baseCommit",
            "planMd",
            "specMd",
            "testProfile",
            "unit",
            "integration",
            "testEnvRef",
            "prompt",
            "resumeReview",
        }
    ),
    "status": frozenset({"version", "op", "jobId"}),
    "follow": frozenset({"version", "op", "jobId", "afterSeq"}),
    "retry": frozenset({"version", "op", "requestId", "jobId"}),
    "cancel": frozenset({"version", "op", "jobId"}),
}
OPS = tuple(_FIELDS)


@dataclass(frozen=True)
class SubmitRequest:
    request_id: str
    repository: str
    base_commit: str
    plan_md: str
    spec_md: str
    test_profile: str
    unit: tuple[str, ...]
    integration: tuple[str, ...]
    test_env_ref: str | None
    prompt: str | None
    #: Continue from the code and review an earlier job with the same repository, base and spec left behind.
    resume_review: bool = False


@dataclass(frozen=True)
class StatusRequest:
    job_id: str
    job_no: int


@dataclass(frozen=True)
class FollowRequest:
    job_id: str
    job_no: int
    after_seq: int


@dataclass(frozen=True)
class RetryRequest:
    request_id: str
    job_id: str
    job_no: int


@dataclass(frozen=True)
class CancelRequest:
    job_id: str
    job_no: int


Request = SubmitRequest | StatusRequest | FollowRequest | RetryRequest | CancelRequest


def _invalid(message: str, field: str | None = None) -> Work4MeError:
    return Work4MeError(INVALID_REQUEST, message, **({"field": field} if field else {}))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _utf8(value: str, field: str) -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid(f"{field} must be valid Unicode text", field) from None


def _string(obj: dict[str, Any], field: str, *, max_bytes: int, nul_ok: bool = False) -> str:
    if field not in obj:
        raise _invalid(f"{field} is required", field)
    value = obj[field]
    if not isinstance(value, str):
        raise _invalid(f"{field} must be a string", field)
    if len(_utf8(value, field)) > max_bytes:
        raise _invalid(f"{field} exceeds {max_bytes} bytes", field)
    if not nul_ok and "\x00" in value:
        raise _invalid(f"{field} must not contain NUL characters", field)
    return value


def _pattern(obj: dict[str, Any], field: str, pattern: re.Pattern[str], description: str) -> str:
    value = _string(obj, field, max_bytes=256)
    if not pattern.fullmatch(value):
        raise _invalid(f"{field} must be {description}", field)
    return value


def _document(obj: dict[str, Any], field: str) -> str:
    value = _string(obj, field, max_bytes=MAX_DOCUMENT_BYTES, nul_ok=True)
    if not value.strip():
        raise _invalid(f"{field} must not be empty", field)
    return value


def validate_argv(obj: dict[str, Any], field: str) -> tuple[str, ...]:
    if field not in obj:
        raise _invalid(f"{field} is required", field)
    value = obj[field]
    if not isinstance(value, list) or not value:
        raise _invalid(f"{field} must be a non-empty array of strings", field)
    if len(value) > MAX_ARGV_ITEMS:
        raise _invalid(f"{field} has more than {MAX_ARGV_ITEMS} arguments", field)
    args: list[str] = []
    total = 0
    for arg in value:
        if not isinstance(arg, str):
            raise _invalid(f"{field} must be a non-empty array of strings", field)
        size = len(_utf8(arg, field))
        total += size
        if size > MAX_ARG_BYTES:
            raise _invalid(f"{field} has an argument over {MAX_ARG_BYTES} bytes", field)
        if total > MAX_ARGV_TOTAL_BYTES:
            raise _invalid(f"{field} exceeds {MAX_ARGV_TOTAL_BYTES} bytes in total", field)
        if "\x00" in arg:
            raise _invalid(f"{field} arguments must not contain NUL characters", field)
        args.append(arg)
    if not args[0]:
        raise _invalid(f"{field}[0] must name a program", field)
    return tuple(args)


def _job_id(obj: dict[str, Any]) -> tuple[str, int]:
    value = _string(obj, "jobId", max_bytes=64)
    job_no = parse_job_id(value)
    if job_no is None:
        raise _invalid("jobId must look like j42", "jobId")
    return value, job_no


def parse_request(obj: Any) -> Request:
    """Validate a decoded request object. Raises Work4MeError for any defect."""
    if not isinstance(obj, dict):
        raise _invalid("request must be a JSON object")
    if "version" not in obj:
        raise _invalid("version is required", "version")
    version = obj["version"]
    if not _is_int(version):
        raise _invalid("version must be an integer", "version")
    if version != PROTOCOL_VERSION:
        raise Work4MeError(
            UNSUPPORTED_VERSION,
            f"protocol version {version} is not supported",
            supportedVersions=[PROTOCOL_VERSION],
        )
    op = obj.get("op")
    if op not in _FIELDS:
        raise _invalid(f"op must be one of {', '.join(OPS)}", "op")
    unknown = sorted(set(obj) - _FIELDS[op])
    if unknown:
        raise _invalid(f"unknown field(s) for {op}: {', '.join(unknown)}", unknown[0])

    if op == "status":
        job_id, job_no = _job_id(obj)
        return StatusRequest(job_id, job_no)
    if op == "cancel":
        job_id, job_no = _job_id(obj)
        return CancelRequest(job_id, job_no)
    if op == "follow":
        job_id, job_no = _job_id(obj)
        after_seq = obj.get("afterSeq", 0)
        if not _is_int(after_seq) or not 0 <= after_seq <= MAX_SEQ:
            raise _invalid("afterSeq must be a non-negative integer", "afterSeq")
        return FollowRequest(job_id, job_no, after_seq)
    if op == "retry":
        request_id = _pattern(obj, "requestId", _REQUEST_ID, "1-128 characters of [A-Za-z0-9._:-]")
        job_id, job_no = _job_id(obj)
        return RetryRequest(request_id, job_id, job_no)
    return _parse_submit(obj)


def _parse_submit(obj: dict[str, Any]) -> SubmitRequest:
    request_id = _pattern(obj, "requestId", _REQUEST_ID, "1-128 characters of [A-Za-z0-9._:-]")
    repository = _string(obj, "repository", max_bytes=MAX_PATH_BYTES)
    if not os.path.isabs(repository):
        raise _invalid("repository must be an absolute path", "repository")
    base_commit = _pattern(obj, "baseCommit", _SHA, "a full 40- or 64-character hexadecimal commit ID")
    test_env_ref = obj.get("testEnvRef")
    if test_env_ref is not None:
        test_env_ref = _pattern(obj, "testEnvRef", _NAME, "1-64 characters of [A-Za-z0-9._-]")
    prompt = obj.get("prompt")
    if prompt is not None:
        prompt = _string(obj, "prompt", max_bytes=MAX_PROMPT_BYTES, nul_ok=True)
    resume_review = obj.get("resumeReview", False)
    if not isinstance(resume_review, bool):
        raise _invalid("resumeReview must be true or false", "resumeReview")
    return SubmitRequest(
        request_id=request_id,
        repository=repository,
        base_commit=base_commit.lower(),
        plan_md=_document(obj, "planMd"),
        spec_md=_document(obj, "specMd"),
        test_profile=_pattern(obj, "testProfile", _NAME, "1-64 characters of [A-Za-z0-9._-]"),
        unit=validate_argv(obj, "unit"),
        integration=validate_argv(obj, "integration"),
        test_env_ref=test_env_ref,
        prompt=prompt,
        resume_review=resume_review,
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def submit_inputs(req: SubmitRequest, repository_identity: str) -> dict[str, Any]:
    """The immutable job inputs, with documents represented by their digests."""
    return {
        "version": PROTOCOL_VERSION,
        "repository": repository_identity,
        "baseCommit": req.base_commit,
        "planSha256": sha256_text(req.plan_md),
        "specSha256": sha256_text(req.spec_md),
        "testProfile": req.test_profile,
        "unit": list(req.unit),
        "integration": list(req.integration),
        "testEnvRef": req.test_env_ref,
        "promptSha256": None if req.prompt is None else sha256_text(req.prompt),
        # Only when set, so requests accepted before this field existed keep their fingerprint.
        **({"resumeReview": True} if req.resume_review else {}),
    }


def submit_fingerprint(req: SubmitRequest, repository_identity: str) -> str:
    inputs = {"op": "submit", **submit_inputs(req, repository_identity)}
    return hashlib.sha256(canonical_json(inputs)).hexdigest()


def retry_fingerprint(req: RetryRequest) -> str:
    return hashlib.sha256(canonical_json({"op": "retry", "version": PROTOCOL_VERSION, "jobId": req.job_id})).hexdigest()


def decode_json_line(line: bytes | str) -> Any:
    """Decode one strict JSON document.

    Rejects invalid UTF-8, the non-standard NaN and Infinity literals, and
    numbers too large for a finite float, so nothing decoded here can make an
    encoder emit invalid JSON. Raises ValueError (including for nesting too
    deep to decode).
    """

    def reject(name: str) -> Any:
        raise ValueError(f"{name} is not valid JSON")

    def finite(text: str) -> float:
        number = float(text)
        if not math.isfinite(number):
            raise ValueError(f"number {text} is out of range")
        return number

    if isinstance(line, bytes):
        line = line.decode("utf-8")  # strict: UnicodeDecodeError is a ValueError
    try:
        return json.loads(line, parse_constant=reject, parse_float=finite)
    except RecursionError:
        raise ValueError("JSON nesting is too deep") from None


def encode_json_line(payload: Any) -> bytes:
    """Compact JSON plus a newline. JSON escapes any newline inside strings, so the line stays whole."""
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate cannot be UTF-8; escape it so the receiver can reject it as a value.
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return data + b"\n"
