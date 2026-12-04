"""Build and publish job commits without touching the caller's checkout."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .gitrepo import run_git
from .model import DOCUMENT_PATHS
from .store import Claim


class GitDeliveryError(Exception):
    pass


async def _git(
    claim: Claim, *args: str, data: bytes | None = None, index: Path | None = None
) -> str:
    return await delivery_git(f"--git-dir={claim.repository}", *args, data=data, index=index)


async def delivery_git(
    location: str, *args: str, data: bytes | None = None, index: Path | None = None
) -> str:
    try:
        code, out, err = await run_git(
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "user.name=Work4Me",
            "-c", "user.email=work4me@localhost",
            "-c", "commit.gpgSign=false",
            location,
            *args,
            data=data,
            index=index,
            isolated=True,
        )
    except (OSError, TimeoutError) as exc:
        raise GitDeliveryError(f"git {args[0]} could not finish: {exc}") from exc
    if code != 0:
        raise GitDeliveryError(f"git {args[0]} failed: {err}")
    return out


async def build_candidate(claim: Claim) -> str:
    with TemporaryDirectory(prefix="work4me-index-") as directory:
        index = Path(directory) / "index"
        await _git(claim, "read-tree", claim.base_commit, index=index)
        return await commit_candidate(claim, index=index, title="Work4Me Git fixture")


async def commit_candidate(claim: Claim, *, index: Path, title: str, review: str | None = None) -> str:
    for path, document in zip(DOCUMENT_PATHS, (claim.plan_md, claim.spec_md), strict=True):
        if review is not None:
            document = f"{document}\n\n## Work4Me review\n\n{review}\n"
        blob = (await _git(claim, "hash-object", "-w", "--stdin", data=document.encode("utf-8"))).strip()
        await _git(claim, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", index=index)
    tree = (await _git(claim, "write-tree", index=index)).strip()
    # Separate daemon state directories can both assign j1. Give each candidate
    # a unique ID so an unrelated branch can never look like a resumed delivery.
    message = f"{title} for {claim.job_id}\n\nDelivery ID: {uuid4()}\n"
    commit = await _git(
        claim,
        "commit-tree", tree, "-p", claim.base_commit,
        data=message.encode("utf-8"),
    )
    return commit.strip()


async def _branch_head(claim: Claim, ref: str) -> str | None:
    records = await _git(claim, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref)
    for line in records.splitlines():
        name, sha, target = line.split(" ", 2)
        if name == ref:
            if target:
                raise GitDeliveryError(f"{claim.result_branch} is a symbolic ref")
            return sha
    return None


async def _check_checkout(claim: Claim, ref: str) -> None:
    worktrees = await _git(claim, "worktree", "list", "--porcelain", "-z")
    if f"branch {ref}" in worktrees.split("\0"):
        raise GitDeliveryError(f"{claim.result_branch} is checked out in a worktree")


async def publish_candidate(claim: Claim, commit: str) -> None:
    if (await _git(claim, "cat-file", "-t", commit)).strip() != "commit":
        raise GitDeliveryError(f"{commit} is not a commit")
    ref = f"refs/heads/{claim.result_branch}"
    await _check_checkout(claim, ref)
    current = await _branch_head(claim, ref)
    if current is None:
        await _git(claim, "update-ref", "--no-deref", ref, commit, "0" * len(commit))
    elif current != commit:
        raise GitDeliveryError(f"{claim.result_branch} already points to {current}")
    if await _branch_head(claim, ref) != commit:
        raise GitDeliveryError(f"{claim.result_branch} moved during delivery")
    await _check_checkout(claim, ref)


async def publish_tested(claim: Claim, reviewed: str, message: str) -> str:
    """Advance the job's branch from the reviewed commit to a tested commit on top of it.

    The tested commit has the reviewed commit's tree and records that the checks
    passed. A resumed attempt that already advanced the branch reuses that commit.
    """
    ref = f"refs/heads/{claim.result_branch}"
    await _check_checkout(claim, ref)
    current = await _branch_head(claim, ref)
    if current is None:
        raise GitDeliveryError(f"{claim.result_branch} does not exist; the reviewed commit was not published")
    tree = (await _git(claim, "rev-parse", f"{reviewed}^{{tree}}")).strip()
    if current != reviewed:
        parents = (await _git(claim, "rev-list", "--parents", "-n", "1", current)).split()
        if parents[1:] == [reviewed] and (await _git(claim, "rev-parse", f"{current}^{{tree}}")).strip() == tree:
            return current
        raise GitDeliveryError(f"{claim.result_branch} moved to {current} after review")
    body = f"{message}\nReviewed commit: {reviewed}\nDelivery ID: {uuid4()}\n"
    tested = (await _git(claim, "commit-tree", tree, "-p", reviewed, data=body.encode("utf-8"))).strip()
    await _git(claim, "update-ref", "--no-deref", ref, tested, reviewed)
    if await _branch_head(claim, ref) != tested:
        raise GitDeliveryError(f"{claim.result_branch} moved during delivery")
    await _check_checkout(claim, ref)
    return tested
