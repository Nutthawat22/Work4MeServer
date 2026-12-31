"""A single OpenCode implementation and review, followed by isolated Node checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from .catalog import Plan
from .check_integrity import require_preserved_checks
from .config import DEFAULT_NODE_IMAGE, Settings, parse_env_file
from .errors import ConfigError
from .git_delivery import (
    GitDeliveryError,
    commit_candidate,
    delete_round,
    delivery_git,
    load_round,
    publish_candidate,
    publish_tested,
    save_round,
)
from .model import DOCUMENT_PATHS, checkpoint_index
from .process import ProcessTimeout, run_process as _process
from .profiles import SUITES, OfflineNodeExecutor, SuiteExecutor, SuiteRun, require_final_receipts
from .runner import AttemptContext, AttemptFailure
from .stack import Docker, StackError, StackImages, cleanup
from .stack_suites import StackExecutor
from .verifiers import Verifiers
from .store import Claim

_PROFILE_CONFIG = Path("config/opencode/work4me.json")

#: Acceptance review rounds per implementation attempt.
REVIEW_ROUNDS = 3
#: Code repair turns shared across all attempts of a job.
CHECK_FIX_ROUNDS = 5
#: The longest one OpenCode session (an implementation turn or a review) may run.
AGENT_TIMEOUT_S = 60 * 60
#: The most output tokens one model step may produce; thinking counts. OpenCode's own cap of
#: 32,000 can go to thinking alone, so the step ends before any edit. A model with a lower
#: `limit.output` in the provider config keeps its own limit.
OUTPUT_TOKEN_MAX = 128_000
#: How much of a failed command's output goes back to the implementer.
OUTPUT_LIMIT = 6000
_CONTAINER_FAILURES = (124, 125, 126, 127, 137)


_CRITERION = re.compile(r"\bAC-[0-9]{1,4}\b")
#: A cancelled criterion, as in `AC-15 [obsolete; reason: ...]` or `**AC-15** [obsolete]`.
_OBSOLETE = re.compile(r"\b(AC-[0-9]{1,4})\b\**[ \t]*\[obsolete\b")
# The lines a review reports problems with, after an optional list marker.
_ITEM = r"^\W*(?:[0-9]+[.)]\W*)?"
_BLOCKING = re.compile(_ITEM + r"BLOCKING\s*(?:\[([^\]]*)\]\s*:?|:)\s*(.*)", re.I)
_NOTE = re.compile(_ITEM + r"NOTE\s*:\s*(.+)", re.I)
_ANSWER = re.compile(_ITEM + r"(F[0-9]+)\b[^:]*:\s*(NOT\s+FIXED|FIXED)\b", re.I)
_DATA_LOSS = re.compile(r"data[ -]?loss", re.I)


def covered_criteria(review: str) -> list[str]:
    """AC IDs on the review's last `COVERED:` line, in first-mention order. Empty if absent or `none`."""
    lines = [line.strip() for line in review.splitlines() if line.strip().upper().startswith("COVERED:")]
    if not lines:
        return []
    return list(dict.fromkeys(_CRITERION.findall(lines[-1])))


def review_excerpt(review: str, limit: int = 400) -> str:
    """The review's first paragraph on one line, cut to `limit` characters: the reviewer's lead finding."""
    paragraph = ""
    for block in review.strip().split("\n\n"):
        lines = [line.strip() for line in block.splitlines()
                 if line.strip() and not line.strip().upper().startswith(("COVERED:", "VERDICT:"))]
        if lines:
            paragraph = " ".join(lines)
            break
    return paragraph if len(paragraph) <= limit else paragraph[:limit - 1].rstrip() + "…"


def obsolete_criteria(spec: str) -> list[str]:
    """AC IDs the specification marks `[obsolete`, in specification order. They are cancelled wherever they appear."""
    return list(dict.fromkeys(_OBSOLETE.findall(spec)))


def required_criteria(spec: str) -> list[str]:
    """AC IDs the specification names and has not cancelled, in specification order."""
    obsolete = obsolete_criteria(spec)
    return [criterion for criterion in dict.fromkeys(_CRITERION.findall(spec)) if criterion not in obsolete]


def uncovered_criteria(spec: str, review: str) -> list[str]:
    """Required AC IDs that the review's `COVERED:` line does not name, in specification order."""
    covered = set(covered_criteria(review))
    return [criterion for criterion in required_criteria(spec) if criterion not in covered]


def track_findings(spec: str, review: str, findings: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[str]]:
    """The blocking findings after `review`, and the notes it adds.

    An earlier finding is `fixed` or `not fixed` as the review says; without an answer an open one
    is `not fixed`. A new finding is `open`. It blocks when its tag names data loss or a required
    criterion, or when it has no tag; any other tag makes it a note.
    """
    answers: dict[str, str] = {}
    added: list[str] = []
    notes: list[str] = []
    required = required_criteria(spec)
    for line in review.replace("**", "").splitlines():
        if answer := _ANSWER.match(line):
            answers[answer[1].upper()] = "fixed" if answer[2].upper() == "FIXED" else "not fixed"
        elif note := _NOTE.match(line):
            notes.append(note[1].strip())
        elif blocking := _BLOCKING.match(line):
            tag, text = blocking[1], blocking[2].strip()
            if text.rstrip(".").lower() == "none":
                continue
            blocks = tag is None or _DATA_LOSS.search(tag) or set(_CRITERION.findall(tag)) & set(required)
            (added if blocks else notes).append(text if tag is None else f"[{tag}] {text}")
    tracked = [{**finding, "status": answers.get(
        finding["id"], "fixed" if finding["status"] == "fixed" else "not fixed")} for finding in findings]
    tracked += [{"id": f"F{number}", "text": text, "status": "open"}
                for number, text in enumerate(added, len(findings) + 1)]
    return tracked, notes


def _open(findings: list[dict[str, str]]) -> list[dict[str, str]]:
    return [finding for finding in findings if finding["status"] != "fixed"]


def _scope_note(spec: str) -> str:
    """Tells a reviewer which criteria are cancelled. Empty when there are none."""
    obsolete = obsolete_criteria(spec)
    if not obsolete:
        return ""
    return (f"These acceptance criteria are obsolete and out of scope: {', '.join(obsolete)}. Do not require them, "
            "do not report them as missing, and leave them out of any COVERED: line. ")


