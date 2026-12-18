"""The `work4me serve` daemon and its private Unix-socket protocol.

Socket protocol: the client sends one request object as a JSON line (the same
object the caller put in its ACP prompt). The daemon replies with JSON lines:
zero or more `{"type": "event", ...}` frames for `follow`, then exactly one
final frame whose type is `ack`, `job` or `error`. Closing the connection, or
sending anything further, ends a `follow` subscription. Each connection serves
one request.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import signal
import socket
import stat
import struct
from contextlib import suppress
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import INTERNAL_ERROR, INVALID_REQUEST, ConfigError, Work4MeError
from .protocol import FollowRequest, decode_json_line, encode_json_line, parse_request
from .runner import JobRunner, build_executor
from .service import ChangeNotifier, JobService
from .stack import StackError, reconcile_stacks
from .store import Store

log = logging.getLogger(__name__)

MAX_FRAME_BYTES = 32 * 1024 * 1024
REQUEST_READ_TIMEOUT = 30.0


class DaemonError(Exception):
    """The daemon cannot start."""


def ensure_private_dir(path: Path) -> None:
    """Create `path` as a 0700 directory owned by this user, or accept one we own.

    An existing directory that others could write is refused rather than
    tightened: files in it, such as a database or WAL, may have been planted.
    """
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise DaemonError(f"{path} is not a directory")
    if info.st_uid != os.getuid():
        raise DaemonError(f"{path} is owned by uid {info.st_uid}, not the service account")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o022:
        raise DaemonError(
            f"{path} is writable by other users (mode {mode:o}), so its contents cannot be trusted; "
            "inspect it and set mode 0700, or choose another directory"
        )
    if mode & 0o077:
        os.chmod(path, 0o700)


def check_socket_dir(path: Path) -> None:
    """The socket's directory must be one no other user can write.

    Otherwise another user could replace the socket between daemon runs and
    receive callers' submissions.
    """
    if not path.exists():
        ensure_private_dir(path)
        return
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise DaemonError(f"socket directory {path} is not a directory")
    if info.st_uid not in (os.getuid(), 0) or stat.S_IMODE(info.st_mode) & 0o022:
        raise DaemonError(
            f"socket directory {path} can be written by other users; put WORK4ME_SOCKET in a private directory"
        )


def _socket_in_use(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        try:
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            return False
        except TimeoutError:
            return True  # a listener with a full backlog
        except OSError as exc:
            raise DaemonError(f"cannot check whether {path} is in use: {exc.strerror}") from None
        return True


class _Lock:
    """An exclusive flock held for the daemon's lifetime."""

    def __init__(self, path: Path, what: str) -> None:
        self.path = path
        try:
            self._fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise DaemonError(f"cannot open lock {path}: {exc.strerror}") from None
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            holder = os.pread(self._fd, 32, 0).decode("ascii", "replace").strip() or "unknown"
            os.close(self._fd)
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise DaemonError(f"another work4me daemon (pid {holder}) already owns {what}") from None
            raise DaemonError(f"cannot lock {path}: {exc.strerror}") from None
        os.ftruncate(self._fd, 0)
        os.pwrite(self._fd, f"{os.getpid()}\n".encode(), 0)

    def release(self) -> None:
        os.close(self._fd)


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None or not hasattr(socket, "SO_PEERCRED"):
        return None
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


