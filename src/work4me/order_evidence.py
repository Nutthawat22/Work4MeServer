"""Validate the trusted order benchmark reports and delivery evidence."""

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .runner import AttemptFailure
from .catalog import Verification, unique_fields, verifier_digest
from .errors import ConfigError
from .stack import ProfileStack, Step
from .stack_evidence import diagnostic

CRITERIA = [f"AC-{i}" for i in range(1, 7)]


def classify(step: Step) -> dict[str, Any]:
    """Only an explicit, well-formed assertion from the independent verifier is repairable."""
    try:
        report = json.loads(step.output, object_pairs_hook=unique_fields)
    except (ConfigError, ValueError, RecursionError):
        raise diagnostic(step) from None
    expected = CRITERIA[:5] if step.role == "verify" else CRITERIA[5:]
    if step.role not in ("verify", "recheck") or not isinstance(report, dict):
        raise diagnostic(step)
    if step.exit_code == 1 and report.get("category") == "assertion":
        failed = report.get("failed")
        if (set(report) == {"passed", "failed", "category", "actual", "expected"}
                and failed in expected and report.get("passed") == expected[:expected.index(failed)]
                and report["actual"] != report["expected"]):
            return report
    fields = {"passed", "original"} if step.role == "verify" else {"passed"}
    if step.exit_code or set(report) != fields or report.get("passed") != expected:
        raise diagnostic(step)
    if step.role == "verify":
        order = report.get("original")
        if (not isinstance(order, dict) or type(order.get("id")) is not int
                or not isinstance(order.get("requestId"), str) or not order["requestId"]
                or order.get("sku") != "BLUE-MUG"):
            raise diagnostic(step)
    return report


@dataclass(frozen=True)
class OrderVerifier:
    source: Path
    identity: Verification
    criteria = tuple(CRITERIA)

    @classmethod
    async def prepare(cls, benchmark: Path, target: Path, image: str, install, expected: str | None):
        target.mkdir()
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(benchmark / "app" / name, target / name)
        shutil.copyfile(benchmark / "verify.mjs", target / "verify.mjs")
        digest = verifier_digest(target / "verify.mjs", target)
        if expected is not None and digest != expected:
            raise AttemptFailure("profile", "Verifier changed since admission. Submit a new job", retryable=False)
        code, output = await install(target, image)
        if code:
            raise AttemptFailure("setup", "Cannot install locked verifier dependencies", retryable=True,
                                 stage="test", details={"exitCode": code, "output": output})
        return cls(target, Verification("independent", "order-retry", 1, digest))

    async def verify(self, stack: ProfileStack, passed: list[str]) -> str | None:
        original = None
        for _ in range(2):
            report = classify(await stack.verify(self.source, original=original))
            passed.extend(report["passed"])
            if "failed" in report:
                return f"assertion:{report['failed']}"
            if original is None:
                original = json.dumps(report["original"])
        return None
