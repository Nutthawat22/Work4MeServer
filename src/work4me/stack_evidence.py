"""Evidence required by a frozen stack plan, independent of the project under test."""

import re
from dataclasses import dataclass
from typing import Any, Protocol

from .catalog import Plan, Verification
from .runner import AttemptFailure
from .stack import ProfileStack, Step


class Verifier(Protocol):
    identity: Verification
    criteria: tuple[str, ...]

    async def verify(self, stack: ProfileStack, passed: list[str]) -> str | None: ...


@dataclass(frozen=True)
class StackPolicy:
    plan: Plan
    criteria: tuple[str, ...]
    browser: str | None = None

    def __post_init__(self) -> None:
        if bool(self.plan.browser_image) != bool(self.browser):
            raise ValueError("Browser evidence requires a matching resolved image")

    @property
    def roles(self) -> tuple[str, ...]:
        # Long-running services and the application have no successful exit step.
        return tuple(x.id for x in self.plan.setup) + self.plan.probes + ("client",) + (
            ("verify", "probe2", "recheck") if self.plan.verification.mode == "independent" else ()
        )

    def header(self, node: str, postgres: str | None) -> dict[str, Any]:
        verification = self.plan.verification
        return {
            "version": 1, "profile": self.plan.id, "planDigest": self.plan.snapshot()["digest"],
            "mode": verification.mode, "node": node, "postgres": postgres,
            **({"browser": "chromium", "browserImage": self.browser} if self.browser else {}),
            "verifier": verification.digest, "verifierId": verification.id,
            "verifierVersion": verification.version, "cleanup": "verified",
        }

    def accepts(self, evidence: Any, node: str, postgres: str | None) -> bool:
        header = self.header(node, postgres)
        if (not isinstance(evidence, dict) or set(evidence) != set(header) | {"passed", "steps"}
                or any(type(evidence[k]) is not type(v) or evidence[k] != v for k, v in header.items())
                or evidence["passed"] != list(self.criteria)):
            return False
        steps = evidence["steps"]
        return (isinstance(steps, list) and len(steps) == len(self.roles)
                and all(isinstance(step, dict) and set(step) == {"role", "exitCode", "elapsedMs"}
                        and step["role"] == role and type(step["exitCode"]) is int and step["exitCode"] == 0
                        and type(step["elapsedMs"]) is int and step["elapsedMs"] >= 0
                        for step, role in zip(steps, self.roles)))


def diagnostic(step: Step) -> AttemptFailure:
    return AttemptFailure("unclassified", f"Inconclusive integration evidence from {step.role}",
                          retryable=True, stage="test",
                          details={"phase": step.role, "exitCode": step.exit_code, "output": step.output})


def client_assertion(step: Step) -> str:
    """Only recognize a named Node TAP assertion. Startup and harness errors need inspection."""
    failures = re.findall(r"(?m)^not ok [0-9]+ - ([^\n]+)$", step.output)
    block = re.split(r"(?m)^not ok [0-9]+ - ", step.output)[-1]
    block = re.split(r"(?m)^ok [0-9]+ - ", block)[0]
    if (step.role != "client" or step.exit_code != 1 or len(failures) != 1 or not failures[0].strip()
            or not re.search(r"""(?m)^\s*code: ['"]ERR_ASSERTION['"]\s*$""", block)):
        raise diagnostic(step)
    return "assertion:client:" + failures[0].strip()[:200]
