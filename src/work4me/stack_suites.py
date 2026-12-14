"""Order benchmark policy for supervised Node/PostgreSQL suite runs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from .model import utc_now
from .order_evidence import classify, client_assertion, diagnostic, valid_stack_evidence
from .profiles import ContainerCommand, OfflineNodeExecutor, ResolvedProfile, SuiteReceipt, SuiteRun
from .runner import AttemptContext
from .stack import Docker, NodePostgresStack, StackImages


class StackExecutor(OfflineNodeExecutor):
    """Unit commands remain offline. Each integration run gets its own stack and verifier."""

    def __init__(self, ctx: AttemptContext, images: StackImages, docker: Docker,
                 offline: ContainerCommand, verifier: Path):
        super().__init__(ctx, images.node, None, offline)
        self._images = images
        self._stack_docker = docker
        self._verifier = verifier
        digest = hashlib.sha256()
        for name in ("verify.mjs", "package.json", "package-lock.json"):
            digest.update(hashlib.sha256((verifier / name).read_bytes()).digest())
        self.profile = ResolvedProfile("node-postgres", images.node, None, images.postgres, digest.hexdigest())

    async def execute(self, run: SuiteRun, suite: str, checkout: Path, dependencies: Path) -> SuiteReceipt:
        if suite == "unit":
            return await super().execute(run, suite, checkout, dependencies)
        started_at = utc_now()
        start = monotonic()
        stack = NodePostgresStack(self._ctx, self._images, self._stack_docker)
        passed = []
        failure_id = None

        async def verify(active: NodePostgresStack) -> None:
            nonlocal failure_id
            original = None
            for _ in range(2):
                report = classify(await active.verify(self._verifier, original=original))
                passed.extend(report["passed"])
                if "failed" in report:
                    failure_id = f"assertion:{report['failed']}"
                    return
                if original is None:
                    original = json.dumps(report["original"])

        # Neither candidate Git metadata nor candidate dependencies enter the verifier.
        with TemporaryDirectory(dir=checkout.parent, prefix="integration-export-") as tmp:
            source = Path(tmp) / "app"
            await asyncio.to_thread(shutil.copytree, checkout, source, symlinks=True,
                                    ignore=shutil.ignore_patterns(".git", "node_modules"))
            await asyncio.to_thread(shutil.copytree, dependencies / "node_modules", source / "node_modules",
                                    symlinks=True)
            steps = await stack.run(run.execution_id, source, verify)

        evidence = {
            "postgres": self.profile.postgres, "verifier": self.profile.verifier,
            "cleanup": "verified", "passed": passed,
            "steps": [{"role": s.role, "exitCode": s.exit_code, "elapsedMs": s.elapsed_ms} for s in steps],
        }
        last = next((s for s in steps if s.exit_code), steps[-1])
        if last.role == "client" and last.exit_code:
            failure_id = client_assertion(last)
        if not failure_id and not valid_stack_evidence(evidence, self.profile.postgres, self.profile.verifier):
            raise diagnostic(last)
        output = f"Failure ID: {failure_id}\n{last.output}" if failure_id else last.output
        receipt = SuiteReceipt(run, self.profile, suite, tuple(self._ctx.claim.inputs[suite]), started_at,
                               int((monotonic() - start) * 1000), last.exit_code, output, failure_id, evidence)
        self._ctx.record_receipt(receipt.record())
        return receipt
