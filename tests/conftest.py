from __future__ import annotations

import contextlib
import itertools
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

WORK4ME = [sys.executable, "-m", "work4me"]


def _short_tmp() -> Path:
    # AF_UNIX paths are limited to 107 bytes, so keep test sockets short.
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base or not os.path.isdir(base) or not os.access(base, os.W_OK):
        base = "/tmp"
    return Path(tempfile.mkdtemp(prefix="w4m-", dir=base))


@pytest.fixture
def workdir() -> Iterator[Path]:
    path = _short_tmp()
    yield path
    shutil.rmtree(path, ignore_errors=True)


def git(*args: str, cwd: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", HOME=str(cwd))
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class Repo:
    def __init__(self, path: Path, sha: str) -> None:
        self.path = path
        self.sha = sha


@pytest.fixture
def repo(workdir: Path) -> Repo:
    path = workdir / "repo"
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.name", "Test", cwd=path)
    git("config", "user.email", "test@example.invalid", cwd=path)
    (path / "README.md").write_text("fixture\n")
    git("add", "README.md", cwd=path)
    git("commit", "-q", "-m", "initial", cwd=path)
    return Repo(path, git("rev-parse", "HEAD", cwd=path))


def submit_request(repo: Repo, request_id: str, **overrides: Any) -> dict[str, Any]:
    request: dict[str, Any] = {
        "version": 1,
        "op": "submit",
        "requestId": request_id,
        "repository": str(repo.path),
        "baseCommit": repo.sha,
        "planMd": "# Plan\nAdd invoice export and account search.",
        "specMd": "# Specification\nExport invoices as CSV. Search accounts by email.",
        "testProfile": "billing-ci",
        "unit": ["python", "-m", "pytest", "-q", "tests/unit"],
        "integration": ["python", "-m", "pytest", "-q", "tests/integration"],
        "testEnvRef": "billing-integration",
    }
    request.update(overrides)
    return {k: v for k, v in request.items() if v is not None}


def fixture_prompt(**directive: Any) -> str:
    return "Implementation context.\nwork4me-fixture: " + json.dumps(directive)


def status(job_id: str) -> dict[str, Any]:
    return {"version": 1, "op": "status", "jobId": job_id}


def follow(job_id: str, after_seq: int = 0) -> dict[str, Any]:
    return {"version": 1, "op": "follow", "jobId": job_id, "afterSeq": after_seq}


def retry(job_id: str, request_id: str) -> dict[str, Any]:
    return {"version": 1, "op": "retry", "requestId": request_id, "jobId": job_id}


class Env:
    """Isolated config, state directory and socket for one test."""

    def __init__(self, workdir: Path, **settings: str) -> None:
        self.workdir = workdir
        self.state_dir = workdir / "state"
        self.socket_path = workdir / "s.sock"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WORK4ME_", "GIT_"))}
        env.update(
            XDG_CONFIG_HOME=str(workdir / "config"),
            WORK4ME_STATE_DIR=str(self.state_dir),
            WORK4ME_SOCKET=str(self.socket_path),
            WORK4ME_RUNNER="fixture",
            WORK4ME_FIXTURE_STEP_DELAY="0.01",
            PYTHONUNBUFFERED="1",
        )
        env.update(settings)
        self.vars = env


class DaemonProcess:
    _ids = itertools.count(1)

    def __init__(self, env: Env) -> None:
        self.env = env
        self.log_path = env.workdir / f"daemon-{next(self._ids)}.log"
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self, timeout: float = 15) -> DaemonProcess:
        log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [*WORK4ME, "serve"], env=self.env.vars, stdin=subprocess.DEVNULL, stdout=log, stderr=log
        )
        log.close()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"daemon exited with {self.proc.returncode}:\n{self.log()}")
            if _connectable(self.env.socket_path):
                return self
            time.sleep(0.05)
        raise AssertionError(f"daemon did not start:\n{self.log()}")

    def log(self) -> str:
        return self.log_path.read_text(errors="replace")

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> int:
        assert self.proc is not None
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
        return self.proc.wait(timeout=15)

    def kill(self) -> None:
        assert self.proc is not None
        self.proc.kill()
        self.proc.wait(timeout=15)


