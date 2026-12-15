"""Daemon-owned, disposable integration environments driven by a resolved execution plan."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .catalog import LIMITS, ROLE_NAME, RUNTIMES, SERVICES, Application, Command, Database, Plan, Verification
from .process import ProcessTimeout, run_process
from .runner import AttemptContext, AttemptFailure
from .store import Store

LABEL = "work4me.stack"
# The original order benchmark expressed as a plan. Its roles and commands are fixed.
ORDER_PLAN = Plan(
    1, "node-postgres", "node22-npm", RUNTIMES["node22-npm"],
    Database("db", "postgres16", "orders", SERVICES["postgres16"]),
    (Command("migrate", ("npm", "run", "migrate"), "db"), Command("seed", ("npm", "run", "seed"), "db")),
    (Application("api", ("npm", "start"), "db", 3000, "/health", 200),),
    Verification("independent", "order-retry", 1), tuple(LIMITS.items()),
)
# Cleanup order for stacks journaled before plans were persisted (token-only records).
# Cleanup order also defines the only resource names that recovery may remove.
ROLES = ("diagnose", "recheck", "verify", "client", "probe2", "probe", "api", "seed", "migrate", "db")
CHECKS = frozenset({"client", "verify", "recheck"})
TOKEN = re.compile(r"[0-9a-f]{32}-j[0-9]+-a[0-9]+-[0-9a-f]{32}")


class StackError(Exception):
    """Infrastructure error. Never include raw Docker arguments or credentials."""


@dataclass(frozen=True)
class StackImages:
    node: str
    postgres: str | None
    browser: str | None = None

    @classmethod
    async def resolve(cls, docker: Docker, node: str = "node:22-bookworm-slim",
                      postgres: str | None = "postgres:16-alpine", browser: str | None = None) -> StackImages:
        async def local(tag: str) -> str:
            image = await docker.call("image", "inspect", "--format", "{{.Id}}", "--", tag)
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise StackError(f"Cannot resolve local image {tag}")
            return image

        return cls(await local(node), None if postgres is None else await local(postgres),
                   None if browser is None else await local(browser))

    @classmethod
    async def for_plan(cls, docker: Docker, plan: Plan) -> StackImages:
        return await cls.resolve(docker, plan.image, plan.service.image if plan.service else None, plan.browser_image)


@dataclass(frozen=True)
class Step:
    role: str
    exit_code: int
    output: str
    elapsed_ms: int


class Docker:
    async def engine(self) -> str:
        identity = await self.call("info", "--format", "{{.ID}}")
        if not identity:
            raise StackError("Docker engine has no identity")
        return identity

    async def call(self, *args: str, timeout: int = 15) -> str:
        try:
            code, out, err = await run_process("docker", *args, timeout=timeout)
        except (OSError, ProcessTimeout) as exc:
            raise StackError(f"Docker {args[0]} unavailable or timed out") from exc
        if code:
            raise StackError(f"Docker {args[0]} failed with status {code}")
        if args[0] == "logs":
            return (out + b"\n" + err).decode("utf-8", "replace").strip()[-6000:]
        return out.decode("utf-8", "replace").strip()


async def _create(docker: Docker, *args: str) -> str:
    # Let Docker acknowledge creation before cancellation starts inventory/cleanup.
    task = asyncio.create_task(docker.call(*args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def _cleanup_order(roles: Sequence[str] | None) -> tuple[str, ...]:
    if roles is None:
        return ROLES
    if (not isinstance(roles, (list, tuple)) or not roles or len(set(roles)) != len(roles)
            or any(not isinstance(r, str) or not ROLE_NAME.fullmatch(r) or r == "network" for r in roles)):
        raise StackError("Invalid stack ownership record")
    return tuple(roles)


async def _inventory(docker: Docker, token: str, roles: Sequence[str]) -> dict[str, str]:
    if not TOKEN.fullmatch(token):
        raise StackError("Invalid stack ownership record")
    prefix = f"w4m-{token}"
    names = {f"{prefix}-{role}": role for role in roles}
    resources = {}
    for network in (False, True):
        listing = ("network", "ls") if network else ("ps", "-a")
        column = "{{.Name}}" if network else "{{.Names}}"
        rows = await docker.call(*listing, "--no-trunc", "--filter", f"label={LABEL}={token}",
                                 "--format", "{{.ID}} " + column)
        for row in rows.splitlines():
            resource_id, _, name = row.partition(" ")
            role = ("network" if name == prefix else None) if network else names.get(name)
            if not role or role in resources or not re.fullmatch(r"[0-9a-f]{64}", resource_id):
                raise StackError(f"Ambiguous ownership for {prefix}, inspect Docker resources")
            resources[role] = resource_id
    return resources


async def cleanup(docker: Docker, token: str, engine: str, roles: Sequence[str] | None = None) -> None:
    """Remove only resources named by `roles`, the persisted cleanup order (None for legacy stacks)."""
    try:
        order = _cleanup_order(roles)
        async with asyncio.timeout(30):
            if await docker.engine() != engine:
                raise StackError(f"Docker engine changed, cannot confirm cleanup for {token}")
            resources = await _inventory(docker, token, order)
            for role in order:
                if role in resources:
                    await docker.call("rm", "-fv", resources[role])
            if "network" in resources:
                await docker.call("network", "rm", resources["network"])
            if await _inventory(docker, token, order):
                raise StackError(f"Resources remain for {token}")
    except TimeoutError as exc:
        raise StackError(f"Cleanup timed out for {token}") from exc


async def reconcile_stacks(store: Store, docker: Docker | None = None) -> None:
    """Called under the daemon state lock before accepting work. Needs no profile catalog."""
    for token, (engine, roles) in store.pending_stack_records().items():
        await cleanup(docker or Docker(), token, engine, roles)
        store.finish_stack(token)


class ProfileStack:
    """One integration execution of a resolved plan. Inputs are prepared, Git-free, locked npm exports."""

    def __init__(self, ctx: AttemptContext, images: StackImages, docker: Docker, *,
                 plan: Plan = ORDER_PLAN, deadline: float | None = None):
        if plan.service is not None and images.postgres is None:
            raise ValueError("The plan declares a database but no PostgreSQL image was resolved")
        if bool(plan.browser_image) != bool(images.browser):
            raise ValueError("Browser image does not match the client plan")
        self.ctx = ctx
        self.images = images
        self.docker = docker
        self.plan = plan
        self.limits = dict(plan.limits)
        self.deadline = self.limits["totalSeconds"] if deadline is None else deadline
        self.base_url = plan.application.url
        self.apps = {app.id: app for app in plan.applications}
        self.probing: str | None = None
        self.phase = "prepare"
        self.steps: list[Step] = []
        self.failure_logs: dict[str, str] = {}
        self.ids: dict[str, str] = {}
        self._admin, self._app, self._reader = (secrets.token_hex(24) for _ in range(3))

    def _phase(self, phase: str) -> None:
        self.phase = phase
        self.ctx.progress("test", f"Integration stack: {phase}", suite="integration")

    def _url(self, user: str, password: str) -> str:
        assert self.plan.service is not None
        return f"postgres://{user}:{password}@{self.plan.service.id}/{self.plan.service.database}"

    def _env(self, command: Command) -> dict[str, str]:
        env = {} if command.database is None else {"DATABASE_URL": self._url("app", self._app)}
        if isinstance(command, Application):
            env["PORT"] = str(command.port)
            for name in command.depends_on:
                key = "WORK4ME_" + name.upper().replace("-", "_") + "_URL"
                env[key] = self.apps[name].url
        return env

    async def _logs(self, role: str) -> str:
        output = await self.docker.call("logs", "--tail", "100", self.ids[role])
        for value in (self._admin, self._app, self._reader):
            output = output.replace(value, "[redacted]")
        return output[-6000:]

    async def _capture_failure(self, failed: Step) -> None:
        """Retain bounded text only. No host output mount or candidate-selected paths."""
        for role in (failed.role, *self.apps):
            try:
                text = failed.output if role == failed.role else await self._logs(role)
            except StackError:
                continue
            if text:
                self.failure_logs[role] = text.encode("utf-8")[-2048:].decode("utf-8", "ignore")

    async def _launch(self, role: str, *args: str) -> str:
        # Only names in the journaled cleanup order may ever be created.
        if role not in self.plan.roles:
            raise StackError(f"Role {role} is not part of the execution plan")
        container = await _create(
            self.docker, "run", "-d", "--pull", "never", "--name", f"{self.network}-{role}",
            "--label", self.label, "--network", self.network, "--pids-limit", "256", "--memory", "2g",
            "--security-opt", "no-new-privileges", "--log-opt", "max-size=1m", "--log-opt", "max-file=1",
            *args,
        )
        self.ids[role] = container
        return container

    async def _node(self, role: str, source: Path | None, argv: Sequence[str], env: dict[str, str],
                    *, limit: int = 60) -> Step | None:
        self._phase(role)
        start = monotonic()
        application = role in self.apps
        options = ["--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--cap-drop", "ALL",
                   "--init", "--tmpfs", "/tmp:rw,nosuid,size=1g", "-e", "HOME=/tmp"]
        if application:
            options.extend(["--network-alias", role])
        if source is not None:
            # A private writable copy per container prevents cache or source changes crossing phases.
            if (source / ".git").exists() or source.is_symlink() or "," in str(source):
                raise StackError("Expected a disposable Git-free project export")
            options.extend(["--mount", f"type=bind,src={source.resolve()},dst=/input,readonly"])
            argv = ("sh", "-ec", 'mkdir /tmp/app && cp -R /input/. /tmp/app && cd /tmp/app && exec "$@"',
                    "work4me", *argv)
        for key, value in env.items():
            options.extend(["-e", f"{key}={value}"])
        image = self.images.node
        if role == "client" and self.images.browser:
            image = self.images.browser
            # A private shared-memory segment, never the host IPC namespace.
            options.extend(["--shm-size", "256m"])
        container = await self._launch(role, *options, "--entrypoint", "/usr/bin/timeout", image,
                                       "-k", "5", str(limit), *argv)
        if application:
            return None
        code = int(await self.docker.call("wait", container, timeout=limit + 7))
        step = Step(role, code, await self._logs(role), int((monotonic() - start) * 1000))
        self.steps.append(step)
        if code in (124, 125, 126, 127, 137) or (code and role not in CHECKS):
            raise StackError(f"{role} exited with status {code}")
        return step

    async def _database(self) -> None:
        service = self.plan.service
        assert service is not None and self.images.postgres is not None
        self._phase(service.id)
        db = await self._launch(service.id, "--network-alias", service.id,
                                "--tmpfs", "/var/lib/postgresql/data:size=512m",
                                "-e", f"POSTGRES_PASSWORD={self._admin}", "-e", f"POSTGRES_DB={service.database}",
                                self.images.postgres)
        sql = ("exec", "-e", f"PGPASSWORD={self._admin}", db, "psql", "-XAt", "-U", "postgres",
               "-h", "127.0.0.1", "-d", service.database, "-v", "ON_ERROR_STOP=1", "-c")
        self._phase("database readiness")
        async with asyncio.timeout(self.limits["readySeconds"]):
            while True:
                try:
                    if await self.docker.call(*sql, "SELECT 1", timeout=5) == "1":
                        break
                except StackError:
                    pass
                await asyncio.sleep(0.3)
        await self.docker.call(*sql, f"CREATE ROLE app LOGIN PASSWORD '{self._app}'; "
                               f"CREATE ROLE reader LOGIN PASSWORD '{self._reader}'; "
                               "GRANT CREATE ON SCHEMA public TO app; "
                               "ALTER DEFAULT PRIVILEGES FOR ROLE app IN SCHEMA public GRANT SELECT ON TABLES TO reader")

    async def _ready(self, role: str, app: Application) -> None:
        # Probe via the same network alias used by the client, without project code.
        probe = """
        (async () => {
          const expected = Number(process.env.READY_STATUS);
          for (;;) {
            try {
              const r = await fetch(process.env.BASE_URL + process.env.READY_PATH,
                                    {signal: AbortSignal.timeout(1000)});
              if (r.status === expected) return;
            } catch {}
            await new Promise(resolve => setTimeout(resolve, 300));
          }
        })()
        """
        self.probing = app.id
        await self._node(role, None, ("node", "-e", probe),
                         {"BASE_URL": app.url, "READY_PATH": app.path, "READY_STATUS": str(app.status)},
                         limit=self.limits["readySeconds"])
        self.probing = None

    async def verify(self, source: Path, *, original: str | None = None) -> Step:
        """Trusted benchmark hook. Only the supervisor can restart the application."""
        if self.plan.verification.mode != "independent" or self.plan.service is None:
            raise StackError("Independent verification requires a database and a registered verifier")
        env = {"BASE_URL": self.base_url, "DATABASE_URL": self._url("reader", self._reader)}
        if original is not None:
            self._phase("restart")
            await self.docker.call("restart", "-t", "2", self.ids[self.plan.application.id])
            await self._ready("probe2", self.plan.application)
            env["ORIGINAL"] = original
        result = await self._node("recheck" if original else "verify", source, ("node", "verify.mjs"), env)
        assert result is not None
        return result

    async def run(self, execution_id: str, source: Path,
                  verify: Callable[[ProfileStack], Awaitable[None]] | None = None) -> list[Step]:
        if self.ids or not re.fullmatch(r"[0-9a-f]{32}", execution_id):
            raise ValueError("Expected a fresh stack and a UUID in hex format")
        if verify is not None and self.plan.verification.mode != "independent":
            raise ValueError("A verifier hook requires an independent verification plan")
        try:
            engine = await self.docker.engine()
        except StackError as exc:
            raise AttemptFailure("setup", str(exc), retryable=True, stage="test") from exc
        cleanup_order = self.plan.roles[::-1]
        # Persist every name this execution may create before the first Docker mutation.
        token = self.ctx.begin_stack(execution_id, engine, cleanup_order)
        self.network = f"w4m-{token}"
        self.label = f"{LABEL}={token}"
        try:
            async with asyncio.timeout(self.deadline):
                self._phase("network")
                await _create(self.docker, "network", "create", "--internal", "--label", self.label, self.network)
                if self.plan.service is not None:
                    await self._database()
                for command in self.plan.setup:
                    await self._node(command.id, source, command.argv, self._env(command),
                                     limit=self.limits["setupSeconds"])
                for app, probe in zip(self.plan.applications, self.plan.probes, strict=True):
                    await self._node(app.id, source, app.argv, self._env(app), limit=self.limits["totalSeconds"])
                    await self._ready(probe, app)
                client = await self._node("client", source, self.ctx.claim.inputs["integration"],
                                          {"BASE_URL": self.base_url}, limit=self.limits["suiteSeconds"])
                if client and not client.exit_code and verify:
                    await verify(self)
                if self.steps[-1].exit_code:
                    if self.images.browser:
                        await self._capture_failure(self.steps[-1])
                    # A lost service must not spend a code repair on a client-side symptom.
                    for app, role in zip(self.plan.applications, self.plan.diagnostics, strict=True):
                        await self._ready(role, app)
                return self.steps
        except (StackError, TimeoutError) as exc:
            logs = {}
            service = self.plan.service.id if self.plan.service else None
            for role in dict.fromkeys(r for r in (self.phase, *self.apps, service) if r):
                if role in self.ids:
                    try:
                        logs[role] = await self._logs(role)
                    except StackError:
                        pass
            details = {"phase": self.phase, "logs": logs}
            if self.failure_logs:
                details["failureLogs"] = self.failure_logs
            phase = self.phase
            if self.probing:
                details["application"] = self.probing
                phase += f" for {self.probing}"
            raise AttemptFailure("setup", f"Integration stack failed during {phase}: {str(exc) or 'timeout'}",
                                 retryable=True, stage="test", details=details) from exc
        finally:
            # Cancellation can also arrive after the client exits, during teardown.
            teardown = asyncio.create_task(self._finish(token, engine, execution_id, cleanup_order))
            try:
                await asyncio.shield(teardown)
            except asyncio.CancelledError:
                await teardown
                raise

    async def _finish(self, token: str, engine: str, execution_id: str, cleanup_order: Sequence[str]) -> None:
        try:
            await cleanup(self.docker, token, engine, cleanup_order)
        except StackError as exc:
            raise AttemptFailure("cleanup", str(exc), retryable=True, stage="test",
                                 details={"executionId": execution_id}) from exc
        self.ctx.finish_stack(token)


# Compatibility name for the order benchmark supervisor.
NodePostgresStack = ProfileStack
