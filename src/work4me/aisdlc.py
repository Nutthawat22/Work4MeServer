"""`work4me ai-sdlc-acp`: Work4Me as AI-SDLC's external Code implementer.

AI-SDLC's ACP client (`acp_run`) drives this agent over stdio:

1. `initialize` and `session/new`.
2. `work4me/session/configure` with the Code worktree and its delivery rules.
3. One `session/prompt` whose text is AI-SDLC's approved request.
4. `work4me/job/status`, polled while the prompt runs and once after it.

The prompt submits one Work4Me job, follows it until it ends, then delivers the
tested commit into the worktree: in `commit` mode the worktree's branch moves to
one new commit; in `working_tree` mode the change is applied uncommitted. Work4Me
chooses its own checks (see `discover_checks`). `session/cancel`, SIGTERM, a
closed stdin and the configured deadline all cancel the job in the daemon.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import client
from .acp import INVALID_PARAMS, INVALID_RPC_REQUEST, RESOURCE_NOT_FOUND, AcpBridge, StdinLines, _Session
from .catalog import RESERVED, ROLE_NAME
from .errors import INTERNAL_ERROR, Work4MeError
from .model import DOCUMENT_PATHS, PROTOCOL_VERSION, utc_now

log = logging.getLogger(__name__)

CONFIGURE_METHOD = "work4me/session/configure"
STATUS_METHOD = "work4me/job/status"
#: The job ends, and the result is reported, at least this long before the deadline.
DEADLINE_MARGIN_S = 120
#: How long a cancel waits for the daemon to stop the job.
CANCEL_WAIT_S = 30.0
CHECKS_FILE = "work4me.json"
TEST_PROFILE = "node-npm"
TASK_ID = "T-001"
_DELIVERY_MODES = ("commit", "working_tree")
_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}")
_CRITERION = re.compile(r"\bAC-[0-9]{1,4}\b")
_BLOCK = re.compile(r"^--- begin `(?P<path>[^`]+)`[^\n]*---\n(?P<body>.*?)\n--- end `(?P=path)` ---$", re.M | re.S)
# The npm scripts Work4Me may run, in order of preference for each suite.
_UNIT_SCRIPTS = ("test:unit", "test", "typecheck", "lint", "build")
_INTEGRATION_SCRIPTS = ("test:integration", "build", "typecheck", "lint", "test")


class Refusal(Exception):
    """A request Work4Me cannot honour. The message is shown to a person as-is."""


# -- checks -------------------------------------------------------------------


@dataclass(frozen=True)
class Checks:
    unit: list[str]
    integration: list[str]
    source: str
    profile: str = TEST_PROFILE

    def to_dict(self) -> dict[str, Any]:
        return {"unit": self.unit, "integration": self.integration, "source": self.source, "testProfile": self.profile}


def _argv_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, str) and v for v in value)


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def discover_checks(project: Path, revision: str | None = None) -> Checks:
    """The unit and integration commands Work4Me runs for `project`.

    A root `work4me.json` with `unit` and `integration` argv arrays wins.
    Otherwise both come from `package.json` scripts: the first usable script in
    each preference list, preferring a different script for each suite.
    """
    if revision:
        listing = git(project, "ls-tree", revision, "--", "package.json", "package-lock.json", CHECKS_FILE)
        modes = {line.split("\t")[1]: line.split()[0] for line in listing.splitlines()}
    else:
        modes = {}

    def regular(name: str) -> bool:
        return modes.get(name) in ("100644", "100755") if revision else _regular(project / name)

    def read(name: str) -> str:
        if revision:
            return git(project, "show", f"{revision}:{name}")
        return (project / name).read_text(encoding="utf-8")

    for name in ("package.json", "package-lock.json"):
        if not regular(name):
            raise Refusal(f"Work4Me needs a regular {name} at the root of {project}")
    if CHECKS_FILE in modes or (not revision and os.path.lexists(project / CHECKS_FILE)):
        try:
            data = json.loads(read(CHECKS_FILE)) if regular(CHECKS_FILE) else None
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or not _argv_list(data.get("unit")) or not _argv_list(data.get("integration")):
            raise Refusal(f"{CHECKS_FILE} must be a JSON object with non-empty unit and integration string arrays")
        profile = data.get("testProfile", TEST_PROFILE)
        if (not isinstance(profile, str) or not ROLE_NAME.fullmatch(profile)
                or profile in RESERVED - {TEST_PROFILE, "node-postgres"}):
            raise Refusal(f"Unsupported testProfile in {CHECKS_FILE}")
        if data.get("testEnvRef") is not None:
            raise Refusal(f"{CHECKS_FILE} cannot select a daemon test environment")
        return Checks(list(data["unit"]), list(data["integration"]), CHECKS_FILE, profile)
    try:
        package = json.loads(read("package.json"))
    except (OSError, ValueError):
        raise Refusal("package.json is not valid JSON") from None
    scripts = package.get("scripts") if isinstance(package, dict) else None
    scripts = scripts if isinstance(scripts, dict) else {}

    def usable(name: str) -> bool:
        script = scripts.get(name)
        return isinstance(script, str) and bool(script.strip()) and "no test specified" not in script

    unit = next((name for name in _UNIT_SCRIPTS if usable(name)), None)
    if unit is None:
        raise Refusal(
            "Work4Me found no check to run: add a test, typecheck, lint or build script to package.json, "
            f"or a {CHECKS_FILE} with unit and integration commands"
        )
    integration = next((name for name in _INTEGRATION_SCRIPTS if usable(name) and name != unit), unit)

    def argv(name: str) -> list[str]:
        return ["npm", "test"] if name == "test" else ["npm", "run", name]

    return Checks(argv(unit), argv(integration), f"package.json scripts {unit} and {integration}")


# -- request text --------------------------------------------------------------


def split_request(text: str) -> tuple[str, str]:
    """(planMd, specMd) from AI-SDLC's request: its approved design and spec blocks, else the whole text."""
    blocks = {match["path"]: match["body"] for match in _BLOCK.finditer(text)}
    spec = blocks.get("requirement/spec.md")
    plan = blocks.get("design/plan.md") or blocks.get("design/design.md")
    return (plan if plan and plan.strip() else text), (spec if spec and spec.strip() else text)