def _connectable(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.connect(str(path))
        except OSError:
            return False
        return True


class AcpClient:
    """Drives `work4me acp` over stdio, checking that every stdout line is a JSON-RPC message."""

    def __init__(self, env: Env, extra_args: tuple[str, ...] = (), command: str = "acp") -> None:
        self._ids = itertools.count(1)
        self.stderr_path = env.workdir / f"acp-{id(self)}.log"
        stderr = open(self.stderr_path, "wb")
        self.proc = subprocess.Popen(
            [*WORK4ME, command, *extra_args],
            env=env.vars,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
        )
        stderr.close()
        self._messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.protocol_violations: list[bytes] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                message = strict_json(line)
                assert isinstance(message, dict) and message.get("jsonrpc") == "2.0"
            except (ValueError, AssertionError):
                self.protocol_violations.append(line)
                continue
            self._messages.put(message)
        self._messages.put(None)

    def send(self, message: dict[str, Any] | bytes) -> None:
        assert self.proc.stdin is not None
        data = message if isinstance(message, bytes) else json.dumps(message).encode() + b"\n"
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def next(self, timeout: float = 10) -> dict[str, Any]:
        try:
            message = self._messages.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError("timed out waiting for the ACP bridge") from None
        if message is None:
            raise AssertionError(f"bridge closed stdout:\n{self.stderr_path.read_text(errors='replace')}")
        return message

    def start(self, method: str, params: dict[str, Any]) -> int:
        request_id = next(self._ids)
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return request_id

    def collect(self, request_id: int, timeout: float = 30) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Read until the response to `request_id`; return it and the decoded agent-message payloads."""
        payloads: list[dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while True:
            message = self.next(max(0.01, deadline - time.monotonic()))
            if message.get("method") == "session/update":
                payloads.append(decode_update(message))
            elif message.get("id") == request_id:
                return message, payloads
            else:
                raise AssertionError(f"unexpected message {message}")

    def request(self, method: str, params: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
        response, payloads = self.collect(self.start(method, params), timeout)
        assert not payloads
        return response

    def initialize(self) -> dict[str, Any]:
        return self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})["result"]

    def new_session(self) -> str:
        if not getattr(self, "_initialized", False):
            self.initialize()
            self._initialized = True
        return self.request("session/new", {"cwd": "/", "mcpServers": []})["result"]["sessionId"]

    def start_prompt(self, session_id: str, request: dict[str, Any] | str) -> int:
        text = request if isinstance(request, str) else json.dumps(request)
        return self.start("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]})

    def prompt(
        self, session_id: str, request: dict[str, Any] | str, timeout: float = 30
    ) -> tuple[list[dict[str, Any]], str]:
        response, payloads = self.collect(self.start_prompt(session_id, request), timeout)
        return payloads, response["result"]["stopReason"]

    def call(self, session_id: str, request: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
        """A prompt whose turn yields exactly one payload."""
        payloads, stop = self.prompt(session_id, request, timeout)
        assert stop == "end_turn"
        assert len(payloads) == 1, payloads
        return payloads[0]

    def cancel(self, session_id: str) -> None:
        self.send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})

    def close(self) -> int:
        assert self.proc.stdin is not None
        with contextlib.suppress(BrokenPipeError):
            self.proc.stdin.close()
        return self.proc.wait(timeout=10)

    def kill(self) -> None:
        self.proc.kill()
        self.proc.wait(timeout=10)


def strict_json(line: bytes) -> Any:
    """Parse as a strict client would: valid UTF-8, no NaN/Infinity, no lone surrogates."""

    def reject(name: str) -> Any:
        raise ValueError(f"non-standard JSON constant {name}")

    text = line.decode("utf-8")
    value = json.loads(text, parse_constant=reject)
    json.dumps(value, ensure_ascii=False).encode("utf-8")  # raises on a lone surrogate
    return value


def decode_update(message: dict[str, Any]) -> dict[str, Any]:
    update = message["params"]["update"]
    assert update["sessionUpdate"] == "agent_message_chunk"
    assert update["content"]["type"] == "text"
    text = update["content"]["text"]
    assert text.endswith("\n") and text.count("\n") == 1, text
    return json.loads(text)


@pytest.fixture
def service(workdir: Path) -> Iterator[Callable[..., tuple[Env, DaemonProcess]]]:
    daemons: list[DaemonProcess] = []

    def start(**settings: str) -> tuple[Env, DaemonProcess]:
        env = Env(workdir, **settings)
        daemon = DaemonProcess(env).start()
        daemons.append(daemon)
        return env, daemon

    yield start
    for daemon in daemons:
        if daemon.running():
            daemon.stop()


@pytest.fixture
def acp_clients() -> Iterator[Callable[[Env], AcpClient]]:
    clients: list[AcpClient] = []

    def open_client(env: Env, *extra_args: str, command: str = "acp") -> AcpClient:
        client = AcpClient(env, extra_args, command)
        clients.append(client)
        return client

    yield open_client
    for client in clients:
        if client.proc.poll() is None:
            client.kill()
        assert not client.protocol_violations, client.protocol_violations


@pytest.fixture(autouse=True)
def _real_tests(monkeypatch):
    """The suite exercises real testing even while the runner's temporary TEST_BYPASS is on."""
    monkeypatch.setattr("work4me.opencode.TEST_BYPASS", False)
