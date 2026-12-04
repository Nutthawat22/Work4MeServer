"""`work4me acp`: an Agent Client Protocol agent over stdio that forwards job operations.

The caller performs `initialize` and `session/new`, then sends one job request
as a JSON object in a `session/prompt` text block. The bridge forwards it to the
daemon and returns every payload (events, then the ack, job snapshot or error)
as an `agent_message_chunk` whose text is one JSON object followed by a
newline. The turn then ends with `end_turn`, or `cancelled` after
`session/cancel`. The bridge holds no job state; it can exit at any time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__, client
from .errors import INTERNAL_ERROR, INVALID_REQUEST, Work4MeError
from .protocol import decode_json_line, encode_json_line

log = logging.getLogger(__name__)

ACP_PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
_OVERSIZED = object()

PARSE_ERROR = -32700
INVALID_RPC_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
RESOURCE_NOT_FOUND = -32002

Line = bytes | object  # bytes, or _OVERSIZED


@dataclass
class _Session:
    session_id: str
    cwd: str
    prompt: asyncio.Task[None] | None = None
    cancelled: bool = False


def _valid_id(value: Any) -> bool:
    return value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def encode_rpc_line(message: dict[str, Any]) -> bytes:
    """Strict JSON in valid UTF-8: a lone surrogate echoed from the client becomes U+FFFD-like '?'."""
    text = json.dumps(message, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return text.encode("utf-8", "replace") + b"\n"


class AcpBridge:
    def __init__(self, socket_path: Path, write: Callable[[bytes], None]) -> None:
        self._socket_path = socket_path
        self._write = write
        self._initialized = False
        self._closed = False
        self._stopped = asyncio.Event()
        self._sessions: dict[str, _Session] = {}

    # -- transport ----------------------------------------------------------

    async def run(self, read_line: Callable[[], Awaitable[Line | None]]) -> None:
        """Dispatch lines until stdin ends or stdout fails, then cancel active turns."""
        try:
            while not self._closed:
                line = await self._next_line(read_line)
                if line is None:
                    break
                if line is _OVERSIZED:
                    self._error(None, INVALID_RPC_REQUEST, f"message exceeds {MAX_MESSAGE_BYTES} bytes")
                elif isinstance(line, bytes) and line.strip():
                    self._dispatch(line)
        finally:
            await self._shutdown()

    async def _next_line(self, read_line: Callable[[], Awaitable[Line | None]]) -> Line | None:
        reader = asyncio.ensure_future(read_line())
        stopped = asyncio.ensure_future(self._stopped.wait())
        done, _ = await asyncio.wait({reader, stopped}, return_when=asyncio.FIRST_COMPLETED)
        stopped.cancel()
        if reader in done:
            return reader.result()
        reader.cancel()
        return None

    async def _shutdown(self) -> None:
        self._closed = True
        tasks = [s.prompt for s in self._sessions.values() if s.prompt is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _send(self, message: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            data = encode_rpc_line({"jsonrpc": "2.0", **message})
        except ValueError:
            log.exception("cannot encode an outgoing message")
            return
        try:
            self._write(data)
        except OSError:
            log.info("stdout closed; stopping")
            self._closed = True
            self._stopped.set()

    def _result(self, request_id: Any, result: dict[str, Any]) -> None:
        self._send({"id": request_id, "result": result})

    def _error(self, request_id: Any, code: int, message: str, data: Any = None) -> None:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        self._send({"id": request_id, "error": error})

    def _agent_message(self, session_id: str, payload: dict[str, Any]) -> None:
        text = encode_json_line(payload).decode("utf-8", "replace")
        self._send(
            {
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}},
                },
            }
        )

    # -- dispatch -----------------------------------------------------------

    def _dispatch(self, line: bytes) -> None:
        try:
            message = decode_json_line(line)
        except ValueError:
            self._error(None, PARSE_ERROR, "Parse error")
            return
        if not isinstance(message, dict):
            self._error(None, INVALID_RPC_REQUEST, "Invalid Request")
            return
        has_id = "id" in message
        request_id = message.get("id")
        reply_id = request_id if _valid_id(request_id) else None
        if "method" not in message and ("result" in message or "error" in message):
            return  # a response; the bridge never sends requests to the client
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str) or not _valid_id(request_id):
            self._error(reply_id, INVALID_RPC_REQUEST, "Invalid Request")
            return
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if has_id:
                self._error(request_id, INVALID_PARAMS, "params must be an object")
            return
        if not has_id:
            if method == "session/cancel":
                self._cancel(params)
            return
        if method == "initialize":
            self._initialize(request_id, params)
        elif not self._initialized:
            self._error(request_id, INVALID_RPC_REQUEST, "initialize must be called first")
        elif method == "session/new":
            self._new_session(request_id, params)
        elif method == "session/prompt":
            self._prompt(request_id, params)
        elif method == "authenticate":
            self._error(request_id, INVALID_PARAMS, "this agent offers no authentication methods")
        else:
            self._extension(request_id, method, params)

    def _extension(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        """Answer a method outside the ACP core. Subclasses add their extension methods here."""
        self._error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def _initialize(self, request_id: Any, params: dict[str, Any]) -> None:
        version = params.get("protocolVersion")
        if not isinstance(version, int) or isinstance(version, bool):
            self._error(request_id, INVALID_PARAMS, "protocolVersion must be an integer")
            return
        self._initialized = True
        self._result(
            request_id,
            {
                # The agent answers with the latest version it supports; the client decides.
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "agentCapabilities": {
                    "loadSession": False,
                    "promptCapabilities": {"image": False, "audio": False, "embeddedContext": False},
                    "mcpCapabilities": {"http": False, "sse": False},
                },
                "authMethods": [],
                "agentInfo": {"name": "work4me", "title": "Work4Me", "version": __version__},
            },
        )

    def _new_session(self, request_id: Any, params: dict[str, Any]) -> None:
        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            self._error(request_id, INVALID_PARAMS, "cwd must be an absolute path")
            return
        if not isinstance(params.get("mcpServers", []), list):
            self._error(request_id, INVALID_PARAMS, "mcpServers must be an array")
            return
        session_id = f"w4m-{uuid.uuid4().hex}"
        self._sessions[session_id] = _Session(session_id, cwd)
        self._result(request_id, {"sessionId": session_id})

    def _prompt(self, request_id: Any, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        session = self._sessions.get(session_id) if isinstance(session_id, str) else None
        if session is None:
            data = {"sessionId": session_id} if isinstance(session_id, str) else None
            self._error(request_id, RESOURCE_NOT_FOUND, "Resource not found", data)
            return
        blocks = params.get("prompt")
        if not isinstance(blocks, list):
            self._error(request_id, INVALID_PARAMS, "prompt must be an array of content blocks")
            return
        if session.prompt is not None:
            self._error(request_id, INVALID_RPC_REQUEST, "a prompt turn is already active in this session")
            return
        session.cancelled = False
        task = asyncio.create_task(self._run_prompt(request_id, session, blocks))
        session.prompt = task
        # The callback also covers a cancel that lands before the task first runs,
        # when none of `_run_prompt` executes.
        task.add_done_callback(lambda t: self._turn_done(request_id, session, t))

    def _turn_done(self, request_id: Any, session: _Session, task: asyncio.Task[None]) -> None:
        if session.prompt is task:
            session.prompt = None
        if task.cancelled() and session.cancelled:
            self._result(request_id, {"stopReason": "cancelled"})

    def _cancel(self, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        session = self._sessions.get(session_id) if isinstance(session_id, str) else None
        if session is not None and session.prompt is not None and not session.prompt.done():
            session.cancelled = True
            session.prompt.cancel()

    async def _run_prompt(self, request_id: Any, session: _Session, blocks: list[Any]) -> None:
        async def on_event(event: dict[str, Any]) -> None:
            self._agent_message(session.session_id, event)

        final: dict[str, Any] | None
        try:
            request = extract_request(blocks)
            final = await client.call(self._socket_path, request, on_event)
        except Work4MeError as exc:
            final = exc.payload()
        except asyncio.CancelledError:
            if not session.cancelled:
                raise  # bridge shutdown: there is no client left to answer
            final = None  # session/cancel: the daemon connection is closed, ending any follow
        except Exception:
            log.exception("prompt failed")
            final = Work4MeError(INTERNAL_ERROR, "the ACP bridge failed; see its stderr").payload()
        if final is not None:
            self._agent_message(session.session_id, final)
        if session.prompt is asyncio.current_task():
            session.prompt = None
        self._result(request_id, {"stopReason": "cancelled" if final is None else "end_turn"})


def extract_request(blocks: list[Any]) -> dict[str, Any]:
    """Return the job request carried by the prompt's text blocks.

    `resource_link` blocks carry no request content and are ignored. Other
    non-text blocks are not advertised in our prompt capabilities and are rejected.
    """
    texts: list[str] = []
    for block in blocks:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind != "resource_link":
            raise Work4MeError(
                INVALID_REQUEST,
                f"unsupported prompt content {kind!r}; send the job request as one JSON text block",
            )
    text = "".join(texts).strip()
    if not text:
        raise Work4MeError(INVALID_REQUEST, "the prompt has no text; send the job request as one JSON text block")
    try:
        request = decode_json_line(text)
    except ValueError as exc:
        raise Work4MeError(INVALID_REQUEST, f"the prompt text is not a JSON object: {exc}") from None
    if not isinstance(request, dict):
        raise Work4MeError(INVALID_REQUEST, "the prompt text must be one JSON object")
    return request


class StdinLines:
    """Newline-framed lines from fd 0, read on a daemon thread.

    The thread uses os.read rather than sys.stdin, so it never holds the
    BufferedReader lock that interpreter shutdown needs; the bridge can exit
    while stdin is still open.
    """

    def __init__(self, fd: int = 0, limit: int = MAX_MESSAGE_BYTES) -> None:
        self._fd = fd
        self._limit = limit
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue[Line | None] = asyncio.Queue()
        threading.Thread(target=self._read, name="acp-stdin", daemon=True).start()

    async def next(self) -> Line | None:
        return await self._queue.get()

    def _put(self, item: Line | None) -> None:
        with suppress(RuntimeError):  # the loop has already closed
            self._loop.call_soon_threadsafe(self._queue.put_nowait, item)

    def _read(self) -> None:
        buffer = bytearray()
        scanned = 0
        discarding = False
        try:
            while chunk := os.read(self._fd, 1 << 16):
                buffer += chunk
                while (newline := buffer.find(b"\n", scanned)) >= 0:
                    line = bytes(buffer[: newline + 1])
                    del buffer[: newline + 1]
                    scanned = 0
                    if discarding:
                        discarding = False  # the tail of an oversized line
                    elif len(line) > self._limit:
                        self._put(_OVERSIZED)
                    else:
                        self._put(line)
                scanned = len(buffer)
                if len(buffer) > self._limit:
                    if not discarding:
                        self._put(_OVERSIZED)
                    discarding = True
                    buffer.clear()
                    scanned = 0
            if buffer and not discarding:
                self._put(bytes(buffer))
        except OSError as exc:
            log.info("stdin closed: %s", exc)
        finally:
            self._put(None)


def run_bridge(socket_path: Path) -> int:
    stdout = sys.stdout.buffer

    def write(data: bytes) -> None:
        try:
            stdout.write(data)
            stdout.flush()
        except OSError:
            # Nothing more can reach the client; keep interpreter shutdown from flushing into the broken pipe.
            with suppress(OSError):
                os.dup2(os.open(os.devnull, os.O_WRONLY), stdout.fileno())
            raise

    async def main() -> None:
        lines = StdinLines()
        await AcpBridge(socket_path, write).run(lines.next)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        return 130
    return 0
