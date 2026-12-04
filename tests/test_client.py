from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

import pytest

from conftest import _short_tmp
from work4me import gitrepo
from work4me.client import call
from work4me.errors import Work4MeError


@pytest.fixture
def short_dir():
    path = _short_tmp()
    yield path
    shutil.rmtree(path, ignore_errors=True)


async def _noop(event):
    raise AssertionError("no events expected")


def test_connect_failure_is_service_unavailable(short_dir):
    with pytest.raises(Work4MeError) as info:
        asyncio.run(call(short_dir / "none.sock", {"op": "status"}, _noop))
    assert info.value.code == "service_unavailable"


def test_lost_reply_after_sending_is_outcome_unknown(short_dir):
    path = short_dir / "s.sock"
    received: list[bytes] = []

    async def main():
        async def handler(reader, writer):
            received.append(await reader.readline())
            writer.close()  # e.g. the daemon died after committing

        server = await asyncio.start_unix_server(handler, path=str(path))
        try:
            with pytest.raises(Work4MeError) as info:
                await call(path, {"op": "submit", "requestId": "r1"}, _noop)
            return info.value
        finally:
            server.close()

    error = asyncio.run(main())
    assert received and b'"requestId":"r1"' in received[0]
    assert error.code == "outcome_unknown" and "same requestId" in error.message


def test_oversized_request_is_rejected_before_connecting(short_dir):
    with pytest.raises(Work4MeError) as info:
        asyncio.run(call(short_dir / "none.sock", {"planMd": "x" * (33 * 1024 * 1024)}, _noop))
    assert info.value.code == "invalid_request"


def test_repository_paths_keep_trailing_whitespace(short_dir):
    from conftest import git

    for name in ("bare ", "bare"):
        git("init", "-q", "--bare", name, cwd=short_dir)

    async def main():
        identity = await gitrepo.resolve_repository(str(short_dir / "bare "))
        assert identity.endswith("/bare ")
        assert await gitrepo.resolve_repository(str(short_dir / "bare")) != identity

    asyncio.run(main())
