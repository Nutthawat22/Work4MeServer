"""Bounded subprocess capture and process-group cancellation for executors."""

import asyncio
import os
import signal
from pathlib import Path


class ProcessTimeout(Exception):
    pass


async def _tail(stream: asyncio.StreamReader, limit: int) -> bytes:
    tail = bytearray()
    while chunk := await stream.read(65536):
        tail.extend(chunk)
        if len(tail) > limit:
            del tail[:-limit]
    return bytes(tail)


async def run_process(*argv: str, timeout: int) -> tuple[int, bytes, bytes]:
    # This subprocess group is ours even when running in a shared daemon.
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    try:
        out, err, code = await asyncio.wait_for(
            asyncio.gather(_tail(proc.stdout, 4 * 1024 * 1024), _tail(proc.stderr, 65536), proc.wait()),
            timeout,
        )
    except (asyncio.CancelledError, TimeoutError) as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.communicate()
        if isinstance(exc, TimeoutError):
            raise ProcessTimeout(f"{Path(argv[0]).name} exceeded {timeout} seconds") from exc
        raise
    return code, out, err
