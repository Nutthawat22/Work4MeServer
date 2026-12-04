"""Service and ACP increment: real daemon and bridge processes.

Design §9: start the daemon and connect two independent bridges. Submit a job,
disconnect and reconnect, retrieve its state, replay events, and repeat the
submission without creating another job.
"""

from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
import time

from conftest import (
    WORK4ME,
    DaemonProcess,
    Env,
    decode_update,
    fixture_prompt,
    follow,
    git,
    retry,
    status,
    submit_request,
)


def _job_count(env: Env) -> int:
    with sqlite3.connect(env.state_dir / "work4me.db") as db:
        return db.execute("SELECT count(*) FROM jobs").fetchone()[0]


def _assert_contiguous(events: list[dict], first: int, job_id: str) -> None:
    assert [e["type"] for e in events] == ["event"] * len(events)
    assert [e["jobId"] for e in events] == [job_id] * len(events)
    assert [e["seq"] for e in events] == list(range(first, first + len(events)))


def test_submission_survives_disconnect_and_second_bridge_recovers_it(service, acp_clients, repo):
    env, daemon = service(WORK4ME_FIXTURE_STEP_DELAY="0.1")
    request = submit_request(repo, "billing-184-build-1")

    first = acp_clients(env)
    ack = first.call(first.new_session(), request)
    assert ack["type"] == "ack" and ack["op"] == "submit"
    assert (ack["jobId"], ack["attempt"], ack["state"], ack["cursor"], ack["duplicate"]) == ("j1", 1, "queued", 1, False)
    first.kill()  # the caller disconnects abruptly while the job runs

    second = acp_clients(env)
    session = second.new_session()
    replay = second.call(session, request)
    assert replay["duplicate"] is True
    assert (replay["jobId"], replay["attempt"], replay["cursor"]) == ("j1", 1, ack["cursor"])

    snapshot = second.call(session, status("j1"))
    assert snapshot["type"] == "job" and snapshot["state"] in ("queued", "running")
    assert snapshot["branch"] == "work4me/j1"

    payloads, stop = second.prompt(session, follow("j1", ack["cursor"]))
    assert stop == "end_turn"
    *events, final = payloads
    _assert_contiguous(events, ack["cursor"] + 1, "j1")
    assert events[-1]["kind"] == "complete" and events[-1]["state"] == "complete"
    assert final["type"] == "job" and final["state"] == "complete" and final["cursor"] == events[-1]["seq"]
    assert final["checkpoint"] == "delivery_verified" and final["stage"] == "deliver"
    assert final["result"] == {
        "branch": "work4me/j1",
        "commit": repo.sha,
        "documents": [".e2e/implement/plan.md", ".e2e/implement/spec.md"],
        "unit": "passed",
        "integration": "passed",
        "fixture": True,
    }

    # A full replay from zero returns the same persisted events in order.
    payloads, _ = second.prompt(session, follow("j1", 0))
    *replayed, final_again = payloads
    _assert_contiguous(replayed, 1, "j1")
    assert replayed[ack["cursor"] :] == events
    assert replayed[0]["kind"] == "accepted" and replayed[0]["checkpoint"] == "inputs_accepted"
    assert final_again == final

    # Repeating the submission after completion still returns the same job.
    assert second.call(session, request)["jobId"] == "j1"
    assert second.call(session, status("j2"))["error"]["code"] == "job_not_found"
    assert _job_count(env) == 1
    assert daemon.running()


def test_checkpoints_advance_in_order(service, acp_clients, repo):
    env, _ = service()
    client = acp_clients(env)
    session = client.new_session()
    client.call(session, submit_request(repo, "order-1"))
    *events, final = client.prompt(session, follow("j1"))[0]
    seen: list[str] = []
    for event in events:
        if not seen or seen[-1] != event["checkpoint"]:
            seen.append(event["checkpoint"])
    assert seen == [
        "inputs_accepted",
        "plan_recorded",
        "feature_integrated",
        "candidate_committed",
        "tests_passed",
        "delivery_verified",
    ]
    assert {e["featureId"] for e in events if "featureId" in e} == {"F1", "F2"}
    assert [e["suite"] for e in events if "suite" in e] == ["unit", "integration"]
    assert final["state"] == "complete"


