"""Client for the daemon's private Unix socket."""

from __future__ import annotations

import asyncio
import os
import socket
import struct
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from .errors import INVALID_REQUEST, OUTCOME_UNKNOWN, SERVICE_UNAVAILABLE, Work4MeError
from .protocol import decode_json_line, encode_json_line
from .server import MAX_FRAME_BYTES

OnEvent = Callable[[dict[str, Any]], Awaitable[None]]


async def call(socket_path: Path, request: dict[str, Any], on_event: OnEvent) -> dict[str, Any]:
    """Send one request; pass each event frame to `on_event`; return the final frame.

    Failing to connect raises `service_unavailable`: nothing was sent. Losing the
    connection after sending raises `outcome_unknown`, because a submit or retry
    may already be committed. Cancelling the call closes the connection, which
    ends a `follow` on the daemon.
    """
    data = encode_json_line(request)
    if len(data) > MAX_FRAME_BYTES:
        raise Work4MeError(INVALID_REQUEST, f"the encoded request exceeds {MAX_FRAME_BYTES} bytes")
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path), limit=MAX_FRAME_BYTES)
    except OSError as exc:
        raise Work4MeError(
            SERVICE_UNAVAILABLE,
            f"cannot reach the work4me daemon at {socket_path}: {exc.strerror or exc}",
        ) from None
    try:
        owner = _server_uid(writer)
        if owner is not None and owner != os.getuid():
            raise Work4MeError(
                SERVICE_UNAVAILABLE,
                f"the socket at {socket_path} is served by uid {owner}, not this account; refusing to use it",
            )
        writer.write(data)
        await writer.drain()
        while True:
            try:
                line = await reader.readline()
            except ValueError:
                raise _lost("the daemon sent an oversized reply") from None
            if not line:
                raise _lost("the work4me daemon closed the connection before replying")
            try:
                frame = decode_json_line(line)
            except ValueError:
                raise _lost("the daemon sent an invalid reply") from None
            if not isinstance(frame, dict):
                raise _lost("the daemon sent an invalid reply")
            if frame.get("type") == "event":
                await on_event(frame)
                continue
            return frame
    except ConnectionError as exc:
        raise _lost(f"lost the connection to the work4me daemon: {exc}") from None
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


def _lost(message: str) -> Work4MeError:
    return Work4MeError(
        OUTCOME_UNKNOWN,
        f"{message}. A submit or retry may have been applied; repeat it with the same requestId to get its result",
    )


def _server_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None or not hasattr(socket, "SO_PEERCRED"):
        return None
    _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return uid