class Daemon:
    def __init__(self, settings: Settings, *, poll_interval: float = 1.0) -> None:
        self.settings = settings
        self._poll = poll_interval
        self._handlers: set[asyncio.Task[None]] = set()
        self._stopping = asyncio.Event()

    def request_stop(self) -> None:
        self._stopping.set()

    async def serve(self) -> None:
        settings = self.settings
        settings.require_daemon()
        assert settings.runner is not None
        os.umask(0o077)
        ensure_private_dir(settings.state_dir)
        state_lock = _Lock(settings.lock_path, f"state directory {settings.state_dir}")
        socket_lock: _Lock | None = None
        store: Store | None = None
        server: asyncio.base_events.Server | None = None
        runner_task: asyncio.Task[None] | None = None
        try:
            check_socket_dir(settings.socket_path.parent)
            socket_lock = _Lock(
                settings.socket_path.with_name(settings.socket_path.name + ".lock"), f"socket {settings.socket_path}"
            )
            notifier = ChangeNotifier()
            store = Store(settings.database_path, on_change=notifier.fire, catalog=settings.catalog)
            try:
                await reconcile_stacks(store)
            except StackError as exc:
                raise DaemonError(f"Cannot reconcile interrupted Docker stacks: {exc}") from exc
            for job_id in store.reconcile_interrupted():
                log.warning("%s was running when the previous daemon stopped; marked failed (retryable)", job_id)
            if settings.runner == "opencode":
                from .opencode import OpenCodeExecutor

                executor = OpenCodeExecutor(settings)
            else:
                executor = build_executor(settings.runner, settings.fixture_step_delay)
            runner = JobRunner(
                store,
                executor,
                settings.job_settings(),
                poll_interval=self._poll,
            )
            self.service = JobService(
                store,
                notifier,
                settings.job_settings(),
                runner.wake,
                cancel_running=runner.request_cancel,
                follow_poll_interval=self._poll,
            )
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, self.request_stop)
            server = await self._listen()
            runner_task = asyncio.create_task(runner.run_forever(), name="work4me-runner")
            log.info(
                "work4me daemon listening on %s (state %s, runner %s)",
                settings.socket_path,
                settings.state_dir,
                settings.runner,
            )
            stop_task = asyncio.create_task(self._stopping.wait())
            done, _ = await asyncio.wait({stop_task, runner_task}, return_when=asyncio.FIRST_COMPLETED)
            if runner_task in done:
                stop_task.cancel()
                exc = runner_task.exception()
                raise DaemonError(f"job runner stopped unexpectedly: {exc!r}") from exc
            log.info("work4me daemon stopping")
        finally:
            if server is not None:
                server.close()
                with suppress(FileNotFoundError):
                    settings.socket_path.unlink()
            tasks = [*self._handlers, *([runner_task] if runner_task else [])]
            for task in tasks:
                task.cancel()
            if tasks:
                # Handlers abort their transports when cancelled; the bound guards against a stuck task.
                _, stuck = await asyncio.wait(tasks, timeout=10)
                for task in stuck:
                    log.error("task %s did not stop within 10s of shutdown", task.get_name())
            if server is not None:
                with suppress(Exception):
                    await asyncio.wait_for(server.wait_closed(), 5)
            if store is not None:
                store.close()
            if socket_lock is not None:
                socket_lock.release()
            state_lock.release()

    async def _listen(self) -> asyncio.base_events.Server:
        path = self.settings.socket_path
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode):
                raise DaemonError(f"{path} exists and is not a socket; refusing to replace it")
            if _socket_in_use(path):
                raise DaemonError(f"another program is listening on {path}; refusing to replace it")
            try:
                path.unlink()  # stale socket from a daemon that stopped without cleanup
            except OSError as exc:
                raise DaemonError(f"cannot remove stale socket {path}: {exc.strerror}") from None
        server = await asyncio.start_unix_server(self._accept, path=str(path), limit=MAX_FRAME_BYTES)
        os.chmod(path, 0o600)
        return server

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        try:
            await self._handle(reader, writer)
        finally:
            self._handlers.discard(task)
            if task.cancelling():
                # Shutdown: a graceful close would wait for a peer that may never read its backlog.
                writer.transport.abort()
            else:
                writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        uid = _peer_uid(writer)
        if uid is not None and uid != os.getuid():
            log.warning("rejected connection from uid %d", uid)
            return
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), REQUEST_READ_TIMEOUT)
            except ValueError:
                raise Work4MeError(INVALID_REQUEST, f"request exceeds {MAX_FRAME_BYTES} bytes") from None
            except TimeoutError:
                return
            if not line.strip():
                return
            try:
                obj = decode_json_line(line)
            except ValueError as exc:
                raise Work4MeError(INVALID_REQUEST, f"request is not valid JSON: {exc}") from None
            request = parse_request(obj)
            if isinstance(request, FollowRequest):
                final = await self._follow(request, reader, writer)
                if final is None:
                    return
            else:
                final = await self.service.handle(request)
        except Work4MeError as exc:
            final = exc.payload()
        except (ConnectionError, asyncio.IncompleteReadError):
            return
        except Exception:
            log.exception("request failed")
            final = Work4MeError(INTERNAL_ERROR, "internal error; see the daemon log").payload()
        with suppress(ConnectionError):
            await _send(writer, final)

    async def _follow(
        self, request: FollowRequest, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> dict[str, Any] | None:
        """Stream events until the job is terminal, or return None if the client goes away."""

        async def emit(event: dict[str, Any]) -> None:
            await _send(writer, event)

        follow = asyncio.create_task(self.service.follow(request, emit))
        hangup = asyncio.create_task(reader.read(1))
        try:
            done, _ = await asyncio.wait({follow, hangup}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (follow, hangup):
                if not task.done():
                    task.cancel()
            await asyncio.gather(follow, hangup, return_exceptions=True)
        if follow in done and not follow.cancelled():
            exc = follow.exception()
            if isinstance(exc, ConnectionError):
                return None
            return follow.result()
        return None


async def _send(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
    writer.write(encode_json_line(payload))
    await writer.drain()


def run_daemon(settings: Settings) -> int:
    try:
        asyncio.run(Daemon(settings).serve())
    except (DaemonError, ConfigError) as exc:
        log.error("%s", exc)
        return 1
    return 0