def test_git_fixture_preserves_checkout_and_recovers_published_commit(service, acp_clients, repo):
    env, _ = service(WORK4ME_RUNNER="git-fixture")
    git("branch", "work4me/j1", cwd=repo.path)
    client = acp_clients(env)
    session = client.new_session()
    request = submit_request(repo, "git-delivery")
    ack = client.call(session, request)
    *_, failed = client.prompt(session, follow(ack["jobId"]))[0]
    # The reviewed change is published before testing, so the taken branch stops the job there.
    assert failed["state"] == "failed" and failed["checkpoint"] == "feature_integrated"
    assert failed["error"]["kind"] == "git"
    assert "reviewedCommit" not in failed
    assert git("rev-parse", "work4me/j1", cwd=repo.path) == repo.sha

    # Simulate publication succeeding just before it was recorded.
    with sqlite3.connect(env.state_dir / "work4me.db") as db:
        candidate, = db.execute("SELECT value FROM meta WHERE key = 'git_candidate:1'").fetchone()
    git("update-ref", "refs/heads/work4me/j1", candidate, repo.sha, cwd=repo.path)
    (repo.path / "README.md").write_text("caller change\n")
    git("add", "README.md", cwd=repo.path)
    client.call(session, retry(ack["jobId"], "git-delivery-retry"))
    *_, result = client.prompt(session, follow(ack["jobId"]))[0]
    assert result["state"] == "complete", result
    tested = result["result"]["commit"]
    assert result["result"]["reviewedCommit"] == result["reviewedCommit"] == candidate
    assert git("rev-parse", f"{tested}^", cwd=repo.path) == candidate
    assert git("rev-parse", "work4me/j1", cwd=repo.path) == tested
    assert result["result"]["fixture"] and result["result"]["gitDelivered"]
    assert git("rev-parse", "HEAD", cwd=repo.path) == repo.sha
    assert git("rev-parse", f"{candidate}^", cwd=repo.path) == repo.sha
    assert git("diff", "--cached", "--name-only", cwd=repo.path) == "README.md"
    assert git("show", f"{candidate}:.e2e/implement/plan.md", cwd=repo.path) == request["planMd"]
    assert git("show", f"{candidate}:.e2e/implement/spec.md", cwd=repo.path) == request["specMd"]


def test_follow_ends_on_disconnect_or_cancel_while_job_continues(service, acp_clients, repo):
    env, daemon = service(WORK4ME_FIXTURE_STEP_DELAY="0.15")
    client = acp_clients(env)
    client.call(client.new_session(), submit_request(repo, "follow-1"))

    dropped = acp_clients(env)
    session = dropped.new_session()
    dropped.start_prompt(session, follow("j1"))
    for _ in range(3):
        assert dropped.next()["method"] == "session/update"
    dropped.kill()

    watcher = acp_clients(env)
    session = watcher.new_session()
    request_id = watcher.start_prompt(session, follow("j1"))
    assert watcher.next()["method"] == "session/update"
    watcher.cancel(session)
    response, _ = watcher.collect(request_id)
    assert response["result"] == {"stopReason": "cancelled"}

    # The same session can follow again after a cancelled turn.
    *_, final = watcher.prompt(session, follow("j1"))[0]
    assert final["state"] == "complete"
    assert daemon.running()
    assert "Traceback" not in daemon.log()


def test_retry_resumes_from_verified_checkpoint(service, acp_clients, repo):
    env, _ = service(WORK4ME_FIXTURE_STEP_DELAY="0.05")
    client = acp_clients(env)
    session = client.new_session()
    prompt = fixture_prompt(
        failBefore="tests_passed", kind="setup", message="Test environment billing-integration is unavailable"
    )
    submit = submit_request(repo, "retry-1", prompt=prompt)
    client.call(session, submit)
    *_, failed = client.prompt(session, follow("j1"))[0]
    assert failed["state"] == "failed"
    assert failed["stage"] == "test" and failed["checkpoint"] == "candidate_committed"
    assert failed["error"] == {"kind": "setup", "message": "Test environment billing-integration is unavailable"}
    assert failed["retryable"] is True and failed["repairRoundsUsed"] == 0
    assert "result" not in failed

    ack = client.call(session, retry("j1", "retry-1-a"))
    assert (ack["op"], ack["jobId"], ack["attempt"], ack["duplicate"]) == ("retry", "j1", 2, False)
    assert ack["cursor"] == failed["cursor"] + 1

    again = client.call(session, retry("j1", "retry-1-a"))
    assert (again["attempt"], again["cursor"], again["duplicate"]) == (2, ack["cursor"], True)

    rejected = client.call(session, retry("j1", "retry-1-b"))
    assert rejected["error"]["code"] == "job_not_failed"

    # Request IDs share one namespace across submit and retry.
    assert client.call(session, submit_request(repo, "retry-1-a"))["error"]["code"] == "request_conflict"
    assert client.call(session, retry("j1", "retry-1"))["error"]["code"] == "request_conflict"

    *events, final = client.prompt(session, follow("j1", ack["cursor"]))[0]
    _assert_contiguous(events, ack["cursor"] + 1, "j1")
    assert {e["attempt"] for e in events} == {2}
    assert events[0]["kind"] == "started" and "after checkpoint candidate_committed" in events[0]["message"]
    assert {e["stage"] for e in events if e["kind"] == "progress"} == {"test", "deliver"}
    assert final["state"] == "complete" and final["attempt"] == 2
    assert _job_count(env) == 1