async def _checkout(claim: Claim, commit: str, workspace: Path) -> Claim:
    await delivery_git("--no-pager", "clone", "--quiet", "--shared", "--no-checkout", "--", claim.repository, str(workspace))
    git_dir = str(workspace / ".git")
    location = f"--git-dir={git_dir}"
    try:
        await delivery_git(location, "cat-file", "-e", f"{commit}^{{commit}}")
    except GitDeliveryError:
        # Git disables local object sharing for shallow sources. A reviewed
        # candidate can exist there before any branch points to it.
        await delivery_git(location, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                           "--update-shallow", claim.repository, commit)
    await delivery_git(location, f"--work-tree={workspace}", "checkout", "--quiet", "--detach", commit)
    return replace(claim, repository=git_dir)


def _agent_environment(edit: bool) -> dict[str, str]:
    # Project tools get explicit permissions and no shell. The outer namespace
    # also omits the original repository, home directory and daemon state.
    permission = {
        "*": "deny",
        "external_directory": {"*": "deny", "/input": "allow", "/input/**": "allow"},
        "read": {"*": "allow", "*/.env": "deny", ".env": "deny", "*.env.*": "deny", "/profile/**": "deny"},
        "glob": "allow",
        "grep": "allow",
        "list": "allow",
        "edit": "allow" if edit else "deny",
    }
    return {
        "HOME": "/profile",
        "XDG_CONFIG_HOME": "/profile/config",
        "XDG_DATA_HOME": "/profile/data",
        "XDG_CACHE_HOME": "/profile/cache",
        "XDG_STATE_HOME": "/profile/state",
        "PATH": "/usr/bin:/bin",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "true",
        "OPENCODE_DISABLE_CLAUDE_CODE": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "true",
        "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": str(OUTPUT_TOKEN_MAX),
        "OPENCODE_CONFIG_CONTENT": json.dumps({"permission": permission, "share": "disabled"}),
    }


@dataclass(frozen=True)
class _Session:
    local: Claim
    workspace: Path
    inputs: Path
    profile: Path

    @property
    def location(self) -> str:
        return f"--git-dir={self.local.repository}"

    @property
    def worktree(self) -> str:
        return f"--work-tree={self.workspace}"


