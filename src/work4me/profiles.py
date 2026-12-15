"""Per-attempt test profiles and evidence for one staged or final suite pair."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any, Literal, Protocol
from uuid import uuid4

from .model import utc_now
from .stack_evidence import StackPolicy
from .runner import AttemptContext, AttemptFailure

SUITES = ("unit", "integration")


@dataclass(frozen=True)
class ResolvedProfile:
    name: str
    image: str
    environment_ref: str | None
    postgres: str | None = None
    policy: StackPolicy | None = None

    @property
    def digest(self) -> str:
        values = asdict(self)
        if self.policy:
            values["policy"]["plan"] = self.policy.plan.serialized()
            if self.policy.browser is None:
                del values["policy"]["browser"]
        elif self.postgres is None:
            # Preserve the existing node-npm digest across upgrades.
            del values["postgres"], values["policy"]
        settings = json.dumps(values, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(settings.encode()).hexdigest()


@dataclass(frozen=True)
class SuiteRun:
    phase: Literal["staged", "final"]
    revision: str  # Git tree for staged checks, commit SHA for final verification.
    execution_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class SuiteReceipt:
    run: SuiteRun
    profile: ResolvedProfile
    suite: str
    command: tuple[str, ...]
    started_at: str
    elapsed_ms: int
    exit_code: int
    output: str
    failure_id: str | None = None
    stack: dict[str, Any] | None = None

    def record(self) -> dict[str, Any]:
        return {
            "executionId": self.run.execution_id, "phase": self.run.phase,
            "revision": self.run.revision, "suite": self.suite, "command": list(self.command),
            "testProfile": self.profile.name, "profileDigest": self.profile.digest,
            "image": self.profile.image, "testEnvRef": self.profile.environment_ref,
            "startedAt": self.started_at, "elapsedMs": self.elapsed_ms,
            "exitCode": self.exit_code, "output": self.output,
            **({"failureId": self.failure_id} if self.failure_id else {}),
            **({"stack": self.stack} if self.stack else {}),
        }


class SuiteExecutor(Protocol):
    profile: ResolvedProfile

    async def execute(self, run: SuiteRun, suite: str, checkout: Path, dependencies: Path) -> SuiteReceipt: ...


class ContainerCommand(Protocol):
    async def __call__(
        self, workspace: Path, image: str, network: str, *command: str, environment: Path | None = None,
    ) -> tuple[int, str]: ...


class OfflineNodeExecutor:
    """Execute a submitted command in an isolated, offline Node workspace."""

    def __init__(self, ctx: AttemptContext, image: str, environment: Path | None, docker: ContainerCommand):
        self.profile = ResolvedProfile("node-npm", image, ctx.claim.inputs.get("testEnvRef"))
        self._ctx = ctx
        self._docker = docker
        self._environment = environment
        values = set()
        if environment is not None:
            for line in environment.read_text(encoding="utf-8").splitlines():
                value = line.partition("=")[2]
                if value:
                    values.add(value)
        self._values = sorted(values, key=len, reverse=True)

    async def execute(self, run: SuiteRun, suite: str, checkout: Path, dependencies: Path) -> SuiteReceipt:
        # Each command gets a writable dependency copy, including tools' caches.
        await asyncio.to_thread(
            shutil.copytree, dependencies / "node_modules", checkout / "node_modules", symlinks=True,
        )
        command = tuple(self._ctx.claim.inputs[suite])
        started_at = utc_now()
        start = monotonic()
        code, output = await self._docker(checkout, self.profile.image, "none", *command,
                                          environment=self._environment)
        elapsed = int((monotonic() - start) * 1000)
        for value in self._values:
            output = output.replace(value, "[redacted]")
        receipt = SuiteReceipt(run, self.profile, suite, command, started_at, elapsed, code, output)
        self._ctx.record_receipt(receipt.record())
        return receipt


def require_final_receipts(ctx: AttemptContext, run: SuiteRun, candidate: str, profile: ResolvedProfile) -> None:
    """Read durable evidence for this attempt. Never combine separate verification runs."""
    inputs = ctx.claim.inputs
    expected = {
        "executionId": run.execution_id, "phase": "final", "revision": candidate,
        "testProfile": inputs["testProfile"], "profileDigest": profile.digest,
        "image": profile.image, "testEnvRef": inputs.get("testEnvRef"),
    }
    invalid = AttemptFailure("verification", "Missing or mismatched final suite receipts", retryable=True,
                             stage="test", details={"candidate": candidate, "executionId": run.execution_id})
    if ((profile.policy is None and profile.name != "node-npm")
            or run.phase != "final" or run.revision != candidate or profile.name != inputs["testProfile"]
            or profile.environment_ref != inputs.get("testEnvRef")):
        raise invalid

    snapshot = getattr(ctx.claim, "profile_snapshot", None)
    if snapshot is not None and (not profile.policy or profile.policy.plan.snapshot() != snapshot):
        raise invalid

    pending = set(SUITES)
    for receipt in ctx.suite_receipts(run.execution_id):
        suite = receipt.get("suite")
        if (not isinstance(suite, str) or suite not in pending or receipt.get("command") != inputs[suite]
                or type(receipt.get("exitCode")) is not int or receipt["exitCode"] != 0
                or any(key not in receipt or receipt[key] != value for key, value in expected.items())):
            raise invalid
        if "failureId" in receipt or ("stack" in receipt and (suite != "integration" or not profile.policy)):
            raise invalid
        if profile.policy and suite == "integration":
            if (ctx.pending_stacks()
                    or not profile.policy.accepts(receipt.get("stack"), profile.image, profile.postgres)):
                raise invalid
        pending.remove(suite)
    if pending:
        raise invalid
