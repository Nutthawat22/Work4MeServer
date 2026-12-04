# Work4Me v2

Work4Me is designed to take a pinned commit, a plan and a specification, and return a local branch whose commit passed review and both test suites. See the [design](docs/work4me-v2-design.md) and the [architecture](docs/work4me-v2-architecture.md).

## Status

The daemon, ACP bridge, and SQLite job store are implemented. The `fixture` runner simulates every stage. The opt-in `git-fixture` publishes a real document-only commit and simulates coding and tests. The `opencode` pilot adds one coding session, a separate review, and real command execution in Node containers before branch delivery.

## Run

On Linux with `uv`, Python 3.12 or newer, and Git, run the installer once from the project directory.

```sh
./scripts/install-work4me
```

The installer prints the executable's full path. It installs from this checkout in editable mode, so source changes take effect the next time you launch the command. Keep the checkout in place while using the installed command.

Start the daemon from any directory and leave it running. Press Ctrl+C to stop it.

```sh
work4me serve --runner fixture
```

Use `work4me serve --runner git-fixture` to exercise Git delivery against a test repository. The runner builds the commit with a temporary Git index and publishes a local `work4me/<jobId>` branch. A successful publication includes `"gitDelivered": true`. It verifies the branch is free to check out, and an existing branch pointing elsewhere blocks delivery. Use `fixture` for a simulation with zero Git writes.

Neither fixture runner needs a model provider.

### Run with OpenCode

The pilot needs OpenCode on the daemon's PATH, Bubblewrap, Docker, and a provider login in OpenCode. Select a model listed by `opencode models`.

```sh
docker pull node:22-bookworm-slim
WORK4ME_CODING_MODEL=openai/gpt-5.6-sol work4me serve --runner opencode
```

Work4Me uses the local OpenCode `auth.json` by default. Set `WORK4ME_OPENCODE_AUTH` to an absolute path for a separate credential file. An optional `WORK4ME_ORCHESTRATOR_MODEL` selects a different review model. Use a separate `WORK4ME_STATE_DIR` if you run the pilot alongside an existing fixture service and point the ACP bridge at its socket.

Use `"testProfile": "node-npm"` with a root `package.json` and `package-lock.json`. The pilot installs locked dependencies with lifecycle scripts disabled, then runs the two submitted commands in fresh containers without network access. Set `WORK4ME_NODE_IMAGE` to override the local Node image. The pilot uses one implementation session at a time and can revise rejected changes twice before testing. It requires a checkout without symbolic links. A retry reuses the reviewed candidate and reruns both checks if the previous attempt failed during testing.

Configure your ACP client with `work4me` as the executable and `acp` as its argument. Use the installed executable's full path if the client has a different `PATH`. The client launches this command and communicates over stdin and stdout.

```sh
work4me acp
```

The daemon creates its state directory on first start. The daemon and bridge default to the same socket at `${XDG_STATE_HOME:-$HOME/.local/state}/work4me/work4me.sock`. To keep the runner selection across launches, set `WORK4ME_RUNNER=fixture` in the settings file and start with `work4me serve`.

### Settings

Settings come from `${XDG_CONFIG_HOME:-$HOME/.config}/work4me/work4me.env` as `KEY=VALUE` lines. `WORK4ME_*` environment variables override the file. `serve --runner` overrides `WORK4ME_RUNNER` from either source.

| Key | Default | Meaning |
| --- | --- | --- |
| `WORK4ME_RUNNER` | required unless `--runner` is passed | `fixture`, `git-fixture`, or `opencode` |
| `WORK4ME_STATE_DIR` | `$XDG_STATE_HOME/work4me` | Database, lock and default socket. Created with mode 0700 |
| `WORK4ME_SOCKET` | `<state dir>/work4me.sock` | Private daemon socket, mode 0600. Its directory must not be writable by other users |
| `WORK4ME_ORCHESTRATOR_MODEL`, `WORK4ME_CODING_MODEL` | unset | Optional OpenCode review model and required coding model, respectively |
| `WORK4ME_OPENCODE_AUTH` | OpenCode's user data directory | Optional credential file for the OpenCode runner |
| `WORK4ME_NODE_IMAGE` | `node:22-bookworm-slim` | Local Docker image for Node checks |
| `WORK4ME_MAX_SESSIONS` | `4` | Concurrency ceiling, recorded on each attempt |
| `WORK4ME_FIXTURE_STEP_DELAY` | `0.05` | Seconds between fixture steps |
| `WORK4ME_LOG_LEVEL` | `INFO` | Log level for stderr logging |

## Protocol

Set `repository` to the absolute path where you want the result branch to appear. Work4Me creates its own isolated checkouts for implementation and testing, then publishes `work4me/<jobId>` back into the submitted repository after the checks pass. Your active checkout stays in place. Each independent clone has its own branches.

The caller sends one JSON object as the text of a `session/prompt`. The four operations are:

```json
{"version": 1, "op": "submit", "requestId": "…", "repository": "/abs/path", "baseCommit": "<full sha>",
 "planMd": "…", "specMd": "…", "testProfile": "…", "unit": ["…"], "integration": ["…"],
 "testEnvRef": "… (optional)", "prompt": "… (optional)"}
{"version": 1, "op": "status", "jobId": "j1"}
{"version": 1, "op": "follow", "jobId": "j1", "afterSeq": 0}
{"version": 1, "op": "retry", "requestId": "…", "jobId": "j1"}
```

Every reply payload arrives as an `agent_message_chunk`, and its text is one JSON object followed by a newline. A `type` field identifies the payload:

- `event`: one persisted job event, sent only by `follow`. Deduplicate events by `(jobId, seq)`.
- `ack`: the reply to `submit` or `retry`. It carries `jobId`, `attempt`, `cursor` and `duplicate`. `cursor` is the sequence number of the acceptance event. `state` is the job's current state.
- `job`: a status snapshot. `follow` ends with one, described below.
- `error`: a request failed, with a `code` and `message`. No job state changed, except for `outcome_unknown`. That code means the connection dropped after the request was sent, so a `submit` or `retry` may have been applied. Repeat it with the same `requestId` to get the result. `service_unavailable` means the daemon could not be reached and nothing was sent.

The turn then ends with `stopReason: "end_turn"`. A `session/cancel` sent during `follow` ends the subscription and the turn ends with `cancelled`. The job keeps running.

`follow` watches the job's current attempt. It ends after emitting that attempt's terminal event, even if another client's retry has already started the next attempt. In that case the final snapshot describes the watched attempt and carries `supersededByAttempt`. To watch the next attempt, follow again from the returned `cursor`.

The bridge reads only the socket path and log level from the configuration, so settings meant for the daemon never stop it from starting. `--socket` skips the config file entirely.

### Fixture control

For tests, a job's `prompt` can contain a line like this:

```text
work4me-fixture: {"failBefore": "tests_passed", "kind": "setup", "retryable": true, "attempts": [1], "stepDelay": 0.1}
```

## Test

```sh
uv run --locked pytest
```

This command smoke-tests the daemon and bridge without setting up an ACP client.

```sh
uv run --locked pytest -q tests/test_acceptance.py -k submission_survives_disconnect
```
