"""Daemon-owned verifier registration and compatibility profile selection."""

from dataclasses import replace
from pathlib import Path

from .catalog import Plan
from .order_evidence import OrderVerifier
from .runner import AttemptFailure
from .stack import ORDER_PLAN
from .stack_evidence import Verifier


class Verifiers:
    def __init__(self, benchmark: Path | None):
        self._benchmark = benchmark

    def legacy_plan(self, name: str, image: str) -> Plan | None:
        if name == ORDER_PLAN.id and self._benchmark:
            return replace(ORDER_PLAN, image=image)
        return None

    async def prepare(self, plan: Plan, target: Path, image: str, install) -> tuple[Plan, Verifier | None]:
        policy = plan.verification
        if policy.mode == "project":
            return plan, None
        if (policy.id, policy.version) != ("order-retry", 1) or not self._benchmark:
            raise AttemptFailure("profile", "Unregistered independent verifier", retryable=False)
        if not policy.digest and plan.id != ORDER_PLAN.id:
            raise AttemptFailure("profile", "Missing pinned verifier digest", retryable=False)
        verifier = await OrderVerifier.prepare(self._benchmark, target, image, install, policy.digest)
        return replace(plan, verification=verifier.identity), verifier
