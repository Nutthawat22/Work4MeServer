"""Daemon-owned, disposable Node/PostgreSQL integration environments."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .process import ProcessTimeout, run_process
from .runner import AttemptContext, AttemptFailure
from .store import Store

LABEL = "work4me.stack"
BASE_URL = "http://api:3000"
# Cleanup order also defines the only resource names that recovery may remove.
ROLES = ("diagnose", "recheck", "verify", "client", "probe2", "probe", "api", "seed", "migrate", "db")
TOKEN = re.compile(r"[0-9a-f]{32}-j[0-9]+-a[0-9]+-[0-9a-f]{32}")


class StackError(Exception):
    """Infrastructure error. Never include raw Docker arguments or credentials."""


@dataclass(frozen=True)
class StackImages:
    node: str
    postgres: str

    @classmethod
    async def resolve(cls, docker: Docker, node: str = "node:22-bookworm-slim") -> StackImages:
        async def local(tag: str) -> str:
            image = await docker.call("image", "inspect", "--format", "{{.Id}}", "--", tag)
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise StackError(f"Cannot resolve local image {tag}")
            return image

        return cls(await local(node), await local("postgres:16-alpine"))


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


async def _inventory(docker: Docker, token: str) -> dict[str, str]:
    if not TOKEN.fullmatch(token):
        raise StackError("Invalid stack ownership record")
    prefix = f"w4m-{token}"
    names = {f"{prefix}-{role}": role for role in ROLES}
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


async def cleanup(docker: Docker, token: str, engine: str) -> None:
    try:
        async with asyncio.timeout(30):
            if await docker.engine() != engine:
                raise StackError(f"Docker engine changed, cannot confirm cleanup for {token}")
            resources = await _inventory(docker, token)
            for role in ROLES:
                if role in resources:
                    await docker.call("rm", "-fv", resources[role])
            if "network" in resources:
                await docker.call("network", "rm", resources["network"])
            if await _inventory(docker, token):
                raise StackError(f"Resources remain for {token}")
    except TimeoutError as exc:
        raise StackError(f"Cleanup timed out for {token}") from exc


async def reconcile_stacks(store: Store, docker: Docker | None = None) -> None:
    """Called under the daemon state lock before accepting work."""
    for token, engine in store.pending_stacks().items():
        await cleanup(docker or Docker(), token, engine)
        store.finish_stack(token)


class NodePostgresStack:
    """One integration execution. Inputs are prepared, Git-free, locked npm exports."""

    def __init__(self, ctx: AttemptContext, images: StackImages, docker: Docker, *, deadline: float = 450):
        self.ctx = ctx
        self.images = images
        self.docker = docker
        self.deadline = deadline
        self.phase = "prepare"
        self.steps: list[Step] = []
        self.ids: dict[str, str] = {}
        self._admin, self._app, self._reader = (secrets.token_hex(24) for _ in range(3))

    def _phase(self, phase: str) -> None:
        self.phase = phase
        self.ctx.progress("test", f"Integration stack: {phase}", suite="integration")

    async def _logs(self, role: str) -> str:
        output = await self.docker.call("logs", "--tail", "100", self.ids[role])
        for value in (self._admin, self._app, self._reader):
            output = output.replace(value, "[redacted]")
        return output[-6000:]

    async def _launch(self, role: str, *args: str) -> str:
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
        options = ["--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--cap-drop", "ALL",
                   "--init", "--tmpfs", "/tmp:rw,nosuid,size=1g", "-e", "HOME=/tmp"]
        if role == "api":
            options.extend(["--network-alias", "api"])
        if source is not None:
            # A private writable copy per container prevents cache or source changes crossing phases.
            if (source / ".git").exists() or source.is_symlink() or "," in str(source):
                raise StackError("Expected a disposable Git-free project export")
            options.extend(["--mount", f"type=bind,src={source.resolve()},dst=/input,readonly"])
            argv = ("sh", "-ec", 'mkdir /tmp/app && cp -R /input/. /tmp/app && cd /tmp/app && exec "$@"',
                    "work4me", *argv)
        for key, value in env.items():
            options.extend(["-e", f"{key}={value}"])
        container = await self._launch(role, *options, "--entrypoint", "/usr/bin/timeout", self.images.node,
                                       "-k", "5", str(limit), *argv)
        if role == "api":
            return None
        code = int(await self.docker.call("wait", container, timeout=limit + 7))
        step = Step(role, code, await self._logs(role), int((monotonic() - start) * 1000))
        self.steps.append(step)
        if code in (124, 125, 126, 127, 137) or (code and role not in ("client", "verify", "recheck")):
            raise StackError(f"{role} exited with status {code}")
        return step

    async def _database(self) -> None:
        self._phase("db")
        db = await self._launch("db", "--network-alias", "db", "--tmpfs", "/var/lib/postgresql/data:size=512m",
                                "-e", f"POSTGRES_PASSWORD={self._admin}", "-e", "POSTGRES_DB=orders",
                                self.images.postgres)
        sql = ("exec", "-e", f"PGPASSWORD={self._admin}", db, "psql", "-XAt", "-U", "postgres",
               "-h", "127.0.0.1", "-d", "orders", "-v", "ON_ERROR_STOP=1", "-c")
        self._phase("database readiness")
        async with asyncio.timeout(30):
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

    async def _ready(self, role: str) -> None:
        # Probe via the same network alias used by the client, without project code.
        probe = """
        (async () => {
          for (;;) {
            try {
              const r = await fetch(process.env.BASE_URL + '/health', {signal: AbortSignal.timeout(1000)});
              if (r.status === 200) return;
            } catch {}
            await new Promise(resolve => setTimeout(resolve, 300));
          }
        })()
        """
        await self._node(role, None, ("node", "-e", probe), {"BASE_URL": BASE_URL}, limit=30)

    async def verify(self, source: Path, *, original: str | None = None) -> Step:
        """Trusted benchmark hook. Only the supervisor can restart the application."""
        env = {"BASE_URL": BASE_URL, "DATABASE_URL": f"postgres://reader:{self._reader}@db/orders"}
        if original is not None:
            self._phase("restart")
            await self.docker.call("restart", "-t", "2", self.ids["api"])
            await self._ready("probe2")
            env["ORIGINAL"] = original
        result = await self._node("recheck" if original else "verify", source, ("node", "verify.mjs"), env)
        assert result is not None
        return result

    async def run(self, execution_id: str, source: Path,
                  verify: Callable[[NodePostgresStack], Awaitable[None]] | None = None) -> list[Step]:
        if self.ids or not re.fullmatch(r"[0-9a-f]{32}", execution_id):
            raise ValueError("Expected a fresh stack and a UUID in hex format")
        try:
            engine = await self.docker.engine()
        except StackError as exc:
            raise AttemptFailure("setup", str(exc), retryable=True, stage="test") from exc
        token = self.ctx.begin_stack(execution_id, engine)
        self.network = f"w4m-{token}"
        self.label = f"{LABEL}={token}"
        try:
            async with asyncio.timeout(self.deadline):
                self._phase("network")
                await _create(self.docker, "network", "create", "--internal", "--label", self.label, self.network)
                await self._database()
                env = {"DATABASE_URL": f"postgres://app:{self._app}@db/orders"}
                for role in ("migrate", "seed"):
                    await self._node(role, source, ("npm", "run", role), env)
                await self._node("api", source, ("npm", "start"), env, limit=450)
                await self._ready("probe")
                client = await self._node("client", source, self.ctx.claim.inputs["integration"],
                                          {"BASE_URL": BASE_URL}, limit=230)
                if client and not client.exit_code and verify:
                    await verify(self)
                if self.steps[-1].exit_code:
                    # A lost service must not spend a code repair on a client-side symptom.
                    await self._ready("diagnose")
                return self.steps
        except (StackError, TimeoutError) as exc:
            logs = {}
            for role in dict.fromkeys((self.phase, "api", "db")):
                if role in self.ids:
                    try:
                        logs[role] = await self._logs(role)
                    except StackError:
                        pass
            raise AttemptFailure("setup", f"Integration stack failed during {self.phase}: {str(exc) or 'timeout'}",
                                 retryable=True, stage="test", details={"phase": self.phase, "logs": logs}) from exc
        finally:
            # Cancellation can also arrive after the client exits, during teardown.
            teardown = asyncio.create_task(self._finish(token, engine, execution_id))
            try:
                await asyncio.shield(teardown)
            except asyncio.CancelledError:
                await teardown
                raise

    async def _finish(self, token: str, engine: str, execution_id: str) -> None:
        try:
            await cleanup(self.docker, token, engine)
        except StackError as exc:
            raise AttemptFailure("cleanup", str(exc), retryable=True, stage="test",
                                 details={"executionId": execution_id}) from exc
        self.ctx.finish_stack(token)
