"""Validate the trusted order benchmark reports and delivery evidence."""

import json
import re
from typing import Any

from .runner import AttemptFailure
from .stack import Step

CRITERIA = [f"AC-{i}" for i in range(1, 7)]
REQUIRED = ["migrate", "seed", "probe", "client", "verify", "probe2", "recheck"]


def diagnostic(step: Step) -> AttemptFailure:
    return AttemptFailure("unclassified", f"Inconclusive integration evidence from {step.role}",
                          retryable=True, stage="test",
                          details={"phase": step.role, "exitCode": step.exit_code, "output": step.output})


def classify(step: Step) -> dict[str, Any]:
    """Only an explicit, well-formed assertion from the independent verifier is repairable."""
    try:
        report = json.loads(step.output)
    except ValueError:
        raise diagnostic(step) from None
    expected = CRITERIA[:5] if step.role == "verify" else CRITERIA[5:]
    if step.role not in ("verify", "recheck") or not isinstance(report, dict):
        raise diagnostic(step)
    if step.exit_code == 1 and report.get("category") == "assertion":
        failed = report.get("failed")
        if (failed in expected and report.get("passed") == expected[:expected.index(failed)]
                and "actual" in report and "expected" in report and report["actual"] != report["expected"]):
            return report
    if step.exit_code or report.get("passed") != expected or "failed" in report or "category" in report:
        raise diagnostic(step)
    if step.role == "verify":
        order = report.get("original")
        if (not isinstance(order, dict) or type(order.get("id")) is not int
                or not isinstance(order.get("requestId"), str) or not order["requestId"]
                or order.get("sku") != "BLUE-MUG"):
            raise diagnostic(step)
    return report


def valid_stack_evidence(evidence: Any, postgres: str | None, verifier: str | None) -> bool:
    if (not isinstance(evidence, dict) or evidence.get("cleanup") != "verified"
            or not postgres or evidence.get("postgres") != postgres
            or not verifier or evidence.get("verifier") != verifier
            or evidence.get("passed") != CRITERIA):
        return False
    steps = evidence.get("steps")
    return (isinstance(steps, list) and len(steps) == len(REQUIRED)
            and all(isinstance(step, dict) and step.get("role") == role
                    and type(step.get("exitCode")) is int and step["exitCode"] == 0
                    for step, role in zip(steps, REQUIRED)))


def client_assertion(step: Step) -> str:
    """Only recognize a named Node TAP assertion. Startup and harness errors need inspection."""
    match = re.search(r"(?m)^not ok [0-9]+ - ([^\n]+)$", step.output)
    if (step.role != "client" or step.exit_code != 1 or not match
            or not re.search(r"""(?m)^\s*code: ['"]ERR_ASSERTION['"]\s*$""", step.output[match.end():])):
        raise diagnostic(step)
    return "assertion:client:" + match.group(1).strip()[:200]
