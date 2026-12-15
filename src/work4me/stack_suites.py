"""Plan-driven supervised Node suite runs."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from .catalog import Plan
from .model import utc_now
from .stack_evidence import StackPolicy, Verifier, client_assertion, diagnostic
from .profiles import ContainerCommand, OfflineNodeExecutor, ResolvedProfile, SuiteReceipt, SuiteRun
from .runner import AttemptContext, AttemptFailure
from .stack import Docker, ProfileStack, StackImages


class StackExecutor(OfflineNodeExecutor):
    """Unit commands remain offline. Each integration run gets its own stack and verifier."""

    def __init__(self, ctx: AttemptContext, images: StackImages, docker: Docker,
                 offline: ContainerCommand, plan: Plan, verifier: Verifier | None = None):
        super().__init__(ctx, images.node, None, offline)
        self._images = images
        self._stack_docker = docker
        self._verifier = verifier
        if (bool(plan.service) != bool(images.postgres)
                or (plan.verification.mode == "independent") != (verifier is not None)
                or (verifier and (verifier.identity != plan.verification or not verifier.identity.digest
                                  or not verifier.criteria))):
            raise ValueError("Stack images or verifier do not match the resolved plan")
        self._policy = StackPolicy(plan, verifier.criteria if verifier else (), images.browser)
        self.profile = ResolvedProfile(plan.id, images.node, None, images.postgres, self._policy)

    async def execute(self, run: SuiteRun, suite: str, checkout: Path, dependencies: Path) -> SuiteReceipt:
        if suite == "unit":
            return await super().execute(run, suite, checkout, dependencies)
        started_at = utc_now()
        start = monotonic()
        stack = ProfileStack(self._ctx, self._images, self._stack_docker, plan=self._policy.plan)
        passed = []
        failure_id = None

        async def verify(active: ProfileStack) -> None:
            nonlocal failure_id
            assert self._verifier is not None
            failure_id = await self._verifier.verify(active, passed)

        # Neither candidate Git metadata nor candidate dependencies enter the verifier.
        with TemporaryDirectory(dir=checkout.parent, prefix="integration-export-") as tmp:
            source = Path(tmp) / "app"
            await asyncio.to_thread(shutil.copytree, checkout, source, symlinks=True,
                                    ignore=shutil.ignore_patterns(".git", "node_modules"))
            await asyncio.to_thread(shutil.copytree, dependencies / "node_modules", source / "node_modules",
                                    symlinks=True)
            steps = await stack.run(run.execution_id, source, verify if self._verifier else None)

        evidence = {
            **self._policy.header(self.profile.image, self.profile.postgres),
            "passed": passed,
            "steps": [{"role": s.role, "exitCode": s.exit_code, "elapsedMs": s.elapsed_ms} for s in steps],
        }
        last = next((s for s in steps if s.exit_code), steps[-1])
        if last.role == "client" and last.exit_code:
            try:
                failure_id = client_assertion(last)
            except AttemptFailure as exc:
                if stack.failure_logs:
                    exc.details = {**(exc.details or {}), "failureLogs": stack.failure_logs}
                raise
        if failure_id:
            roles = self._policy.roles
            if (last.role not in roles or last.exit_code != 1 or steps[-1].exit_code != 0
                    or [s.role for s in steps] != [*roles[:roles.index(last.role) + 1], *self._policy.plan.diagnostics]
                    or sum(s.exit_code != 0 for s in steps) != 1):
                raise diagnostic(last)
            evidence["failureId"] = failure_id
            if stack.failure_logs:
                evidence["failureLogs"] = stack.failure_logs
        elif not self._policy.accepts(evidence, self.profile.image, self.profile.postgres):
            raise diagnostic(last)
        output = f"Failure ID: {failure_id}\n{last.output}" if failure_id else last.output
        receipt = SuiteReceipt(run, self.profile, suite, tuple(self._ctx.claim.inputs[suite]), started_at,
                               int((monotonic() - start) * 1000), last.exit_code, output, failure_id, evidence)
        self._ctx.record_receipt(receipt.record())
        return receipt
