"""ACP bridge robustness: JSON-RPC hygiene, cancellation races and exit paths."""

from __future__ import annotations

import json
import signal
import subprocess
import time

from conftest import WORK4ME, Env, follow, status, submit_request


def test_cancel_in_the_same_write_as_its_prompt_still_answers(service, acp_clients, repo):
    env, _ = service(WORK4ME_FIXTURE_STEP_DELAY="0.2")
    client = acp_clients(env)
    session = client.new_session()
    client.call(session, submit_request(repo, "race-1"))
    prompt = {
        "jsonrpc": "2.0",
        "id": 100,
        "method": "session/prompt",
        "params": {"sessionId": session, "prompt": [{"type": "text", "text": json.dumps(follow("j1"))}]},
    }
    cancel = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session}}
    client.send((json.dumps(prompt) + "\n" + json.dumps(cancel) + "\n").encode())
    response, _ = client.collect(100, timeout=5)
    assert response["result"] == {"stopReason": "cancelled"}
    # The session is not wedged.
    assert client.call(session, status("j1"))["type"] == "job"


def test_json_rpc_hygiene(service, acp_clients):
    env, _ = service()
    client = acp_clients(env)
    client.initialize()
    client._initialized = True

    def reply(raw: bytes) -> dict:
        client.send(raw)
        return client.next(timeout=5)

    deep = b'{"jsonrpc":"2.0","method":"_x/n","params":{"_meta":' + b"[" * 100_000 + b"]" * 100_000 + b"}}\n"
    assert reply(deep) == {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    assert reply(b'{"jsonrpc":"2.0","id":1e999,"method":"initialize","params":{}}\n')["error"]["code"] == -32700
    assert reply(b'{"jsonrpc":"2.0","id":5,"method":"bad\xed\xb2\x80"}\n')["error"]["code"] == -32700

    flagged = reply(b'{"jsonrpc":"2.0","id":true,"method":"initialize","params":{"protocolVersion":1}}\n')
    assert flagged["id"] is None and flagged["error"]["code"] == -32600
    obj_id = reply(b'{"jsonrpc":"2.0","id":{"a":1},"method":"initialize","params":{}}\n')
    assert obj_id["id"] is None and obj_id["error"]["code"] == -32600
    null_method = reply(b'{"jsonrpc":"2.0","id":14,"method":null}\n')
    assert null_method == {"jsonrpc": "2.0", "id": 14, "error": {"code": -32600, "message": "Invalid Request"}}
    no_method = reply(b'{"jsonrpc":"2.0","id":13}\n')
    assert no_method["id"] == 13 and no_method["error"]["code"] == -32600
    assert reply(b'[{"jsonrpc":"2.0","id":8,"method":"initialize"}]\n')["error"]["code"] == -32600

    surrogate = reply(b'{"jsonrpc":"2.0","id":"x","method":"nope\\udc80"}\n')
    assert surrogate["error"]["code"] == -32601 and surrogate["id"] == "x"
    unknown = client.request("session/prompt", {"sessionId": 7, "prompt": []})
    assert unknown["error"]["code"] == -32002 and "data" not in unknown["error"]

    # A response from the client is ignored; the next request is answered normally.
    client.send(b'{"jsonrpc":"2.0","id":99,"result":{}}\n')
    assert client.request("session/new", {"cwd": "/", "mcpServers": [], "_meta": {"x": 1}})["result"]["sessionId"]


def test_bridge_exits_cleanly_when_stdout_closes(workdir):
    env = Env(workdir)
    proc = subprocess.Popen(
        [*WORK4ME, "acp"], env=env.vars, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    proc.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1}}\n')
    proc.stdin.flush()
    assert json.loads(proc.stdout.readline())["id"] == 1
    proc.stdout.close()
    proc.stdin.write(b'{"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"/","mcpServers":[]}}\n')
    proc.stdin.flush()  # stdin stays open
    assert proc.wait(timeout=10) == 0
    stderr = proc.stderr.read().decode()
    assert "Fatal Python error" not in stderr and "Traceback" not in stderr
    proc.stdin.close()


