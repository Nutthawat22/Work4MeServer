"""Read-only preflight for a configured profile and a pinned Git project."""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import gitrepo
from .catalog import Plan, unique_fields
from .config import load_profile_settings
from .errors import ConfigError, Work4MeError
from .protocol import validate_argv
from .stack import Docker, StackError


async def _git(common: str, *args: str) -> str:
    try:
        code, output, _ = await gitrepo.run_git(f"--git-dir={common}", *args, isolated=True)
    except (OSError, TimeoutError) as exc:
        raise ConfigError("Cannot read pinned repository inputs") from exc
    if code:
        raise ConfigError("Cannot read pinned repository inputs")
    return output


async def validate_inputs(common: str, sha: str, plan: Plan,
                          submitted: tuple[tuple[str, ...], ...] | None = None, *,
                          directory: Path | None = None) -> None:
    if directory:
        # A linked checkout may be anywhere, including outside the common Git directory's parent.
        listing = await _git(common, "worktree", "list", "--porcelain", "-z")
        if any(directory.is_relative_to(Path(field[9:]).resolve())
               for field in listing.split("\0") if field.startswith("worktree ")):
            raise ConfigError("Profile directory must be outside authorized checkouts")
    names = ("package.json", "package-lock.json", "work4me.json")
    listing = await _git(common, "ls-tree", sha, "--", *names)
    modes = {row.split("\t")[1]: row.split()[0] for row in listing.splitlines()}
    inputs = {}
    for name in names:
        if name == "work4me.json" and submitted is not None and name not in modes:
            continue
        if modes.get(name) not in ("100644", "100755"):
            raise ConfigError(f"Expected regular {name} in the pinned commit")
        try:
            content = await _git(common, "cat-file", "blob", f"{sha}:{name}")
            data = json.loads(content.encode("utf-8"), object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            raise ConfigError(f"Invalid JSON in pinned {name}") from None
        if not isinstance(data, dict):
            raise ConfigError(f"Expected an object in pinned {name}")
        inputs[name] = data
    lock = inputs["package-lock.json"]
    version = lock.get("lockfileVersion")
    if type(version) is not int or version not in (1, 2, 3):
        raise ConfigError("Unsupported pinned package-lock.json version")
    if "work4me.json" not in inputs:
        assert submitted is not None
        commands = list(submitted)
    else:
        request = inputs["work4me.json"]
        if request.keys() - {"testProfile", "unit", "integration"}:
            raise ConfigError("Unsupported fields in pinned work4me.json")
        if request.get("testProfile") != plan.id:
            raise ConfigError("Pinned work4me.json must select this profile and omit testEnvRef")
        try:
            commands = [validate_argv(request, suite) for suite in ("unit", "integration")]
        except Work4MeError as exc:
            raise ConfigError("Pinned work4me.json needs explicit unit and integration argument arrays") from exc
        if submitted is not None and tuple(commands) != submitted:
            raise ConfigError("Submitted commands differ from pinned work4me.json")
    _check_scripts(inputs["package.json"], [*commands, *(s.argv for s in (*plan.setup, *plan.applications))])


def _check_scripts(package: dict, commands: list[tuple[str, ...]]) -> None:
    scripts = package.get("scripts")
    for args in commands:
        if not args[0].strip():
            raise ConfigError("Empty command executable")
        if args[0] != "npm" or len(args) < 2:
            continue
        if args[1] in ("run", "run-script"):
            script = args[2] if len(args) > 2 else ""
        elif args[1] in ("test", "start"):
            script = args[1]
        else:
            continue
        value = scripts.get(script) if isinstance(scripts, dict) else None
        if not isinstance(value, str) or not value.strip():
            raise ConfigError("A required npm script is missing from pinned package.json")


async def check_profile(name: str, repository: Path, commit: str | None, config: Path | None) -> dict:
    catalog, enabled = load_profile_settings(config)
    try:
        root = repository.resolve()
        common = await gitrepo.resolve_repository(str(root))
        code, top, _ = await gitrepo.run_git("-C", str(root), "rev-parse", "--show-toplevel", isolated=True)
        if code:
            raise ConfigError("Expected a Git working tree")
        if catalog.directory and catalog.directory.is_relative_to(Path(top.removesuffix("\n")).resolve()):
            raise ConfigError("Profile directory must be outside the submitted checkout")
        plan = catalog.resolve(name, common, tests=enabled)
        sha = commit
        if sha is None:
            code, head, _ = await gitrepo.run_git("-C", str(root), "rev-parse", "--verify", "HEAD", isolated=True)
            if code:
                raise ConfigError("Cannot resolve checkout HEAD")
            sha = head.strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            raise ConfigError("Expected a full lowercase Git commit SHA")
        await gitrepo.verify_commit(common, sha)
        await validate_inputs(common, sha, plan, directory=catalog.directory)
    except (Work4MeError, OSError, TimeoutError) as exc:
        raise ConfigError("Cannot resolve repository or verify the selected commit") from exc
    docker = Docker()
    images = {}
    for tag in (plan.image, plan.service.image if plan.service else None, plan.browser_image):
        if tag is None:
            continue
        try:
            image_id = await docker.call("image", "inspect", "--format", "{{.Id}}", "--", tag)
        except StackError:
            raise ConfigError(f"Cannot inspect {tag}. Check Docker and local image availability") from None
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ConfigError(f"Invalid image ID for {tag}")
        images[tag] = image_id
    return {"profile": name, "profileDigest": plan.snapshot()["digest"], "commit": sha, "images": images,
            "verification": plan.verification.mode, "limits": dict(plan.limits), "roles": plan.roles,
            "executionEnabled": enabled}
