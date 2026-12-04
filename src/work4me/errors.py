"""Errors reported to callers as structured payloads."""

from __future__ import annotations

from typing import Any

INVALID_REQUEST = "invalid_request"
UNSUPPORTED_VERSION = "unsupported_version"
REQUEST_CONFLICT = "request_conflict"
JOB_NOT_FOUND = "job_not_found"
JOB_NOT_FAILED = "job_not_failed"
NOT_RETRYABLE = "not_retryable"
REPOSITORY_UNAVAILABLE = "repository_unavailable"
COMMIT_NOT_FOUND = "commit_not_found"
SERVICE_UNAVAILABLE = "service_unavailable"
# The connection failed after the request was sent: a submit or retry may have
# been applied. Replay it with the same requestId to learn the outcome.
OUTCOME_UNKNOWN = "outcome_unknown"
INTERNAL_ERROR = "internal_error"


class Work4MeError(Exception):
    """A request-level error, sent to the caller as `payload()`.

    Every code except `outcome_unknown` means the request changed no job state.
    """

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def payload(self) -> dict[str, Any]:
        return {"type": "error", "error": {"code": self.code, "message": self.message, **self.details}}


class ConfigError(Exception):
    """Invalid service configuration, reported at startup."""