def test_bridge_exits_cleanly_on_sigint(workdir):
    env = Env(workdir)
    proc = subprocess.Popen(
        [*WORK4ME, "acp"], env=env.vars, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    proc.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1}}\n')
    proc.stdin.flush()
    assert json.loads(proc.stdout.readline())["id"] == 1
    proc.send_signal(signal.SIGINT)
    assert proc.wait(timeout=10) == 130
    assert "Fatal Python error" not in proc.stderr.read().decode()
    proc.stdin.close()


def test_bridge_with_explicit_socket_ignores_daemon_only_settings(service, workdir, acp_clients, repo):
    env, _ = service()
    bad = Env(workdir)
    bad.vars.update(
        WORK4ME_RUNNER="opencode",
        WORK4ME_TYPO="1",
        WORK4ME_FIXTURE_STEP_DELAY="fast",
        WORK4ME_STATE_DIR="/" + "s" * 120,
        WORK4ME_SOCKET="/" + "s" * 120 + "/x.sock",
    )
    client = acp_clients(bad, "--socket", str(env.socket_path))
    session = client.new_session()
    assert client.call(session, submit_request(repo, "explicit-socket"))["jobId"] == "j1"


def test_bridge_without_socket_ignores_settings_it_does_not_use(service, acp_clients, repo):
    env, _ = service()
    env.vars.update(WORK4ME_RUNNER="opencode", WORK4ME_TYPO="1", WORK4ME_MAX_SESSIONS="many")
    client = acp_clients(env)
    assert client.call(client.new_session(), submit_request(repo, "lenient"))["jobId"] == "j1"


def test_oversized_request_is_invalid_not_unavailable(service, acp_clients, repo):
    env, _ = service()
    client = acp_clients(env)
    session = client.new_session()
    # Each control character becomes a six-byte \u escape, so this is ~37 MiB on the wire.
    huge = submit_request(repo, "huge", planMd="#" + "\x01" * (2 * 1024 * 1024 - 1), specMd="#" + "\x01" * (2 * 1024 * 1024 - 1))
    huge["prompt"] = "\x01" * (1024 * 1024)
    huge["unit"] = ["x" + "\x01" * (60 * 1024)] * 16
    huge["integration"] = huge["unit"]
    started = time.monotonic()
    error = client.call(session, huge, timeout=60)["error"]
    assert error["code"] == "invalid_request" and "exceeds" in error["message"]
    assert time.monotonic() - started < 30


def test_cancel_dispatched_before_the_turn_starts_is_answered():
    """Drives the bridge in-process so the cancel lands before the turn's task first runs."""
    import asyncio
    from pathlib import Path

    from work4me.acp import AcpBridge

    async def main():
        out: list[bytes] = []
        bridge = AcpBridge(Path("/nonexistent/work4me.sock"), out.append)

        def responses() -> dict:
            return {m["id"]: m for m in map(json.loads, out) if "id" in m}

        bridge._dispatch(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1}}')
        bridge._dispatch(b'{"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"/","mcpServers":[]}}')
        session = responses()[2]["result"]["sessionId"]

        def prompt(request_id: int) -> bytes:
            params = {"sessionId": session, "prompt": [{"type": "text", "text": json.dumps(status("j1"))}]}
            return json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "session/prompt", "params": params}).encode()

        bridge._dispatch(prompt(3))
        bridge._dispatch(json.dumps({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session}}).encode())
        await asyncio.sleep(0.05)
        assert responses()[3]["result"] == {"stopReason": "cancelled"}

        bridge._dispatch(prompt(4))  # the session is usable again
        await asyncio.sleep(0.2)
        assert responses()[4]["result"] == {"stopReason": "end_turn"}

    asyncio.run(main())
