"""Strict daemon-owned stack definitions. Resolution performs no Git or Docker operations."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigError, Work4MeError
from .protocol import canonical_json, validate_argv

RUNTIMES = {"node22-npm": "node:22-bookworm-slim"}
BROWSER_IMAGE = "work4me/chromium:node22-bookworm-v1"
SERVICES = {"postgres16": "postgres:16-alpine"}
LIMITS = {"readySeconds": 30, "setupSeconds": 60, "suiteSeconds": 230, "totalSeconds": 450}
RESERVED = {"node-npm", "node-postgres", "fixture", "git-fixture"}
# Names the supervisor creates itself. "network" is the inventory key of the stack network.
SUPERVISOR_ROLES = frozenset({"probe", "probe2", "client", "verify", "recheck", "diagnose", "network"})
_NAME = re.compile(r"[a-z][a-z0-9-]{0,61}[a-z0-9]|[a-z]")
ROLE_NAME = _NAME


@dataclass(frozen=True)
class Database:
    id: str
    type: str
    database: str
    image: str


@dataclass(frozen=True)
class Command:
    id: str
    argv: tuple[str, ...]
    database: str | None


@dataclass(frozen=True)
class Application(Command):
    port: int
    path: str
    status: int
    depends_on: tuple[str, ...] = ()

    @property
    def url(self) -> str:
        return f"http://{self.id}:{self.port}"


@dataclass(frozen=True)
class Verification:
    mode: str
    id: str | None = None
    version: int | None = None
    digest: str | None = None


@dataclass(frozen=True)
class Plan:
    version: int
    id: str
    runtime: str
    image: str
    service: Database | None
    setup: tuple[Command, ...]
    applications: tuple[Application, ...]
    verification: Verification
    limits: tuple[tuple[str, int], ...]
    browser_image: str | None = None

    @property
    def application(self) -> Application:
        """The client target is the root of the graph, started last."""
        return self.applications[-1]

    @property
    def probes(self) -> tuple[str, ...]:
        return tuple(f"probe-{i}" for i in range(1, len(self.applications))) + ("probe",)

    @property
    def diagnostics(self) -> tuple[str, ...]:
        return tuple(f"diagnose-{i}" for i in range(1, len(self.applications))) + ("diagnose",)

    @property
    def roles(self) -> tuple[str, ...]:
        roles = [self.service.id] if self.service else []
        roles.extend(command.id for command in self.setup)
        for app, probe in zip(self.applications, self.probes, strict=True):
            roles.extend((app.id, probe))
        roles.append("client")
        if self.verification.mode == "independent":
            roles.extend(("verify", "probe2", "recheck"))
        # The supervisor may probe again after a failed check to separate outages from assertions.
        roles.extend(self.diagnostics)
        return tuple(roles)

    def serialized(self) -> dict[str, Any]:
        data = asdict(self)
        if self.browser_image is None:
            del data["browser_image"]
        if len(self.applications) == 1:
            # Preserve pinned definitions and receipt digests from single-app releases.
            data["application"] = data.pop("applications")[0]
            del data["application"]["depends_on"]
        return data

    def snapshot(self) -> dict[str, Any]:
        # Only the authorized execution contract is pinned. An unrelated ACL edit
        # must not invalidate jobs that remain authorized.
        data = self.serialized()
        data.update(limits=dict(self.limits), roles=self.roles, cleanupOrder=self.roles[::-1])
        encoded = canonical_json(data)
        return {"definition": json.loads(encoded), "digest": hashlib.sha256(encoded).hexdigest()}


@dataclass(frozen=True)
class Definition:
    plan: Plan
    repositories: frozenset[str]


@dataclass(frozen=True)
class Catalog:
    directory: Path | None = None
    definitions: tuple[Definition, ...] = ()

    def contains(self, name: str) -> bool:
        return any(d.plan.id == name for d in self.definitions)

    def resolve(self, name: str, repository: str, *, tests: bool, env_ref: str | None = None) -> Plan:
        definition = next((d for d in self.definitions if d.plan.id == name), None)
        if definition is None:
            raise ConfigError("Unknown or disabled stack profile")
        if not tests or env_ref is not None:
            raise ConfigError("Stack profiles require testing enabled and no testEnvRef")
        if repository not in definition.repositories:
            raise ConfigError("Repository is not authorized for this profile")
        return definition.plan

    def recheck(self, pinned: dict, name: str, repository: str, *, tests: bool) -> Plan:
        current = self.resolve(name, repository, tests=tests)
        if current.snapshot() != pinned:
            raise ConfigError("Stack profile changed since admission")
        return current


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("Duplicate JSON field")
        result[key] = value
    return result


def _object(value, field: str, required: str, optional: str = "") -> dict:
    required_keys = set(required.split())
    if not isinstance(value, dict) or required_keys - value.keys() or value.keys() - required_keys - set(optional.split()):
        raise ConfigError(f"{field} has missing or unsupported fields")
    return value


def _number(value, field: str, maximum: int, minimum: int = 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConfigError(f"{field} must be an integer from {minimum} to {maximum}")
    return value


def _name(value, field: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ConfigError(f"Invalid {field}")
    return value


def _command(data: dict, database: Database | None) -> Command:
    if "database" in data and (database is None or data["database"] != database.id):
        raise ConfigError("Unresolved database binding")
    try:
        args = validate_argv(data, "argv")
    except Work4MeError as exc:
        raise ConfigError("Invalid command argv") from exc
    if not args[0].strip():
        raise ConfigError("Empty executable")
    return Command(_name(data["id"], "role ID"), args, data.get("database"))


def verifier_digest(script: Path, manifests: Path) -> str:
    digest = hashlib.sha256()
    for path in (script, manifests / "package.json", manifests / "package-lock.json"):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _applications(items: Any, db: Database | None, target: str) -> tuple[Application, ...]:
    if not isinstance(items, list) or not 1 <= len(items) <= 4:
        raise ConfigError("Expected one to four HTTP applications")
    apps = {}
    for item in items:
        app = _object(item, "application", "id argv port ready", "database dependsOn")
        command = _command(app, db)
        if command.id in apps:
            raise ConfigError("Duplicate application ID")
        probe = _object(app["ready"], "readiness", "httpPath status")
        path = probe["httpPath"]
        if (not isinstance(path, str) or not re.fullmatch(r"/[A-Za-z0-9._~/-]*", path)
                or "//" in path or any(part in (".", "..") for part in path.split("/"))):
            raise ConfigError("Expected a local HTTP readiness path")
        dependencies = app.get("dependsOn", [])
        if not isinstance(dependencies, list):
            raise ConfigError("dependsOn must be an array of application IDs")
        ids = tuple(sorted(_name(dep, "application dependency") for dep in dependencies))
        if len(ids) != len(set(ids)):
            raise ConfigError("Duplicate application dependency")
        apps[command.id] = Application(command.id, command.argv, command.database,
                                       _number(app["port"], "port", 65535), path,
                                       _number(probe["status"], "status", 299, 200), ids)

    ordered: dict[str, Application] = {}
    visiting: set[str] = set()

    def visit(name: str) -> None:
        if name in ordered:
            return
        if name not in apps:
            raise ConfigError("Unknown application dependency or client target")
        if name in visiting:
            raise ConfigError("Cycle in application dependencies")
        visiting.add(name)
        for dependency in apps[name].depends_on:
            visit(dependency)
        visiting.remove(name)
        ordered[name] = apps[name]

    visit(target)
    if len(ordered) != len(apps):
        raise ConfigError("Every application must be reachable from the client target")
    return tuple(ordered.values())


def parse_definition(data: Any, name: str, *, order_digest: str | None = None) -> Definition:
    _object(data, "profile", "version id repositories runtime services applications client verification", "setup limits")
    _number(data["version"], "version", 1)
    if _name(data["id"], "profile ID") != name or name in RESERVED:
        raise ConfigError("Profile ID is reserved or differs from filename")
    repos = data["repositories"]
    if not isinstance(repos, list) or not repos:
        raise ConfigError("Expected a nonempty repositories array")
    for repo in repos:
        if (not isinstance(repo, str) or repo == "/" or not repo.startswith("/") or repo.startswith("//")
                or ".." in Path(repo).parts or str(Path(repo)) != repo or "\x00" in repo):
            raise ConfigError("Expected canonical absolute Git common directory paths")
    if len(set(repos)) != len(repos):
        raise ConfigError("Duplicate repository")
    runtime = _name(data["runtime"], "runtime")
    if runtime not in RUNTIMES:
        raise ConfigError("Unsupported runtime")
    services = data["services"]
    if not isinstance(services, list) or len(services) > 1:
        raise ConfigError("Expected zero or one service")
    db = None
    if services:
        service = _object(services[0], "service", "id type database")
        kind = _name(service["type"], "service type")
        database = service["database"]
        if (kind not in SERVICES or not isinstance(database, str)
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", database) or database in ("template0", "template1")):
            raise ConfigError("Unsupported service or database name")
        db = Database(_name(service["id"], "service ID"), kind, database, SERVICES[kind])
    setup = data.get("setup", [])
    if not isinstance(setup, list):
        raise ConfigError("setup must be an array")
    commands = tuple(_command(_object(step, "setup step", "id argv", "database"), db) for step in setup)
    client = _object(data["client"], "client", "target", "browser")
    if "browser" in client and client["browser"] != "chromium":
        raise ConfigError("Only the registered chromium browser client is supported")
    target = client["target"]
    applications = _applications(data["applications"], db, _name(target, "client target"))
    names = [*(app.id for app in applications), *(s.id for s in commands)] + ([db.id] if db else [])
    if len(names) != len(set(names)) or set(names) & SUPERVISOR_ROLES:
        raise ConfigError("Duplicate or reserved role")
    verify = _object(data["verification"], "verification", "mode", "id version")
    if verify == {"mode": "project"}:
        verification = Verification("project")
    elif (verify == {"mode": "independent", "id": "order-retry", "version": 1}
          and type(verify["version"]) is int and db and applications[-1].database
          and isinstance(order_digest, str) and re.fullmatch(r"[0-9a-f]{64}", order_digest)):
        verification = Verification("independent", "order-retry", 1, order_digest)
    else:
        raise ConfigError("Invalid verification mode or unregistered verifier")
    limits = _object(data.get("limits", {}), "limits", "", " ".join(LIMITS))
    effective = {k: _number(limits.get(k, cap), k, cap) for k, cap in LIMITS.items()}
    if max(v for k, v in effective.items() if k != "totalSeconds") > effective["totalSeconds"]:
        raise ConfigError("A step deadline exceeds totalSeconds")
    plan = Plan(1, name, runtime, RUNTIMES[runtime], db, commands, applications, verification,
                tuple(effective.items()), BROWSER_IMAGE if "browser" in client else None)
    if len(set(plan.roles)) != len(plan.roles):
        raise ConfigError("Role collides with a generated application probe")
    return Definition(plan, frozenset(repos))


def load_catalog(directory: Path | None, benchmark: Path | None = None) -> Catalog:
    if directory is None:
        return Catalog()
    if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
        raise ConfigError("WORK4ME_PROFILE_DIR must be an absolute, non-symlink directory")
    definitions = []
    try:
        directory = directory.resolve(strict=True)
        digest = None
        for path in sorted(directory.iterdir()):
            if not path.name.endswith(".json"):
                continue
            if path.is_symlink() or not path.is_file():
                raise ConfigError("Profile must be a regular JSON file")
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
            if benchmark and digest is None and isinstance(data, dict) and data.get("verification") != {"mode": "project"}:
                digest = verifier_digest(benchmark / "verify.mjs", benchmark / "app")
            definition = parse_definition(data, path.stem, order_digest=digest)
            for repo in definition.repositories:
                common = Path(repo)
                if common.resolve() != common or directory.is_relative_to(common.parent if common.name == ".git" else common):
                    raise ConfigError("Use canonical Git paths and keep profiles outside authorized checkouts")
            definitions.append(definition)
    except (OSError, ValueError, RecursionError, RuntimeError, ConfigError) as exc:
        reason = str(exc) if isinstance(exc, ConfigError) else "Cannot read profile JSON or resolve paths"
        raise ConfigError(f"WORK4ME_PROFILE_DIR: {reason}") from exc
    return Catalog(directory, tuple(definitions))