_TITLE_PREFIX = re.compile(r"^(?:feature\s+specification|implementation\s+plan|specification|spec|plan)\s*:\s*", re.I)
#: Headings that name a template section, not the change.
_GENERIC_TITLES = frozenset({
    "", "scope", "overview", "summary", "feature", "feature specification", "implementation plan",
    "specification", "spec", "plan", "requirements", "design", "clarifications",
})


def task_title(spec: str, text: str) -> str:
    """A short name for the change: the first specific heading, else the spec's first plain sentence."""
    lines = (*spec.splitlines(), *text.splitlines())
    for document in (spec, text):
        # Only a document's first heading names it; later headings are its sections.
        heading = next((line.strip() for line in document.splitlines() if line.strip().startswith("#")), "")
        title = _TITLE_PREFIX.sub("", heading.lstrip("#").strip()).strip()
        if title.lower() not in _GENERIC_TITLES and "[" not in title:
            return title[:72]
    for line in lines:
        stripped = line.strip()
        # Skip headings, metadata lines such as **Status**, quotes, lists and code fences.
        if stripped and not stripped.startswith(("#", "*", ">", "-", "|", "`", "<")):
            return stripped.rstrip(".")[:72]
    return "Work4Me implementation"


# -- git ----------------------------------------------------------------------


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "Work4Me")
    env.setdefault("GIT_AUTHOR_EMAIL", "work4me@localhost")
    env.setdefault("GIT_COMMITTER_NAME", env["GIT_AUTHOR_NAME"])
    env.setdefault("GIT_COMMITTER_EMAIL", env["GIT_AUTHOR_EMAIL"])
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def git(project: Path, *args: str, data: bytes | None = None, extra_env: dict[str, str] | None = None,
        check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", "-C", str(project), *args],
        input=data, capture_output=True, env=_git_env(extra_env), timeout=120,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise Refusal(f"git {args[0]} failed in {project}: {detail[-1] if detail else f'exit {proc.returncode}'}")
    return proc.stdout.decode("utf-8", "surrogateescape").strip()


def uncommitted(project: Path) -> bool:
    return bool(git(project, "status", "--porcelain=v1", "--untracked-files=all"))


def worktree_tree(project: Path) -> str:
    """The tree of the worktree as it stands: tracked and untracked, not ignored files."""
    with tempfile.TemporaryDirectory(prefix="work4me-index-") as directory:
        env = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
        git(project, "read-tree", "HEAD", extra_env=env)
        git(project, "add", "-A", "--", ":/", extra_env=env)
        return git(project, "write-tree", extra_env=env)


@dataclass(frozen=True)
class Base:
    head: str
    commit: str  # what the job starts from: HEAD, or a snapshot of carried changes on top of it
    tree: str


def prepare_base(project: Path, prefix: str) -> Base:
    head = git(project, "rev-parse", "--verify", "HEAD^{commit}")
    head_tree = git(project, "rev-parse", "HEAD^{tree}")
    tree = worktree_tree(project)
    if tree == head_tree:
        return Base(head, head, tree)
    message = f"{prefix} carried changes from the previous attempt\n".lstrip()
    commit = git(project, "commit-tree", tree, "-p", head, data=message.encode())
    return Base(head, commit, tree)


def changed_files(project: Path, old: str, new: str) -> list[str]:
    names = git(project, "diff", "--name-only", "--no-renames", "-z", old, new)
    return [name for name in names.split("\0") if name and name not in DOCUMENT_PATHS]


def deliver(project: Path, *, mode: str, branch: str, base: Base, candidate: str, message: str) -> dict[str, Any]:
    """Put the tested `candidate` into the worktree; return the delivery record AI-SDLC checks."""
    if git(project, "cat-file", "-t", candidate) != "commit":
        raise Refusal(f"the delivered commit {candidate} is missing from {project}")
    ancestor = subprocess.run(["git", "-C", str(project), "merge-base", "--is-ancestor", base.commit, candidate],
                              capture_output=True, env=_git_env())
    if ancestor.returncode != 0:
        raise Refusal(f"the delivered commit {candidate} does not build on {base.commit}")
    if git(project, "rev-parse", "HEAD") != base.head or worktree_tree(project) != base.tree:
        raise Refusal("the worktree changed while Work4Me worked; nothing was delivered")
    commits: list[dict[str, str]] = []
    if mode == "commit":
        tree = git(project, "rev-parse", f"{candidate}^{{tree}}")
        commit = git(project, "commit-tree", tree, "-p", base.head, data=message.encode())
        git(project, "update-ref", f"refs/heads/{branch}", commit, base.head)
        # The worktree holds exactly base.tree, and commit's tree only adds Work4Me's change to it.
        git(project, "reset", "--quiet", "--hard", commit)
        commits.append({"task": TASK_ID, "sha": commit})
    else:
        patch = subprocess.run(
            ["git", "-C", str(project), "diff", "--binary", "--no-ext-diff", "--no-textconv", base.commit, candidate],
            capture_output=True, check=True, env=_git_env(),
        ).stdout
        if patch:
            git(project, "apply", "--binary", "--whitespace=nowarn", "-", data=patch)
    return {
        "mode": mode,
        "branch": git(project, "symbolic-ref", "--quiet", "--short", "HEAD", check=False) or None,
        "commits": commits,
        "head": git(project, "rev-parse", "HEAD"),
        "uncommitted": uncommitted(project),
    }


# -- sessions -----------------------------------------------------------------


@dataclass
class Config:
    project: Path
    delivery_mode: str
    branch: str
    commit_prefix: str
    deadline: datetime | None
    continue_worktree: bool
    checks: Checks


@dataclass
class Job:
    session_id: str
    config: Config | None = None
    job_id: str | None = None
    used: bool = False
    status: dict[str, Any] = field(default_factory=dict)


def _parse_deadline(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise Refusal("deadline must be an ISO 8601 time")
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Refusal(f"deadline {value!r} is not an ISO 8601 time") from None
    return deadline if deadline.tzinfo else deadline.replace(tzinfo=UTC)


def results_dir() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "work4me" / "ai-sdlc"


class AiSdlcBridge(AcpBridge):
    def __init__(self, socket_path: Path, write: Any, *, results: Path | None = None) -> None:
        super().__init__(socket_path, write)
        self._jobs: dict[str, Job] = {}
        self._results = results or results_dir()

    # -- extension methods --------------------------------------------------

    def _extension(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        name = method.removeprefix("_")
        if name not in (CONFIGURE_METHOD, STATUS_METHOD):
            super()._extension(request_id, method, params)
            return
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or session_id not in self._sessions:
            self._error(request_id, RESOURCE_NOT_FOUND, f"unknown session {session_id!r}")
            return
        job = self._jobs.setdefault(session_id, Job(session_id, status=self._initial_status(session_id)))
        if name == STATUS_METHOD:
            self._result(request_id, dict(job.status, updated_at=job.status.get("updated_at") or utc_now()))
            return
        try:
            if job.used or job.config is not None:
                raise Refusal("this session is already configured; open a new session for another job")
            job.config = self._configure(params)
        except Refusal as exc:
            self._error(request_id, INVALID_PARAMS, str(exc), {"reason": str(exc)})
            return
        except Exception as exc:  # a person reads the reason; keep the bridge answering
            log.exception("configure failed")
            self._error(request_id, INVALID_PARAMS, f"configure failed: {exc}", {"reason": str(exc)})
            return
        config = job.config
        self._update(job, status="configured", delivery={**job.status["delivery"], "mode": config.delivery_mode,
                                                         "branch": config.branch}, checks=config.checks.to_dict())
        self._result(request_id, {
            "sessionId": session_id, "mode": "existing_project", "projectPath": str(config.project),
            "deliveryMode": config.delivery_mode, "branch": config.branch, "checks": config.checks.to_dict(),
        })

    @staticmethod
    def _initial_status(session_id: str) -> dict[str, Any]:
        return {
            "schema_version": 1, "session_id": session_id, "job_id": None, "status": "created", "phase": None,
            "message": None, "outcome": None, "outcome_scope": "implementation", "error": None,
            "implementation_result_path": None,
            "delivery": {"mode": None, "branch": None, "commits": [], "head": None, "uncommitted": None},
            "tasks": [], "ac_coverage": [], "checks": None, "lint": "not_run", "unit_tests": None,
            "failed_phase": None, "error_details": None, "review_passed": False, "reviewed_commit": None, "review_branch": None,
            "review_verdict": None, "review_file": None,
            "updated_at": None,
        }

    def _configure(self, params: dict[str, Any]) -> Config:
        if params.get("mode", "existing_project") != "existing_project":
            raise Refusal("mode must be existing_project")
        raw = params.get("projectPath")
        if not isinstance(raw, str) or not os.path.isabs(raw):
            raise Refusal("projectPath must be an absolute path")
        project = Path(raw)
        if not project.is_dir():
            raise Refusal(f"projectPath {raw} is not a directory")
        top = git(project, "rev-parse", "--show-toplevel", check=False)
        if not top or os.path.realpath(top) != os.path.realpath(project):
            raise Refusal(f"projectPath {raw} must be the top of a Git worktree")
        mode = params.get("deliveryMode", "commit")
        if mode not in _DELIVERY_MODES:
            raise Refusal(f"deliveryMode must be one of {', '.join(_DELIVERY_MODES)}")
        current = git(project, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
        branch = params.get("branch") or current
        if not isinstance(branch, str) or not branch:
            raise Refusal("the worktree has no branch checked out; Work4Me delivers onto a branch")
        if current != branch:
            raise Refusal(f"the worktree is on {current or 'a detached HEAD'}, not on {branch}")
        prefix = params.get("commitPrefix") or ""
        if prefix and (not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix)):
            raise Refusal("commitPrefix must be 1-64 characters of [A-Za-z0-9._/-]")
        continuing = params.get("continueWorktree", False)
        if not isinstance(continuing, bool):
            raise Refusal("continueWorktree must be true or false")
        if not continuing and uncommitted(project):
            raise Refusal(f"the worktree {raw} has uncommitted changes; Work4Me needs a clean worktree")
        deadline = _parse_deadline(params.get("deadline"))
        if deadline is not None and (deadline - datetime.now(UTC)).total_seconds() <= DEADLINE_MARGIN_S:
            raise Refusal(f"the deadline {deadline.isoformat()} leaves no time to work")
        return Config(project, mode, branch, prefix, deadline, continuing, discover_checks(project))

    # -- prompt -------------------------------------------------------------

    def _prompt(self, request_id: Any, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        job = self._jobs.get(session_id) if isinstance(session_id, str) else None
        if isinstance(session_id, str) and session_id in self._sessions:
            if job is None or job.config is None:
                self._error(request_id, INVALID_RPC_REQUEST, f"call {CONFIGURE_METHOD} before session/prompt")
                return
            if job.used:
                self._error(request_id, INVALID_RPC_REQUEST, "this session already ran its job; open a new session")
                return
        super()._prompt(request_id, params)

    async def _run_prompt(self, request_id: Any, session: _Session, blocks: list[Any]) -> None:
        job = self._jobs[session.session_id]
        job.used = True
        stop = "end_turn"
        try:
            await self._drive(session, job, blocks)
        except asyncio.CancelledError:
            await self._cancel_job(job, "cancelled")
            if not session.cancelled:
                raise  # bridge shutdown: no client is left to answer
            stop = "cancelled"
        except Exception as exc:
            reason = str(exc) if isinstance(exc, (Refusal, Work4MeError)) else f"{type(exc).__name__}: {exc}"
            if not isinstance(exc, (Refusal, Work4MeError)):
                log.exception("the job failed")
            await self._cancel_job(job, "failed", reason)
        if session.prompt is asyncio.current_task():
            session.prompt = None
        self._result(request_id, {"stopReason": stop})

    def _say(self, session: _Session, text: str) -> None:
        self._send({"method": "session/update", "params": {"sessionId": session.session_id, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text + "\n"}}}})

    def _update(self, job: Job, **values: Any) -> None:
        job.status.update(values, updated_at=utc_now())

    async def _drive(self, session: _Session, job: Job, blocks: list[Any]) -> None:
        config = job.config
        assert config is not None
        text = "".join(b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
                       and isinstance(b.get("text"), str)).strip()
        if not text:
            raise Refusal("the prompt has no request text")
        self._update(job, status="running", phase="prepare", message="Preparing the job")
        base = await asyncio.to_thread(prepare_base, config.project, config.commit_prefix)
        if await asyncio.to_thread(discover_checks, config.project, base.commit) != config.checks:
            raise Refusal("Test configuration changed since configure. Open a new session for this revision.")
        plan, spec = split_request(text)
        submit = {
            "version": PROTOCOL_VERSION, "op": "submit", "requestId": f"aisdlc-{session.session_id}",
            "repository": str(config.project), "baseCommit": base.commit, "planMd": plan, "specMd": spec,
            "testProfile": config.checks.profile, "unit": config.checks.unit, "integration": config.checks.integration,
            "prompt": text,
        }
        if config.continue_worktree:
            # AI-SDLC retries its Code stage with a new job: go on from what the failed one left.
            submit["resumeReview"] = True
        ack = await self._call(submit)
        job.job_id = ack["jobId"]
        self._update(job, job_id=job.job_id, phase="queued", message=f"Submitted Work4Me job {job.job_id}")
        self._say(session, f"Work4Me job {job.job_id} accepted (base {base.commit})")
        timeout = None
        if config.deadline is not None:
            timeout = (config.deadline - datetime.now(UTC)).total_seconds() - DEADLINE_MARGIN_S - 30
            if timeout <= 0:
                raise Refusal("the deadline leaves no time to work")
        try:
            snapshot = await asyncio.wait_for(self._follow(session, job, ack["cursor"]), timeout)
        except TimeoutError:
            await self._cancel_job(job, "failed", "stopped before the AI-SDLC deadline")
            self._say(session, f"Work4Me job {job.job_id} stopped before the deadline")
            return
        reviewed = snapshot.get("reviewedCommit")
        review = {"review_passed": isinstance(reviewed, str), "reviewed_commit": reviewed,
                  "review_branch": snapshot.get("branch") if isinstance(reviewed, str) else None}
        if snapshot["state"] != "complete":
            error = snapshot.get("error") or {}
            kind = error.get("kind", "unknown")
            reason = f"Work4Me job {job.job_id} failed ({kind}): {error.get('message', '')}"
            if review["review_passed"]:
                reason += (f". The change passed review and is on branch {review['review_branch']} at {reviewed}; "
                           "it was not delivered to the worktree")
            self._update(job, status="done", phase=snapshot.get("stage"), outcome="failed", error=reason,
                         message=reason, failed_phase=kind, error_details=error.get("details"), **review)
            self._say(session, reason)
            return
        result = snapshot.get("result") or {}
        candidate = result.get("commit")
        if not result.get("gitDelivered") or not isinstance(candidate, str):
            raise Refusal(f"Work4Me job {job.job_id} finished without a Git delivery; is the daemon a fixture?")
        if config.checks.profile != TEST_PROFILE:
            if (result.get("testProfile") != config.checks.profile or result.get("fixture") is not False
                    or result.get("testedCommit") != candidate or not result.get("testExecutionId")
                    or not result.get("profileDigest") or result.get("unit") != "passed"
                    or result.get("integration") != "passed"
                    or result.get("verificationMode") not in ("project", "independent")
                    or (config.checks.profile == "node-postgres" and result["verificationMode"] != "independent")):
                raise Refusal(f"Missing verified {config.checks.profile} delivery evidence")
        self._update(job, phase="deliver", message="Delivering the tested commit into the worktree")
        title = task_title(spec, text)
        prefix = f"{config.commit_prefix} " if config.commit_prefix else ""
        message = f"{prefix}{TASK_ID}: {title}\n\nWork4Me job {job.job_id}, tested commit {candidate}\n"
        delivery = await asyncio.to_thread(
            deliver, config.project, mode=config.delivery_mode, branch=config.branch, base=base,
            candidate=candidate, message=message,
        )
        files = await asyncio.to_thread(changed_files, config.project, base.head, candidate)
        record = self._record(job, base, candidate, delivery, title, files, result)
        path = self._write_record(job, record)
        self._update(job, status="done", phase="deliver", outcome="passed", error=None,
                     message=f"Delivered Work4Me job {job.job_id} at {delivery['head']}",
                     implementation_result_path=str(path), delivery=delivery, tasks=record["tasks"],
                     tested_commit=candidate, test_execution_id=result.get("testExecutionId"),
                     profile_digest=result.get("profileDigest"), verification_mode=result.get("verificationMode"),
                     ac_coverage=record["ac_coverage"], unit_tests=None, **review,
                     review_verdict=result.get("reviewVerdict"), review_file=result.get("reviewFile"))
        self._say(session, f"Delivered Work4Me job {job.job_id}: {delivery['mode']} at {delivery['head']}")

    async def _call(self, request: dict[str, Any]) -> dict[str, Any]:
        async def ignore(_event: dict[str, Any]) -> None:
            return None

        final = await client.call(self._socket_path, request, ignore)
        if final.get("type") == "error":
            error = final.get("error") or {}
            raise Work4MeError(error.get("code", INTERNAL_ERROR), error.get("message", "the daemon refused"))
        return final

    async def _follow(self, session: _Session, job: Job, cursor: int) -> dict[str, Any]:
        async def on_event(event: dict[str, Any]) -> None:
            self._update(job, phase=event.get("stage"), message=event.get("message"))
            self._say(session, f"[{event.get('stage') or event.get('kind')}] {event.get('message')}")

        while True:
            final = await client.call(self._socket_path, {"version": PROTOCOL_VERSION, "op": "follow",
                                                          "jobId": job.job_id, "afterSeq": cursor}, on_event)
            if final.get("type") == "error":
                error = final.get("error") or {}
                raise Work4MeError(error.get("code", INTERNAL_ERROR), error.get("message", "follow failed"))
            if "supersededByAttempt" not in final:
                return final
            cursor = final["cursor"]

    async def _cancel_job(self, job: Job, outcome: str, reason: str | None = None) -> None:
        """Record the outcome; stop the daemon job if there is one and it is still active."""
        self._update(job, status="done", outcome=outcome, error=reason or job.status.get("error"),
                     message=reason or f"Work4Me job {outcome}")
        if job.job_id is None:
            return
        with suppress(Exception):
            await asyncio.wait_for(
                asyncio.shield(self._call({"version": PROTOCOL_VERSION, "op": "cancel", "jobId": job.job_id})),
                CANCEL_WAIT_S,
            )

    # -- result record ------------------------------------------------------

    @staticmethod
    def _record(job: Job, base: Base, candidate: str, delivery: dict[str, Any], title: str, files: list[str],
                result: dict[str, Any]) -> dict[str, Any]:
        config = job.config
        assert config is not None
        covered = result.get("acCoverage")
        criteria = [c for c in covered if _CRITERION.fullmatch(c)] if isinstance(covered, list) else []
        task = {"id": TASK_ID, "title": title, "status": "done",
                "commits": [c["sha"] for c in delivery["commits"]], "files": files}
        return {
            "schema_version": 1, "provider": "work4me", "session_id": job.session_id, "job_id": job.job_id,
            "outcome": "passed", "base_commit": base.head, "reviewed_commit": result.get("reviewedCommit"),
            "tested_commit": candidate, "work4me_branch": result.get("branch"),
            "test_execution_id": result.get("testExecutionId"), "profile_digest": result.get("profileDigest"),
            "verification_mode": result.get("verificationMode"),
            "review_verdict": result.get("reviewVerdict"), "review_file": result.get("reviewFile"),
            "delivered_head": delivery["head"], "delivery": delivery, "tasks": [task],
            "ac_coverage": [{"ac_id": c, "tasks": [TASK_ID], "files": files} for c in criteria],
            "ac_coverage_source": "work4me_review" if isinstance(covered, list) else None,
            "checks": {"unit": {"command": config.checks.unit, "result": result.get("unit")},
                       "integration": {"command": config.checks.integration, "result": result.get("integration")},
                       "source": config.checks.source, "testProfile": config.checks.profile},
            "lint": "not_run", "unit_tests": None, "documents": list(DOCUMENT_PATHS),
        }

    def _write_record(self, job: Job, record: dict[str, Any]) -> Path:
        self._results.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self._results / f"{job.job_id}-{job.session_id}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        return path


def run_ai_sdlc_bridge(socket_path: Path) -> int:
    stdout = sys.stdout.buffer

    def write(data: bytes) -> None:
        try:
            stdout.write(data)
            stdout.flush()
        except OSError:
            with suppress(OSError):
                os.dup2(os.open(os.devnull, os.O_WRONLY), stdout.fileno())
            raise

    async def main() -> None:
        lines = StdinLines()
        bridge = AiSdlcBridge(socket_path, write)
        loop = asyncio.get_running_loop()
        # acp_run stops a run with SIGTERM after its ACP cancel: end every job, then exit.
        loop.add_signal_handler(signal.SIGTERM, bridge._stopped.set)
        await bridge.run(lines.next)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        return 130
    return 0