def test_non_retryable_failure_rejects_retry(service, acp_clients, repo):
    env, _ = service()
    client = acp_clients(env)
    session = client.new_session()
    prompt = fixture_prompt(failBefore="plan_recorded", kind="planning", message="conflicting requirements", retryable=False)
    client.call(session, submit_request(repo, "fatal-1", prompt=prompt))
    *_, failed = client.prompt(session, follow("j1"))[0]
    assert failed["state"] == "failed" and failed["retryable"] is False and failed["checkpoint"] == "inputs_accepted"
    assert client.call(session, retry("j1", "fatal-1-retry"))["error"]["code"] == "not_retryable"


def test_restart_fails_interrupted_attempt_and_resumes_queue(service, acp_clients, repo):
    env, daemon = service(WORK4ME_FIXTURE_STEP_DELAY="0.3")
    client = acp_clients(env)
    session = client.new_session()
    client.call(session, submit_request(repo, "restart-1"))
    client.call(session, submit_request(repo, "restart-2", planMd="# Plan\nA second job."))

    request_id = client.start_prompt(session, follow("j1"))
    while True:
        event = client.next()
        assert event.get("method") == "session/update", event
        if (payload := decode_update(event))["checkpoint"] == "feature_integrated":
            break
    daemon.kill()  # SIGKILL between checkpoints; the socket file is left behind
    response, payloads = client.collect(request_id)
    assert response["result"]["stopReason"] == "end_turn"
    assert payloads[-1]["error"]["code"] == "outcome_unknown"  # the connection dropped after sending

    restarted = DaemonProcess(env).start()
    try:
        snapshot = client.call(session, status("j1"))
        assert snapshot["state"] == "failed" and snapshot["retryable"] is True
        assert snapshot["error"]["kind"] == "interrupted"
        assert snapshot["checkpoint"] == "feature_integrated" == payload["checkpoint"]

        # The queued job resumes normally after the restart.
        *_, second = client.prompt(session, follow("j2"))[0]
        assert second["state"] == "complete" and second["attempt"] == 1

        # A replayed submission recovers the same job across the restart.
        assert client.call(session, submit_request(repo, "restart-1"))["jobId"] == "j1"

        ack = client.call(session, retry("j1", "restart-1-retry"))
        *events, final = client.prompt(session, follow("j1", ack["cursor"]))[0]
        assert final["state"] == "complete" and final["attempt"] == 2
        assert events[0]["kind"] == "started" and events[0]["stage"] == "implement"  # the resume stage
        assert not {"prepare", "plan", "implement"} & {e["stage"] for e in events if e["kind"] == "progress"}

        *history, _ = client.prompt(session, follow("j1"))[0]
        _assert_contiguous(history, 1, "j1")
        assert [e["kind"] for e in history].count("failed") == 1
    finally:
        restarted.stop()


