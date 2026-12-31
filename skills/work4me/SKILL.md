---
name: work4me
description: Connect an external agent or pipeline to a running Work4Me daemon over ACP. Use to submit a pinned Git coding task, follow or retry the job, and verify its local result branch.
---

# Work4Me for external agents

Assume the Work4Me daemon is already running. The external caller launches the bridge and speaks Agent Client Protocol (ACP) over its stdin and stdout. The daemon keeps the job running independently of the client connection.

When asked to run a Work4Me task, act as the caller. Stay in the current project workspace, open the ACP connection, and send the requested operation. Use the task's target Git checkout for both `session/new.cwd` and the submit request's `repository`. The Work4Me source checkout is only relevant when the task itself targets Work4Me.

## Connect the caller

Use an existing Work4Me ACP connection when available. Otherwise configure the client to launch `work4me acp` from the target checkout. With shell tools, use `command -v work4me` to locate the executable and start it with the argument `acp` as a subprocess with stdin and stdout pipes. If the executable is unavailable, report that connection blocker.

The bridge must run on the daemon's host as the same OS user. The default socket is `${XDG_STATE_HOME:-$HOME/.local/state}/work4me/work4me.sock`.

If the daemon uses a custom socket, launch `work4me acp --socket /absolute/path/to/work4me.sock`. If it uses a custom settings file, the bridge can read the same socket settings with `work4me acp --config /absolute/path/to/work4me.env`.

If the bridge reports `service_unavailable`, check that the daemon is running and that both sides use the same socket. The bridge reports this before sending the request.

For a raw ACP client, send one UTF-8 JSON-RPC object per line and keep stdin open. Send each request after reading the previous reply, substitute the returned `sessionId`, and give each RPC a unique `id`.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,"clientCapabilities":{}}}
{"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"/absolute/path/to/project","mcpServers":[]}}
{"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{"sessionId":"<sessionId from session/new>","prompt":[{"type":"text","text":"{\"version\":1,\"op\":\"status\",\"jobId\":\"j1\"}"}]}}
```

Check that `initialize` returns protocol version 1. In `session/prompt`, JSON-encode the Work4Me request as the text of one text block. With an ACP client that manages the handshake, send only the Work4Me request object as the prompt.

## Submit a task

Choose inputs that match the daemon's runner.

| Runner | What the caller can expect |
| --- | --- |
| `fixture` | Simulated coding, checks, and delivery |
| `git-fixture` | Real branch with a document-only commit and simulated checks |
| `opencode` | Reviewed source changes. The branch gets the reviewed commit after review, then a tested commit on top after both submitted checks pass |

Set `repository` to the absolute local checkout where the result branch should appear. Confirm the intended revision with `git -C "$repo" rev-parse --verify '<ref>^{commit}'` and send the full SHA as `baseCommit`. Work4Me isolates implementation and testing itself and delivers back to the submitted repository.

Use the complete UTF-8 Markdown contents for `planMd` and `specMd`, up to 2 MiB apiece. Use a fresh, stable `requestId` for each logical submission. Pass actual test commands as argument arrays for real jobs. This example uses the fixture runner to test the connection.

```json
{
  "version": 1,
  "op": "submit",
  "requestId": "example-smoke-001",
  "repository": "/absolute/path/to/project",
  "baseCommit": "<full SHA from Git>",
  "planMd": "# Plan\nAdd CSV export.",
  "specMd": "# Specification\nExport invoices with a header row.",
  "testProfile": "fixture",
  "unit": ["true"],
  "integration": ["true"]
}
```

For `opencode`, use `testProfile: "node-npm"` and replace both fixture commands with checks supported by the pinned repository. The checkout needs a root `package.json` and `package-lock.json`, and must be free of symlinks. Supply `testEnvRef` only for a named test environment configured on the daemon. Both checks run in separate containers without network access. Add the optional `prompt` string when the job needs extra context.

For the order retry benchmark only, use `testProfile: "node-postgres"`, `unit: ["npm", "test"]` and `integration: ["npm", "run", "test:integration"]`. The daemon must have a trusted `WORK4ME_ORDER_BENCHMARK` directory and testing enabled. Omit `testEnvRef`. Require matching `result.testProfile`, `result.testExecutionId`, `result.profileDigest` and both passing suites. If the profile is unavailable, report the error without switching to offline checks.

## Follow, retry, and verify

Read `session/update` notifications for the current session with `params.update.sessionUpdate == "agent_message_chunk"`. JSON-decode `params.update.content.text` to read the Work4Me payload. Correlate the final JSON-RPC reply with the prompt's RPC ID. A JSON-RPC `error` is a protocol failure. A Work4Me payload with `type: "error"` is a job request error. `stopReason: "end_turn"` marks the end of the prompt.

1. Save the submitted payload and its `requestId`. On `ack`, save `jobId`, `attempt`, and `cursor`. Replaying the same inputs with the same ID returns the same job. Replay exactly when the bridge reports `outcome_unknown` or the acknowledgment may have been lost.
2. Send `status` for a job snapshot or `follow` to stream persisted progress. Use `afterSeq: 0` to replay from the start, or resume after the last processed event number. Deduplicate by `(jobId, seq)`. If the final snapshot shows `supersededByAttempt`, follow again from the returned `cursor`. Closing the bridge or sending an ACP `session/cancel` notification with the session ID ends the watch.
3. If the snapshot is `failed` and `retryable: true`, address the reported cause before sending `retry`. Use a new request ID for that retry and reuse it if the retry acknowledgment is lost. A retry keeps the original inputs and resumes from the saved checkpoint. Submit a new job to change the base, documents, or commands. With the `opencode` runner, add `"resumeReview": true` to a new job to continue from the code and review that an earlier undelivered job saved for the same repository, `baseCommit` and `specMd`. Without the field, a new job starts from `baseCommit`.

4. To stop a queued or running job, send `cancel`. The reply is the terminal snapshot: the attempt fails with error kind `cancelled` and stays retryable.

Each line is a separate Work4Me prompt. Substitute the ID returned by `submit`.

```jsonl
{"version":1,"op":"status","jobId":"j1"}
{"version":1,"op":"follow","jobId":"j1","afterSeq":0}
{"version":1,"op":"retry","jobId":"j1","requestId":"example-retry-001"}
{"version":1,"op":"cancel","jobId":"j1"}
```

For real delivery, require a terminal `job` snapshot with `state: "complete"` and a result with `gitDelivered: true` and `fixture: false`. Verify that `git -C "$repo" rev-parse --verify "refs/heads/$branch"` equals the returned commit. With the `opencode` runner, require `result.unit` and `result.integration` to both equal `passed` for verified delivery. A value of `bypassed` means the daemon skipped testing. The branch head has `reviewedCommit` as its parent. A failed snapshot that carries `reviewedCommit` means the change passed review and the branch holds it, but the job failed later, usually in testing (error kind `test`). Error kind `checks` means Work4Me's own checks kept failing after AC review, and `review` means the review never passed: its message names the uncovered criteria or the open blocking findings, and `error.details` holds `missingCriteria`, `coveredCriteria`, `openFindings`, `notes`, `findings`, `reviewFile` and `roundHistory`. For a Git fixture, `gitDelivered: true` still identifies a real branch, and `fixture: true` identifies simulated checks.

For AI-SDLC's Code stage, use the separate skill folder [`ai-sdlc-provider/`](../../ai-sdlc-provider/SKILL.md) instead of this raw protocol.

Report the job ID, branch, commit, and check outcomes. Leave checkout switches, pushes, and merges to the caller's explicit instructions.