class OpenCodeExecutor:
    """Opt-in Node pilot. Runs one implementer and a separate read-only review."""

    def __init__(self, settings: Settings) -> None:
        # Only a trusted host can select this fixture. Never resolve it from a submitted checkout.
        self._verifiers = Verifiers(settings.order_benchmark)
        assert settings.coding_model is not None
        self._coding_model = settings.coding_model
        self._review_model = settings.orchestrator_model or settings.coding_model
        self._image = settings.node_image
        self._state_dir = settings.state_dir
        self._test_env_dir = settings.config_path.parent / "test-env"
        self._test_bypass = not settings.opencode_tests
        self._config = settings.opencode_config
        self._auth = settings.opencode_auth
        if self._config is None and self._auth is None:
            default_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            self._auth = default_data / "opencode/auth.json"

    def _prepare_profile(self, profile: Path) -> None:
        profile.mkdir(mode=0o700)
        if self._config is not None:
            config_file = profile / _PROFILE_CONFIG
            config_file.parent.mkdir(parents=True)
            config_file.write_text(json.dumps(self._config), encoding="utf-8")
        if self._auth is not None:
            if not self._auth.is_file():
                raise AttemptFailure("setup", "OpenCode auth.json was not found. Set WORK4ME_OPENCODE_AUTH.", retryable=True)
            auth_file = profile / "data/opencode/auth.json"
            auth_file.parent.mkdir(parents=True)
            shutil.copyfile(self._auth, auth_file)

    async def _agent(self, profile: Path, workspace: Path, inputs: Path, *, edit: bool, prompt: str) -> str:
        binary = shutil.which("opencode")
        if binary is None:
            raise AttemptFailure("setup", "OpenCode must be installed on the daemon PATH", retryable=True)
        environment = _agent_environment(edit)
        if self._config is not None:
            environment["OPENCODE_CONFIG"] = str(Path("/profile") / _PROFILE_CONFIG)
        sandbox = [
            "bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--new-session", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind-try", "/etc/ssl", "/etc/ssl", "--ro-bind-try", "/etc/ca-certificates", "/etc/ca-certificates",
            "--ro-bind-try", "/etc/resolv.conf", "/etc/resolv.conf", "--ro-bind-try", "/etc/hosts", "/etc/hosts",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", str(profile), "/profile",
            "--ro-bind", str(inputs), "/input",
            "--bind" if edit else "--ro-bind", str(workspace), "/workspace",
            "--tmpfs", "/workspace/.git",
            "--ro-bind", str(Path(binary).resolve()), "/opencode",
            "--chdir", "/workspace",
        ]
        if (workspace / ".env").is_file() and not (workspace / ".env").is_symlink():
            sandbox.extend(("--ro-bind", "/dev/null", "/workspace/.env"))
        for key, value in environment.items():
            sandbox.extend(("--setenv", key, value))
        code, out, err = await _process(
            *sandbox, "--", "/opencode", "run", "--pure", "--format", "json",
            "--model", self._coding_model if edit else self._review_model, "--", prompt, timeout=AGENT_TIMEOUT_S,
        )
        texts: list[str] = []
        provider_error = None
        cut_short = False  # the last model step stopped at its output token limit
        for line in out.splitlines():
            try:
                event = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "error":
                error = event.get("error") or {}
                provider_error = error.get("name") or "unknown provider error"
            if event.get("type") == "text":
                texts.append(event.get("part", {}).get("text", ""))
            if event.get("type") == "step_finish":
                cut_short = event.get("part", {}).get("reason") == "length"
        response = "\n".join(texts).strip()
        if code or provider_error or cut_short or not response:
            diagnostic = err.decode("utf-8", "replace").splitlines()
            if diagnostic and diagnostic[0].startswith("bwrap:"):
                raise AttemptFailure("setup", diagnostic[0][:300], retryable=True)
            if provider_error:
                reason = provider_error
            elif cut_short:
                reason = "the model reached its output token limit before it finished"
            else:
                reason = f"exit status {code}, no completed response"
            raise AttemptFailure("agent", f"OpenCode session failed ({reason})", retryable=True)
        return response


    # -- implementation, review and checks ---------------------------------------

    def _implement_prompt(self, correction: str) -> str:
        return (
            "Implement the scoped change in /input/plan.md and /input/spec.md in this checkout. "
            "First read both files and /input/instructions.md. Use your built-in file tools. "
            "Keep the change focused, preserve existing tests, and leave Git and test execution to Work4Me. "
            "To add a dependency, edit package.json only: Work4Me regenerates package-lock.json from it, so do "
            "not edit package-lock.json, and never change the version of a dependency the project already has. "
            + correction + "Finish with a short summary of the files you changed."
        )

    def _review_prompt(self, claim: Claim, findings: list[dict[str, str]], first: bool) -> str:
        unit, integration = (" ".join(claim.inputs[suite]) for suite in ("unit", "integration"))
        prompt = (
            "Review the actual staged change in /input/changes.diff against /input/plan.md "
            "and /input/spec.md. Read the checkout for context as needed. "
        )
        if unresolved := _open(findings):
            ids = ", ".join(finding["id"] for finding in unresolved)
            prompt += (
                f"The previous review in /input/review.md left these blocking findings open: {ids}. Check each one "
                "in the code first, and begin your answer with one line for each: its ID, a colon, and exactly "
                "FIXED or NOT FIXED, such as F1: FIXED. Do not report them again as new findings. "
            )
        if not first:
            prompt += (
                "/input/latest.diff holds only what changed since the previous review in /input/review.md. Look for "
                "new problems mainly there, and do not repeat earlier notes. "
            )
        return prompt + (
            "Identify correctness issues "
            "and explain requirement coverage. Check for removed, disabled or weakened tests and no-op "
            "replacements of required scripts. Review only concrete mismatches or regressions. "
            "Report each new problem on one line of its own. Start the line with BLOCKING [data loss]: or "
            "BLOCKING [AC-n]: only if the change loses data, or breaks that acceptance criterion in normal use. "
            "Start it with NOTE: for everything else, including a bug that was there before the change. "
            + _scope_note(claim.spec_md) +
            f"After your approval, Work4Me regenerates package-lock.json from package.json and runs "
            f"`{unit}` and `{integration}` itself, so do not judge the lock file or whether those commands "
            "pass. Before the verdict, write one line that starts with COVERED: and lists the acceptance "
            "criterion IDs from the specification (such as AC-1, AC-2) that the staged change implements, "
            "or COVERED: none. Reject the change if a blocking finding is open or if any acceptance criterion in "
            "the specification is not implemented, and name each missing one. Do not reject it for notes. "
            "Use plain text for the verdict, with a final line of "
            "exactly VERDICT: APPROVED or VERDICT: REJECTED."
        )

    async def _session(self, ctx: AttemptContext, root: Path, commit: str, name: str) -> _Session:
        """An isolated checkout of `commit` with the job's inputs and an OpenCode profile."""
        claim = ctx.claim
        workspace = root / name
        local = await _checkout(claim, commit, workspace)
        for directory, subdirectories, files in os.walk(workspace, followlinks=False):
            if Path(directory) == workspace:
                subdirectories.remove(".git")
            if any((Path(directory) / entry).is_symlink() for entry in (*subdirectories, *files)):
                raise AttemptFailure("setup", "The OpenCode pilot requires a checkout without symbolic links",
                                     retryable=False)
        inputs = root / "inputs"
        if not inputs.exists():
            inputs.mkdir()
            (inputs / "plan.md").write_text(claim.plan_md, encoding="utf-8")
            (inputs / "spec.md").write_text(claim.spec_md, encoding="utf-8")
            (inputs / "instructions.md").write_text(claim.prompt or "", encoding="utf-8")
        profile = root / "profile"
        if not profile.exists():
            self._prepare_profile(profile)
        return _Session(local, workspace, inputs, profile)

    async def _review_loop(self, ctx: AttemptContext, root: Path) -> str:
        """Implement and review until every acceptance criterion is covered and no blocking finding is open.

        Every round is saved in the repository until the job is delivered. A retry continues from
        the job's last saved round, and a job submitted with `resumeReview` from any job's.

        Publishes the reviewed commit on the job's branch and returns it. No check runs
        here: testing starts only after the review has passed.
        """
        claim = ctx.claim
        start = claim.base_commit
        review = ""
        findings: list[dict[str, str]] = []
        notes: list[str] = []
        saved = await load_round(claim)
        if saved and (claim.inputs.get("resumeReview") or (claim.attempt > 1 and saved[1]["jobId"] == claim.job_id)):
            start, record = saved
            review, findings, notes = record["review"], record["findings"], record["notes"]
            ctx.progress("prepare", f"Continuing from the code and review {record['jobId']} saved at {start}")
        else:
            ctx.progress("prepare", "Opening an isolated checkout at the submitted commit")
        session = await self._session(ctx, root, start, "implementation")
        if review:
            (session.inputs / "review.md").write_text(review, encoding="utf-8")
        if checkpoint_index(claim.resume_checkpoint) < checkpoint_index("plan_recorded"):
            ctx.checkpoint("plan", "plan_recorded", "Prepared the submitted plan and specification")
        review_file = self._state_dir / f"{claim.job_id}-attempt-{claim.attempt}-review.md"
        uses_criteria = bool(required_criteria(claim.spec_md))
        history: list[dict[str, object]] = []
        for review_round in range(1, REVIEW_ROUNDS + 1):
            round_file = self._state_dir / f"{claim.job_id}-attempt-{claim.attempt}-review-round-{review_round}.md"
            ctx.progress("implement", f"Implementation turn {review_round} with {self._coding_model}")
            correction = ("The checkout already holds edits for this change. Read /input/review.md and address the "
                          "concrete findings in them, open blocking findings first. Leave its notes alone. "
                          ) if review else ""
            await self._agent(session.profile, session.workspace, session.inputs, edit=True,
                              prompt=self._implement_prompt(correction))
            await delivery_git(session.location, session.worktree, "add", "-A", "--", ":/")
            diff = await self._staged_diff(session.location, session.worktree, claim.base_commit)
            if not diff:
                raise AttemptFailure("agent", "OpenCode finished without a source change", retryable=True, stage="implement")
            (session.inputs / "changes.diff").write_text(diff, encoding="utf-8", errors="surrogateescape")
            if review_round > 1:
                latest = await self._staged_diff(session.location, session.worktree, tree)
                (session.inputs / "latest.diff").write_text(latest, encoding="utf-8", errors="surrogateescape")
            ctx.progress("integrate", f"Checking acceptance criteria: review round {review_round} of {REVIEW_ROUNDS} "
                                      f"with {self._review_model}")
            review = await self._agent(
                session.profile, session.workspace, session.inputs, edit=False,
                prompt=self._review_prompt(claim, findings, review_round == 1),
            )
            verdict = "approved" if review.strip().splitlines()[-1].strip() == "VERDICT: APPROVED" else "rejected"
            missing = uncovered_criteria(claim.spec_md, review)
            # Work4Me, not the reviewer's verdict, decides the AC check: it passes when the review
            # names every acceptance criterion in the specification as covered. A specification
            # without AC IDs falls back to the verdict. An open blocking finding fails either one.
            accepted = not missing if uses_criteria else verdict == "approved"
            covered = [c for c in covered_criteria(review) if c not in obsolete_criteria(claim.spec_md)]
            findings, new_notes = track_findings(claim.spec_md, review, findings)
            notes = list(dict.fromkeys([*notes, *new_notes]))
            unresolved = _open(findings)
            approved = accepted and not unresolved
            history.append({"round": review_round, "passed": approved, "reviewerVerdict": verdict,
                            "covered": covered, "missing": missing if uses_criteria else [],
                            "findings": findings, "notes": new_notes, "reviewFile": str(round_file)})
            outcome = "passed" if approved else "failed"
            still_open = f"; open findings {', '.join(f['id'] for f in unresolved)}" if unresolved else ""
            if uses_criteria:
                ctx.progress("integrate", f"AC check round {review_round} of {REVIEW_ROUNDS} {outcome}: "
                                          f"covered {', '.join(covered) or 'none'}; "
                                          f"missing {', '.join(missing) or 'none'}; reviewer verdict {verdict}{still_open}")
            else:
                ctx.progress("integrate", f"Review round {review_round} of {REVIEW_ROUNDS} {outcome}: "
                                          f"reviewer verdict {verdict} (the specification names no active AC IDs)"
                                          f"{still_open}")
            if missing and verdict == "approved":
                review = (f"{review}\n\nWork4Me: this approval leaves {', '.join(missing)} uncovered. "
                          "Implement every acceptance criterion in /input/spec.md.\nVERDICT: REJECTED")
            elif approved and verdict == "rejected":
                review = (f"{review}\n\nWork4Me: the review covers every acceptance criterion, so the AC check "
                          "passed. Its other findings above are kept for a person to read.")
            if findings:
                review += "\n\n## Blocking findings\n\n" + "\n".join(
                    f"- {f['id']} ({f['status']}): {f['text']}" for f in findings)
            if notes:
                review += "\n\n## Notes that do not block\n\n" + "\n".join(f"- {note}" for note in notes)
            (session.inputs / "review.md").write_text(review, encoding="utf-8")
            round_file.write_text(review, encoding="utf-8")
            review_file.write_text(review, encoding="utf-8")
            tree = (await delivery_git(session.location, session.worktree, "write-tree")).strip()
            await save_round(claim, session.local, tree, {
                "jobId": claim.job_id, "review": review, "findings": findings, "notes": notes,
            })
            if approved:
                break
        else:
            lead = review_excerpt("; ".join(f"{f['id']} {f['text']}" for f in unresolved) or review)
            if accepted:
                message = f"Review failed after {REVIEW_ROUNDS} rounds: blocking findings are still open"
            elif uses_criteria:
                message = (f"AC check failed after {REVIEW_ROUNDS} review rounds: {', '.join(missing)} not covered "
                           f"(covered: {', '.join(covered) or 'none'})")
            else:
                message = (f"Review rejected the candidate after {REVIEW_ROUNDS} rounds "
                           "(the specification names no active AC IDs, so the reviewer's verdict decides)")
            if lead:
                message += f". Reviewer: {lead.rstrip('.')}"
            message += f". Full review: {review_file}"
            raise AttemptFailure("review", message, retryable=True, details={
                "check": ("blocking_findings" if accepted else
                          "acceptance_criteria" if uses_criteria else "review_verdict"),
                "rounds": REVIEW_ROUNDS,
                "missingCriteria": missing if uses_criteria else [],
                "coveredCriteria": covered,
                "reviewerVerdict": verdict,
                "findings": lead,
                "openFindings": unresolved,
                "notes": notes,
                "reviewFile": str(review_file),
                "roundHistory": history,
            })
        (self._state_dir / f"{claim.job_id}-coverage.json").write_text(
            json.dumps({"covered": covered, "verdict": verdict}), encoding="utf-8"
        )
        reviewed = await commit_candidate(session.local, index=Path(session.local.repository) / "index",
                                          title="Work4Me reviewed implementation", review=review[:12000])
        await delivery_git(f"--git-dir={claim.repository}", "fetch", "--quiet", "--no-tags",
                           "--no-write-fetch-head", session.local.repository, reviewed)
        await publish_candidate(claim, reviewed)
        ctx.record_reviewed_commit(reviewed)
        return reviewed

    async def _test_loop(
        self, ctx: AttemptContext, root: Path, reviewed: str, suites: SuiteExecutor,
        checkpoint: Callable[[str, str, str], None],
    ) -> tuple[str, SuiteRun]:
        claim = ctx.claim
        candidate = ctx.git_candidate() or reviewed
        ctx.progress("test", f"Opening candidate {candidate} for the checks")
        session = await self._session(ctx, root, candidate, "testing")
        review = await delivery_git(session.location, "show", f"{reviewed}:{DOCUMENT_PATHS[1]}")
        (session.inputs / "review.md").write_text(review, encoding="utf-8")
        checks_file = self._state_dir / f"{claim.job_id}-attempt-{claim.attempt}-checks.md"
        history_file = self._state_dir / f"{claim.job_id}-check-history.md"
        base = await asyncio.gather(*(
            self._blob_digest(session.location, f"{claim.base_commit}:{name}")
            for name in ("package.json", "package-lock.json")
        ))
        checks = _Checks(self, ctx, root, session.workspace, session.location, session.worktree,
                         synced=(base[0], base[1]), suites=suites)
        round_no = ctx.repair_rounds_used()
        label = "on the starting candidate"
        first_suite = None
        previous_failure = None
        unchanged = 0
        while True:
            passed, report, suite = await checks.run(label, first_suite)
            candidate = await self._save_test_tree(ctx, session, reviewed, candidate, round_no)
            kind = "checks"
            if passed:
                if suites.profile.policy:
                    await require_preserved_checks(session.location, claim.base_commit, candidate, claim.inputs)
                kind, extra, suite, verified = await self._verify_candidate(
                    ctx, root, session, reviewed, candidate, suites, checkpoint,
                )
                report += extra
            checks_file.write_text(report, encoding="utf-8")
            with history_file.open("a", encoding="utf-8") as stream:
                stream.write(f"\n## Attempt {claim.attempt}, candidate {candidate}, repairs used {round_no}\n\n{report}")
            if kind is None:
                assert verified is not None
                return candidate, verified

            findings = re.split(r"(?m)^## ", report)
            failed_sections = sorted(section for section in findings[1:]
                                     if re.search(r"\b(failed|rejected|required)\b", section.partition("\n")[0]))
            if suites.profile.policy:
                # Use stable assertion IDs across fresh stacks.
                failed_sections = [_stable_failure(section) for section in failed_sections]
            failure = (kind, candidate, failed_sections)
            unchanged = unchanged + 1 if failure == previous_failure else 0
            reserved = None if unchanged >= 2 else ctx.dispatch_repair(CHECK_FIX_ROUNDS)
            if reserved is None:
                reason = ("Repair stalled after two turns with the same candidate and failure" if unchanged >= 2
                          else f"Testing still failed after {CHECK_FIX_ROUNDS} code repair turns")
                raise AttemptFailure(
                    kind, f"{reason}. The reviewed change is on {claim.result_branch}. See {checks_file.name}",
                    retryable=False, stage="test",
                    details={"candidate": candidate, "suite": suite, "checksFile": str(checks_file),
                             "historyFile": str(history_file)},
                )
            round_no = reserved
            previous_failure = failure
            (session.inputs / "checks.md").write_text(report, encoding="utf-8")
            with history_file.open("rb") as stream:
                stream.seek(max(0, history_file.stat().st_size - 4 * OUTPUT_LIMIT))
                (session.inputs / "check-history.md").write_bytes(stream.read())
            repair_diff = await delivery_git(session.location, "diff", "--no-ext-diff", "--no-textconv",
                                             reviewed, candidate)
            (session.inputs / "repair.diff").write_text(repair_diff, encoding="utf-8", errors="surrogateescape")
            ctx.progress("test", f"Check-fix turn {round_no} of {CHECK_FIX_ROUNDS} with {self._coding_model}")
            await self._agent(
                session.profile, session.workspace, session.inputs, edit=True,
                prompt=self._implement_prompt(
                    "The review already approved the original implementation. Read /input/checks.md, "
                    "/input/check-history.md and /input/repair.diff. Fix the evidenced failure, preserve every "
                    "acceptance criterion, and do not weaken or delete checks. "
                ),
            )
            await delivery_git(session.location, session.worktree, "add", "-A", "--", ":/")
            # The submitted documents and original review belong to the service.
            await delivery_git(session.location, session.worktree, "restore", f"--source={reviewed}",
                               "--staged", "--worktree", "--", *DOCUMENT_PATHS)
            before = candidate
            candidate = await self._save_test_tree(ctx, session, reviewed, candidate, round_no, repaired=True)
            delta = await delivery_git(session.location, "diff", "--no-ext-diff", "--no-textconv", before, candidate)
            with history_file.open("a", encoding="utf-8", errors="replace") as stream:
                stream.write(f"\n### Changes from repair turn {round_no}\n\n" + _fence(delta[-OUTPUT_LIMIT:]))
            first_suite = suite
            label = f"after check-fix turn {round_no}"

    async def _verify_candidate(
        self, ctx: AttemptContext, root: Path, session: _Session, reviewed: str, candidate: str,
        suites: SuiteExecutor, checkpoint: Callable[[str, str, str], None],
    ) -> tuple[str | None, str, str | None, SuiteRun | None]:
        repair = await delivery_git(
            session.location, session.worktree, "diff", "--cached", "--no-ext-diff", "--no-textconv",
            reviewed, "--", ":/", ":(exclude)package-lock.json",
        )
        if repair:
            full = await self._staged_diff(session.location, session.worktree, ctx.claim.base_commit)
            (session.inputs / "changes.diff").write_text(full, encoding="utf-8", errors="surrogateescape")
            (session.inputs / "repair.diff").write_text(repair, encoding="utf-8", errors="surrogateescape")
            ctx.progress("test", f"Reviewing repairs on {candidate}")
            review = await self._agent(
                session.profile, session.workspace, session.inputs, edit=False,
                prompt=(
                    "Review /input/repair.diff for regressions against /input/plan.md and /input/spec.md. "
                    "Use /input/changes.diff for the full diff and /input/review.md for the original review. "
                    "Check that every acceptance criterion is still covered and that no test was weakened or "
                    "disabled. " + _scope_note(ctx.claim.spec_md) +
                    "Report concrete problems and end with exactly VERDICT: APPROVED or VERDICT: REJECTED."
                ),
            )
            if review.splitlines()[-1].strip() != "VERDICT: APPROVED":
                return "repair_review", "\n## Repair review rejected the candidate\n\n" + _fence(review), None, None
        checkpoint("test", "candidate_committed", f"Checks passed on {candidate}")
        reports = []
        previous = None
        for _ in range(2):
            try:
                with TemporaryDirectory(prefix="final-", dir=root) as final_root:
                    run = SuiteRun("final", candidate)
                    await self._test(ctx, Path(final_root), run, suites)
                require_final_receipts(ctx, run, candidate, suites.profile)
            except AttemptFailure as failure:
                if failure.kind != "test":
                    raise
                details = failure.details or {}
                suite = details["suite"]
                command = " ".join(details["command"])
                code = details["exitCode"]
                reports.append(f"\n## Final {suite}: `{command}` failed (exit {code})\n\n"
                               + _fence(details["output"]))
                signature = (suite, code, details.get("failureId") or details["output"])
                if previous == signature:
                    return "test", "".join(reports), suite, None
                if previous is not None:
                    raise AttemptFailure("test", "Final failures changed across clean runs", retryable=True,
                                         stage="test", details={"candidate": candidate, "reports": reports}) from None
                previous = signature
                ctx.progress("test", f"Confirming the final {suite} failure on {candidate}", suite=suite)
            else:
                reports.append(f"\nBoth final suites passed on {candidate}.\n")
                return None, "".join(reports), None, run
        raise AssertionError("final test confirmation ended without an outcome")

    @staticmethod
    async def _save_test_tree(
        ctx: AttemptContext, session: _Session, reviewed: str, candidate: str, round_no: int, *, repaired: bool = False,
    ) -> str:
        tree = (await delivery_git(session.location, session.worktree, "write-tree")).strip()
        current_tree = (await delivery_git(session.location, "rev-parse", f"{candidate}^{{tree}}")).strip()
        if candidate == reviewed or tree != current_tree:
            message = f"Work4Me test candidate for {ctx.job_id}\n\nPrepared after {round_no} check-fix turn(s).\n"
            candidate = (await delivery_git(session.location, "commit-tree", tree, "-p", reviewed,
                                            data=message.encode("utf-8"))).strip()
            ref = f"refs/work4me/candidates/{reviewed}/{candidate}"
            await delivery_git(f"--git-dir={ctx.claim.repository}", "fetch", "--quiet", "--no-tags",
                               "--no-write-fetch-head", session.local.repository, f"{candidate}:{ref}")
        ctx.save_test_candidate(candidate, repaired=repaired)
        return candidate

    @staticmethod
    async def _blob_digest(location: str, spec: str) -> str | None:
        try:
            content = await delivery_git(location, "show", spec)
        except GitDeliveryError:
            return None
        return hashlib.sha256(os.fsencode(content)).hexdigest()

    @staticmethod
    async def _staged_diff(location: str, worktree: str, base: str | None = None) -> str:
        return await delivery_git(
            location, worktree, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary",
            *([base] if base is not None else []),
            "--", ":/", *(f":(exclude){path}" for path in DOCUMENT_PATHS),
        )

    # -- containers --------------------------------------------------------------

    async def _docker(
        self, workspace: Path, image: str, network: str, *command: str, environment: Path | None = None,
    ) -> tuple[int, str]:
        """Run `command` in a locked-down container. Returns its exit status and the end of its output."""
        name = f"work4me-{uuid4().hex}"
        args = [
            "docker", "run", "--rm", "--name", name, "--init", "--pull", "never",
            "--network", network, "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "256", "--memory", "2g",
            "--user", f"{os.getuid()}:{os.getgid()}", "--tmpfs", "/tmp:rw,nosuid,size=512m",
            "--env", "HOME=/tmp", "--mount", f"type=bind,src={workspace},dst=/workspace",
            "--workdir", "/workspace",
        ]
        if environment is not None:
            args.extend(("--env-file", str(environment)))
        # A fixed container-side watchdog also bounds execution after daemon death.
        try:
            code, out, err = await _process(*args, "--entrypoint", "/usr/bin/timeout", image,
                                            "-k", "5", "230", *command, timeout=245)
        except (asyncio.CancelledError, ProcessTimeout):
            try:
                await _process("docker", "rm", "-f", name, timeout=10)
            except (OSError, ProcessTimeout):
                pass
            raise
        output = (out + b"\n" + err).decode("utf-8", "replace").strip()
        return code, output[-OUTPUT_LIMIT:]

    async def _image_id(self) -> str:
        async def inspect():
            return await _process("docker", "image", "inspect", "--format", "{{.Id}}",
                                  "--", self._image, timeout=15)

        def failure(action: str, err: bytes) -> AttemptFailure:
            detail = err.decode("utf-8", "replace").strip()[-500:] or "no Docker diagnostic"
            return AttemptFailure("setup", f"Cannot {action} Node image {self._image}: {detail}",
                                  retryable=True)

        code, image_id, err = await inspect()
        # Never send private/local image names to a registry automatically.
        if code and self._image == DEFAULT_NODE_IMAGE and b"no such image" in err.lower():
            code, _, err = await _process("docker", "pull", self._image, timeout=300)
            if code:
                raise failure("pull", err)
            code, image_id, err = await inspect()
        if code or not image_id.strip():
            raise failure("inspect", err)
        return image_id.decode().strip()

    async def _install(self, dependencies: Path, image: str) -> tuple[int, str]:
        """`npm ci` from the package files in `dependencies`. Always leaves a node_modules folder on success."""
        command = ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund")
        code, output = await self._docker(dependencies, image, "bridge", *command)
        # Locks generated with the legacy resolver can require the same flag at install time.
        if code == 1 and re.search(r"npm (?:error|ERR!) code ERESOLVE\b", output):
            code, output = await self._docker(dependencies, image, "bridge", *command, "--legacy-peer-deps")
        if not code:
            # npm creates no node_modules for a project without dependencies.
            (dependencies / "node_modules").mkdir(exist_ok=True)
        return code, output

    # -- final tests ---------------------------------------------------------------

    def _test_environment(self, ref: str, root: Path) -> Path:
        source = self._test_env_dir / f"{ref}.env"
        try:
            values = parse_env_file(source.read_text(encoding="utf-8"), str(source))
        except (OSError, UnicodeError):
            raise AttemptFailure(
                "setup", f"Cannot read test environment {ref} at {source}", retryable=True, stage="test",
                details={"testEnvRef": ref},
            ) from None
        except ConfigError as exc:
            raise AttemptFailure("setup", str(exc), retryable=True, stage="test",
                                 details={"testEnvRef": ref}) from None
        missing = sorted(key for key, value in values.items() if not value)
        if missing:
            raise AttemptFailure(
                "setup", f"Test environment {ref} needs values for {', '.join(missing)}", retryable=True,
                stage="test", details={"testEnvRef": ref, "missingVariables": missing},
            )
        # Keep a single copy for both suites and all their reruns in this attempt.
        # Docker receives a file path. The file lives outside every mounted workspace.
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, prefix="test-env-", delete=False) as stream:
            stream.writelines(f"{key}={value}\n" for key, value in values.items())
            return Path(stream.name)

    async def _test(
        self, ctx: AttemptContext, root: Path, run: SuiteRun, suites: SuiteExecutor,
    ) -> None:
        claim = ctx.claim
        candidate = run.revision
        image = suites.profile.image
        ctx.progress("test", f"Using Node test image {image}")
        checkout = root / "unit"
        await _checkout(claim, candidate, checkout)
        dependencies = root / "dependencies"
        dependencies.mkdir()
        for name in ("package.json", "package-lock.json"):
            path = checkout / name
            if path.is_symlink() or not path.is_file():
                raise AttemptFailure("setup", f"node-npm requires a regular {name}", retryable=True)
            shutil.copyfile(path, dependencies / name)
        ctx.progress("test", "Installing locked Node dependencies in a separate container")
        code, output = await self._install(dependencies, image)
        if code:
            raise AttemptFailure("setup", "npm ci failed in the dependency container", retryable=True, stage="test",
                                 details={"command": "npm ci", "exitCode": code, "output": output})
        for suite in SUITES:
            if suite == "integration":
                checkout = root / suite
                await _checkout(claim, candidate, checkout)
            ctx.progress("test", f"Running {suite} command on {candidate}", suite=suite)
            receipt = await suites.execute(run, suite, checkout, dependencies)
            code, output = receipt.exit_code, receipt.output
            if code:
                kind = "setup" if code in _CONTAINER_FAILURES else "test"
                raise AttemptFailure(kind, f"{suite} command exited with status {code}", retryable=True, stage="test",
                                     details={"suite": suite, "command": list(receipt.command),
                                              "exitCode": code, "output": output, "failureId": receipt.failure_id})
            ctx.progress("test", f"{suite} command passed on {candidate}", suite=suite)

    def _review_record(self, claim: Claim) -> tuple[list[str] | None, str | None]:
        """(AC IDs the passing review named, the reviewer's own verdict), or Nones when no record survives."""
        try:
            value = json.loads((self._state_dir / f"{claim.job_id}-coverage.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        if isinstance(value, list):  # written before the verdict was recorded
            value = {"covered": value, "verdict": "approved"}
        covered = value.get("covered") if isinstance(value, dict) else None
        verdict = value.get("verdict") if isinstance(value, dict) else None
        if not (isinstance(covered, list) and all(isinstance(v, str) for v in covered)):
            covered = None
        return covered, verdict if verdict in ("approved", "rejected") else None

    def _review_file(self, claim: Claim) -> str | None:
        prefix = f"{claim.job_id}-attempt-"
        suffix = "-review.md"
        reports = []
        for path in self._state_dir.glob(f"{prefix}*{suffix}"):
            attempt = path.name.removeprefix(prefix).removesuffix(suffix)
            if attempt.isascii() and attempt.isdigit():
                reports.append((int(attempt), path))
        return str(max(reports)[1]) if reports else None

    async def _stack_executor(self, ctx: AttemptContext, root: Path, plan: Plan) -> StackExecutor:
        docker = Docker()
        for token, (engine, roles) in ctx.pending_stack_records().items():
            try:
                await cleanup(docker, token, engine, roles)
            except StackError as exc:
                raise AttemptFailure("cleanup", str(exc), retryable=True, stage="test") from exc
            ctx.finish_stack(token)
        try:
            images = await StackImages.for_plan(docker, plan)
        except StackError as exc:
            raise AttemptFailure("setup", str(exc), retryable=True, stage="test") from exc
        plan, verifier = await self._verifiers.prepare(plan, root / "verifier", images.node, self._install)
        return StackExecutor(ctx, images, docker, self._docker, plan, verifier)

    async def run(self, ctx: AttemptContext) -> None:
        profile = ctx.claim.inputs["testProfile"]
        ref = ctx.claim.inputs.get("testEnvRef")
        plan = ctx.plan or self._verifiers.legacy_plan(profile, self._image)
        if plan is not None:
            if self._test_bypass or ref is not None:
                raise AttemptFailure("setup", "Stack profiles require testing and their own environment",
                                     retryable=False)
        elif profile != "node-npm":
            raise AttemptFailure("setup", "OpenCode pilot requires testProfile node-npm", retryable=False)
        if ref is not None and self._test_bypass:
            raise AttemptFailure("setup", "testEnvRef requires WORK4ME_OPENCODE_TESTS=true", retryable=True)
        claim = ctx.claim
        reached = checkpoint_index(claim.resume_checkpoint)

        def checkpoint(stage: str, name: str, message: str) -> None:
            nonlocal reached
            if reached < checkpoint_index(name):
                ctx.checkpoint(stage, name, message)
                reached = checkpoint_index(name)

        try:
            with TemporaryDirectory(prefix="work4me-opencode-") as directory:
                root = Path(directory)
                if not self._test_bypass and plan is None:
                    node_image = await self._image_id()
                # 1. Implement and check acceptance criteria. 2. Commit the reviewed change to the branch.
                reviewed = ctx.reviewed_commit()
                if reviewed is None:
                    reviewed = await self._review_loop(ctx, root)
                checkpoint("integrate", "feature_integrated",
                           f"Published the reviewed change to {claim.result_branch} at {reviewed}")
                # 3. Test: Work4Me's checks with check-fix turns, then the final tests in fresh checkouts.
                if self._test_bypass:
                    candidate = reviewed
                    checkpoint("test", "candidate_committed", f"Testing bypassed: candidate is the reviewed {reviewed}")
                    checkpoint("test", "tests_passed", f"Testing bypassed by configuration: no command ran on {reviewed}")
                    result = "bypassed"
                else:
                    suites: SuiteExecutor
                    if plan is not None:
                        suites = await self._stack_executor(ctx, root, plan)
                    else:
                        environment = self._test_environment(ref, root) if ref is not None else None
                        suites = OfflineNodeExecutor(ctx, node_image, environment, self._docker)
                    candidate, verified = await self._test_loop(ctx, root, reviewed, suites, checkpoint)
                    checkpoint("test", "tests_passed", f"Both commands passed on {candidate}")
                    result = "passed"
                # 4. Commit the tested change on top of the reviewed one.
                ctx.progress("deliver", f"Publishing the result on the branch (tests {result})")
                unit, integration = (" ".join(claim.inputs[suite]) for suite in ("unit", "integration"))
                evidence = {}
                if not self._test_bypass:
                    require_final_receipts(ctx, verified, candidate, suites.profile)
                    evidence = {"testExecutionId": verified.execution_id, "profileDigest": suites.profile.digest,
                                "testProfile": suites.profile.name}
                    if suites.profile.policy:
                        evidence["verificationMode"] = suites.profile.policy.plan.verification.mode
                tested = await publish_tested(
                    claim, reviewed, candidate,
                    f"Work4Me tests {result} for {claim.job_id}\n\nunit: {unit} ({result})\n"
                    f"integration: {integration} ({result})\n",
                )
                covered, verdict = self._review_record(claim)
                ctx.complete({
                    **evidence,
                    "branch": claim.result_branch,
                    "commit": tested,
                    "reviewedCommit": reviewed,
                    "testedCommit": tested,
                    "documents": list(DOCUMENT_PATHS),
                    "unit": result,
                    "integration": result,
                    "gitDelivered": True,
                    "fixture": False,
                    "acCoverage": covered,
                    "reviewVerdict": verdict,
                    "reviewFile": self._review_file(claim),
                }, f"Published {'reviewed (tests bypassed)' if self._test_bypass else 'tested'} commit {tested} "
                   f"on {claim.result_branch}")
                await delete_round(claim)
        except GitDeliveryError as exc:
            raise AttemptFailure("git", str(exc), retryable=True) from exc
        except (OSError, ProcessTimeout) as exc:
            raise AttemptFailure("setup", str(exc), retryable=True) from exc


def _stable_failure(section: str) -> str:
    identity = re.search(r"(?m)^Failure ID: (assertion:[^\n]+)$", section)
    return section.partition("\n")[0] + identity.group(1) if identity else section


def _digest(path: Path) -> str | None:
    """The SHA-256 of a regular file, or None when it is missing."""
    if path.is_symlink() or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fence(text: str) -> str:
    return f"~~~~text\n{text.replace('~~~~', '~ ~ ~ ~')}\n~~~~\n" if text else "(no output)\n"


class _Checks:
    """Work4Me's checks on the implementer's staged change, run after every implementation turn.

    It regenerates package-lock.json when package.json or the lock file changed,
    installs the locked dependencies, and runs the job's unit and integration
    commands the same way the final tests do.
    """

    def __init__(self, executor: OpenCodeExecutor, ctx: AttemptContext, root: Path, workspace: Path,
                 location: str, worktree: str, synced: tuple[str | None, str | None], suites: SuiteExecutor) -> None:
        self._executor = executor
        self._ctx = ctx
        self._root = root
        self._workspace = workspace
        self._location = location
        self._worktree = worktree
        self._image = suites.profile.image
        self._suites = suites
        # The package files the lock file is known to match: the submitted ones, then each regenerated pair.
        self._synced = synced
        self._runs = 0

    def _package_digests(self) -> tuple[str | None, str | None]:
        return _digest(self._workspace / "package.json"), _digest(self._workspace / "package-lock.json")

    async def _export(self, name: str) -> Path:
        """A fresh copy of the staged tree, without Git metadata."""
        directory = self._root / name
        if directory.exists():
            await asyncio.to_thread(shutil.rmtree, directory)
        directory.mkdir()
        await delivery_git(self._location, self._worktree, "checkout-index", "--all", "--force",
                           f"--prefix={directory}/")
        return directory

    async def run(
        self, label: str, first_suite: str | None, *, force_lock: bool = False,
    ) -> tuple[bool, str, str | None]:
        """Return whether checks passed, their Markdown report, and the first failing suite."""
        executor = self._executor
        ctx = self._ctx
        claim = ctx.claim
        self._runs += 1
        sections = [f"# Work4Me checks {label}\n",
                    f"Work4Me ran these on the staged change in a clean {executor._image} container, the same "
                    "way its final tests run.\n"]
        regenerate = force_lock or self._package_digests() != self._synced
        if regenerate:
            ctx.progress("test", f"Regenerating package-lock.json from package.json {label}")
            install = ("npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund")
            note = "regenerated from package.json"
            lock_dir = await self._export(f"lock-{self._runs}")
            code, output = await executor._docker(lock_dir, self._image, "bridge", *install)
            _check_infrastructure("lockfile regeneration", code, output, npm=True)
            if code:
                # npm's peer resolver can fail (or crash) on a valid package.json. Its legacy resolver
                # ignores peer ranges, as npm 6 did.
                lock_dir = await self._export(f"lock-{self._runs}")
                code, legacy_output = await executor._docker(lock_dir, self._image, "bridge", *install,
                                                             "--legacy-peer-deps")
                _check_infrastructure("lockfile regeneration", code, legacy_output, npm=True)
                output = f"{output}\n\nWith --legacy-peer-deps:\n{legacy_output}"
                note = ("regenerated from package.json with --legacy-peer-deps, because npm could not resolve "
                        "peer dependencies without it")
            regenerated = lock_dir / "package-lock.json"
            if code or not regenerated.is_file() or regenerated.is_symlink():
                sections.append(f"## package-lock.json: regenerating it from package.json failed (exit {code})\n\n"
                                + _fence(output) + "\nFix package.json so npm can resolve every dependency, "
                                "without changing the versions of dependencies the project already had.\n")
                return False, "\n".join(sections), None
            shutil.copyfile(regenerated, self._workspace / "package-lock.json")
            await delivery_git(self._location, self._worktree, "add", "-A", "--", ":/")
            self._synced = self._package_digests()
            sections.append(f"## package-lock.json: {note}\n")
        package, lock = self._synced
        if package is None or lock is None:
            sections.append("## package.json and package-lock.json are required\n\n"
                            "Keep a regular package.json at the project root.\n")
            return False, "\n".join(sections), None
        dependencies = self._root / f"dependencies-{package[:12]}-{lock[:12]}"
        if not (dependencies / "node_modules").is_dir():
            ctx.progress("test", f"Installing locked dependencies for the checks {label}")
            if dependencies.exists():
                await asyncio.to_thread(shutil.rmtree, dependencies)
            dependencies.mkdir()
            for name in ("package.json", "package-lock.json"):
                shutil.copyfile(self._workspace / name, dependencies / name)
            code, output = await executor._install(dependencies, self._image)
            _check_infrastructure("npm ci", code, output, npm=True)
            if code:
                await asyncio.to_thread(shutil.rmtree, dependencies)
                # Even the pinned base can contain an out-of-date lockfile. Try once
                # without spending a repair turn or asking the agent to edit the lock.
                if not regenerate and "in sync" in output and "package-lock.json" in output:
                    return await self.run(label, first_suite, force_lock=True)
                sections.append(f"## npm ci failed (exit {code})\n\n" + _fence(output))
                return False, "\n".join(sections), None
        failed_suite = None
        tree = (await delivery_git(self._location, self._worktree, "write-tree")).strip()
        run = SuiteRun("staged", tree)
        for suite in reversed(SUITES) if first_suite == "integration" else SUITES:
            command = claim.inputs[suite]
            checkout = await self._export(f"check-{suite}")
            ctx.progress("test", f"Checking {label}: {suite} command {' '.join(command)}", suite=suite)
            receipt = await self._suites.execute(run, suite, checkout, dependencies)
            code, output = receipt.exit_code, receipt.output
            await asyncio.to_thread(shutil.rmtree, checkout)
            _check_infrastructure(suite, code, output)
            if code:
                failed_suite = failed_suite or suite
                sections.append(f"## {suite}: `{' '.join(command)}` failed (exit {code})\n\n" + _fence(output))
            else:
                sections.append(f"## {suite}: `{' '.join(command)}` passed\n")
        ctx.progress("test", f"Checks {label} {'failed' if failed_suite else 'passed'}")
        return failed_suite is None, "\n".join(sections), failed_suite


def _check_infrastructure(command: str, code: int, output: str, *, npm: bool = False) -> None:
    network_failure = npm and re.search(
        r"\bnpm (?:error|ERR!) code (?:EAI_AGAIN|ECONNREFUSED|ECONNRESET|ENETUNREACH|ENOTFOUND|ETIMEDOUT|E401|E403)\b",
        output,
    )
    if code and (code in _CONTAINER_FAILURES or network_failure):
        raise AttemptFailure("setup", f"{command} could not run (exit {code})", retryable=True, stage="test",
                             details={"command": command, "exitCode": code, "output": output})