def test_second_daemon_is_refused_and_files_are_private(service, workdir):
    env, daemon = service()
    second = DaemonProcess(env)
    log = open(second.log_path, "wb")
    proc = subprocess.run([*WORK4ME, "serve"], env=env.vars, stdout=log, stderr=log, timeout=15)
    log.close()
    assert proc.returncode == 1
    assert "already owns state directory" in second.log()
    assert daemon.running()

    assert stat.S_IMODE(env.socket_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(env.state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((env.state_dir / "work4me.db").stat().st_mode) == 0o600

    assert daemon.stop() == 0
    assert not env.socket_path.exists()


def test_daemon_refuses_to_replace_a_non_socket(workdir):
    env = Env(workdir)
    env.socket_path.write_text("not a socket")
    daemon = DaemonProcess(env)
    try:
        daemon.start(timeout=5)
    except AssertionError as exc:
        assert "is not a socket" in str(exc)
    else:  # pragma: no cover
        daemon.stop()
        raise AssertionError("daemon replaced a regular file")
    assert env.socket_path.read_text() == "not a socket"


def test_daemon_requires_a_runner(workdir):
    env = Env(workdir)
    env.vars.pop("WORK4ME_RUNNER")
    proc = subprocess.run([*WORK4ME, "serve"], env=env.vars, capture_output=True, text=True, timeout=15)
    assert proc.returncode == 2
    assert "WORK4ME_RUNNER is required" in proc.stderr


def test_admission_errors(service, acp_clients, repo, workdir):
    env, _ = service()
    client = acp_clients(env)
    session = client.new_session()

    def code(request: dict) -> str:
        return client.call(session, request)["error"]["code"]

    assert code(submit_request(repo, "bad-1", repository=str(workdir / "missing"))) == "repository_unavailable"
    (workdir / "plain").mkdir()
    assert code(submit_request(repo, "bad-2", repository=str(workdir / "plain"))) == "repository_unavailable"
    assert code(submit_request(repo, "bad-3", repository="relative/path")) == "invalid_request"
    assert code(submit_request(repo, "bad-4", baseCommit="0" * 40)) == "commit_not_found"
    assert code(submit_request(repo, "bad-5", baseCommit=repo.sha[:12])) == "invalid_request"
    assert code({**submit_request(repo, "bad-6"), "workers": 3}) == "invalid_request"
    assert code({**submit_request(repo, "bad-7"), "version": 2}) == "unsupported_version"
    assert code(submit_request(repo, "bad-8", planMd="  ")) == "invalid_request"
    assert code({"version": 1, "op": "status", "jobId": "42"}) == "invalid_request"
    assert code({"version": 1, "op": "follow", "jobId": "j1", "afterSeq": -1}) == "invalid_request"
    assert code({"version": 1, "op": "delete", "jobId": "j1"}) == "invalid_request"

    # A rejected request creates no job and consumes no request ID.
    assert not (env.state_dir / "work4me.db").exists() or _job_count(env) == 0
    ok = client.call(session, submit_request(repo, "bad-4"))
    assert ok["jobId"] == "j1" and ok["duplicate"] is False

    # Same request ID with different inputs conflicts; the same repository spelled differently does not.
    conflict = client.call(session, submit_request(repo, "bad-4", specMd="# Specification\nSomething else."))
    assert conflict["error"]["code"] == "request_conflict" and conflict["error"]["jobId"] == "j1"
    assert client.call(session, submit_request(repo, "bad-4", repository=str(repo.path) + "/."))["duplicate"] is True
    assert _job_count(env) == 1


def test_bridge_reports_an_unreachable_daemon(workdir, acp_clients, repo):
    env = Env(workdir)
    client = acp_clients(env)
    payload = client.call(client.new_session(), submit_request(repo, "nobody-home"))
    assert payload["error"]["code"] == "service_unavailable"


def test_acp_protocol_handling(service, acp_clients, repo):
    env, _ = service()
    client = acp_clients(env)

    client.send(b"{not json\n")
    assert client.next()["error"]["code"] == -32700

    early = client.request("session/new", {"cwd": "/", "mcpServers": []})
    assert early["error"]["code"] == -32600

    init = client.request("initialize", {"protocolVersion": 99, "clientCapabilities": {}})["result"]
    assert init["protocolVersion"] == 1
    assert init["agentCapabilities"]["loadSession"] is False
    assert init["authMethods"] == []
    client._initialized = True

    assert client.request("session/load", {"sessionId": "x", "cwd": "/", "mcpServers": []})["error"]["code"] == -32601
    assert client.request("session/new", {"cwd": "relative", "mcpServers": []})["error"]["code"] == -32602
    unknown = client.request("session/prompt", {"sessionId": "nope", "prompt": []})
    assert unknown["error"]["code"] == -32002 and unknown["error"]["data"] == {"sessionId": "nope"}

    session = client.new_session()
    client.send({"jsonrpc": "2.0", "method": "session/unknown_notification", "params": {}})

    not_json = client.call(session, "please implement my plan")
    assert not_json["error"]["code"] == "invalid_request"

    image = client.start(
        "session/prompt",
        {"sessionId": session, "prompt": [{"type": "image", "data": "", "mimeType": "image/png"}]},
    )
    response, payloads = client.collect(image)
    assert response["result"]["stopReason"] == "end_turn"
    assert payloads[0]["error"]["code"] == "invalid_request"

    # resource_link blocks are accepted and ignored.
    linked = client.start(
        "session/prompt",
        {
            "sessionId": session,
            "prompt": [
                {"type": "resource_link", "uri": "file:///tmp/x", "name": "x"},
                {"type": "text", "text": json.dumps(submit_request(repo, "linked-1"))},
            ],
        },
    )
    response, payloads = client.collect(linked)
    assert payloads[0]["type"] == "ack"

    assert client.close() == 0


def test_bridge_exit_mid_follow_does_not_disturb_daemon(service, acp_clients, repo):
    env, daemon = service(WORK4ME_FIXTURE_STEP_DELAY="0.1")
    client = acp_clients(env)
    session = client.new_session()
    client.call(session, submit_request(repo, "eof-1"))
    client.start_prompt(session, follow("j1"))
    client.next()
    assert client.close() == 0  # stdin EOF while a follow turn is active

    deadline = time.monotonic() + 20
    other = acp_clients(env)
    other_session = other.new_session()
    while other.call(other_session, status("j1"))["state"] != "complete":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert daemon.running()


def test_daemon_refuses_untrusted_directories_and_live_sockets(workdir):
    import socket as socketlib

    def start_fails(env: Env, message: str) -> None:
        daemon = DaemonProcess(env)
        try:
            daemon.start(timeout=5)
        except AssertionError as exc:
            assert message in str(exc), str(exc)
        else:  # pragma: no cover
            daemon.stop()
            raise AssertionError(f"daemon started; expected {message!r}")

    shared = workdir / "shared"
    shared.mkdir(mode=0o777)
    shared.chmod(0o1777)
    env = Env(workdir, WORK4ME_SOCKET=str(shared / "s.sock"))
    start_fails(env, "can be written by other users")

    open_state = workdir / "open-state"
    open_state.mkdir()
    open_state.chmod(0o777)
    start_fails(Env(workdir, WORK4ME_STATE_DIR=str(open_state)), "writable by other users")

    readable_state = workdir / "readable-state"
    readable_state.mkdir()
    readable_state.chmod(0o755)
    env = Env(workdir, WORK4ME_STATE_DIR=str(readable_state))
    daemon = DaemonProcess(env).start()
    assert stat.S_IMODE(readable_state.stat().st_mode) == 0o700
    assert daemon.stop() == 0

    live = Env(workdir, WORK4ME_SOCKET=str(workdir / "live.sock"), WORK4ME_STATE_DIR=str(workdir / "state2"))
    with socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM) as listener:
        listener.bind(str(workdir / "live.sock"))
        listener.listen()
        start_fails(live, "another program is listening")
        assert (workdir / "live.sock").exists()


def test_shutdown_is_prompt_with_a_follower_that_stopped_reading(workdir, repo):
    import socket as socketlib

    from work4me.protocol import parse_request, submit_fingerprint
    from work4me.server import ensure_private_dir
    from work4me.store import Store

    env = Env(workdir)
    ensure_private_dir(env.state_dir)
    store = Store(env.state_dir / "work4me.db")
    req = parse_request(submit_request(repo, "big-1"))
    store.create_job(req, str(repo.path / ".git"), submit_fingerprint(req, str(repo.path / ".git")), {})
    store.claim_next({})
    for n in range(3000):
        store.record_progress(1, 1, stage="implement", message=f"step {n} " + "x" * 300)
    store.fail_attempt(1, 1, kind="setup", message="done", retryable=True)
    store.close()

    daemon = DaemonProcess(env).start()
    with socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM) as stalled:
        stalled.connect(str(env.socket_path))
        stalled.sendall(json.dumps(follow("j1")).encode() + b"\n")
        time.sleep(0.5)  # the daemon fills the socket buffers and blocks in drain()
        started = time.monotonic()
        assert daemon.stop() == 0
        assert time.monotonic() - started < 5
    assert not env.socket_path.exists()
    assert "did not stop" not in daemon.log()
