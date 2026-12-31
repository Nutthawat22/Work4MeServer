"""Build and publish job commits without touching the caller's checkout."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from .gitrepo import run_git
from .model import DOCUMENT_PATHS
from .protocol import canonical_json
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


def _saved_ref(claim: Claim) -> str:
    """Where every job with this repository, base commit and specification saves its reviewed rounds."""
    key = hashlib.sha256(canonical_json([claim.repository, claim.base_commit, claim.spec_md])).hexdigest()
    return f"refs/work4me/reviews/{key}"


async def save_round(claim: Claim, local: Claim, tree: str, record: dict[str, Any]) -> None:
    """Keep `tree` and its review `record` as the starting point of a later attempt or job.

    It is unverified work: it never becomes a candidate or a reviewed commit by itself.
    """
    message = f"Work4Me saved round of {claim.job_id}\n\n{json.dumps(record)}\n"
    commit = (await _git(local, "commit-tree", tree, "-p", claim.base_commit, data=message.encode("utf-8"))).strip()
    await _git(claim, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", local.repository,
               f"+{commit}:{_saved_ref(claim)}")


async def load_round(claim: Claim) -> tuple[str, dict[str, Any]] | None:
    """The saved commit and its record, or None."""
    commit = await _branch_head(claim, _saved_ref(claim))
    if commit is None:
        return None
    # Headers, subject and record are separated by blank lines.
    return commit, json.loads((await _git(claim, "cat-file", "commit", commit)).split("\n\n", 2)[2])


async def delete_round(claim: Claim) -> None:
    await _git(claim, "update-ref", "-d", _saved_ref(claim))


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


async def publish_tested(claim: Claim, reviewed: str, candidate: str, message: str) -> str:
    """Advance the job's branch from the reviewed commit to the tested commit.

    `candidate` is the commit the tests passed on. When it is the reviewed commit,
    an empty commit on top records the passed tests. Otherwise `candidate` is a child
    of the reviewed commit (the fixes made while testing) and the branch moves to it.
    A resumed attempt that already advanced the branch reuses that commit.
    """
    ref = f"refs/heads/{claim.result_branch}"
    await _check_checkout(claim, ref)
    current = await _branch_head(claim, ref)
    if current is None:
        raise GitDeliveryError(f"{claim.result_branch} does not exist; the reviewed commit was not published")
    if candidate != reviewed:
        parents = (await _git(claim, "rev-list", "--parents", "-n", "1", candidate)).split()
        if parents[1:] != [reviewed]:
            raise GitDeliveryError(f"tested commit {candidate} is not a child of the reviewed commit {reviewed}")
    tree = (await _git(claim, "rev-parse", f"{candidate}^{{tree}}")).strip()
    if current != reviewed:
        if current == candidate:
            return current
        parents = (await _git(claim, "rev-list", "--parents", "-n", "1", current)).split()
        if (candidate == reviewed and parents[1:] == [reviewed]
                and (await _git(claim, "rev-parse", f"{current}^{{tree}}")).strip() == tree):
            return current
        raise GitDeliveryError(f"{claim.result_branch} moved to {current} after review")
    if candidate == reviewed:
        body = f"{message}\nReviewed commit: {reviewed}\nDelivery ID: {uuid4()}\n"
        tested = (await _git(claim, "commit-tree", tree, "-p", reviewed, data=body.encode("utf-8"))).strip()
    else:
        tested = candidate
    await _git(claim, "update-ref", "--no-deref", ref, tested, reviewed)
    if await _branch_head(claim, ref) != tested:
        raise GitDeliveryError(f"{claim.result_branch} moved during delivery")
    await _check_checkout(claim, ref)
    return tested
