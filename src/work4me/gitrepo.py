"""Git subprocess handling and read-only admission checks.

Commands run with a scrubbed environment so an inherited GIT_DIR or index
cannot redirect them, and with optional locks disabled.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from .errors import COMMIT_NOT_FOUND, REPOSITORY_UNAVAILABLE, Work4MeError

GIT_TIMEOUT = 30.0

T = TypeVar("T")


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        LC_ALL="C",
    )
    return env


async def run_git(
    *args: str, timeout: float = GIT_TIMEOUT, data: bytes | None = None, index: Path | None = None,
    isolated: bool = False,
) -> tuple[int, str, str]:
    """Run git and return (exit code, raw stdout, stripped stderr). Stdout is not stripped:
    paths can legitimately end in whitespace."""
    env = git_env()
    if isolated:
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    assert proc.returncode is not None
    return proc.returncode, os.fsdecode(out), err.decode("utf-8", "replace").strip()


async def _fs(call: Callable[[], T], path: str, timeout: float) -> T:
    """Run a filesystem call on a worker thread so a hung mount cannot block the event loop."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(call), timeout)
    except TimeoutError:
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"timed out accessing {path}") from None


async def resolve_repository(path: str, timeout: float = GIT_TIMEOUT) -> str:
    """Return the canonical Git common directory for `path`."""
    if not await _fs(Path(path).is_dir, path, timeout):
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"repository {path} is not an accessible directory")
    try:
        code, out, err = await run_git("-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=timeout)
    except TimeoutError:
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"git timed out resolving {path}") from None
    except OSError as exc:
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"cannot run git: {exc}") from None
    common_dir = out.removesuffix("\n")
    if code != 0 or not common_dir:
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"{path} is not a Git repository: {err or 'git rev-parse failed'}")
    identity = await _fs(lambda: os.path.realpath(common_dir), path, timeout)
    try:
        identity.encode("utf-8")
    except UnicodeEncodeError:
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"the Git directory of {path} is not a UTF-8 path") from None
    return identity


async def verify_commit(common_dir: str, sha: str, timeout: float = GIT_TIMEOUT) -> None:
    """Check that the full SHA names a commit object present in the repository."""
    try:
        code, out, _ = await run_git(
            f"--git-dir={common_dir}",
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{sha}^{{commit}}",
            timeout=timeout,
        )
    except TimeoutError:
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"git timed out verifying {sha}") from None
    except OSError as exc:
        raise Work4MeError(REPOSITORY_UNAVAILABLE, f"cannot run git: {exc}") from None
    if code != 0 or out.strip().lower() != sha:
        raise Work4MeError(COMMIT_NOT_FOUND, f"baseCommit {sha} is not a commit in {common_dir}", baseCommit=sha)
