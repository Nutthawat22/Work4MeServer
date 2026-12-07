# Work4Me v2

Work4Me is designed to take a pinned commit, a plan and a specification, and return a local branch whose commit passed review and both test suites. See the [design](docs/work4me-v2-design.md) and the [architecture](docs/work4me-v2-architecture.md).

External agents and pipelines that drive the daemon directly can load [skills/work4me/SKILL.md](skills/work4me/SKILL.md) for the ACP contract and job workflow. AI-SDLC uses the separate [`ai-sdlc-provider/`](ai-sdlc-provider/SKILL.md) skill instead, described under "Use as the AI-SDLC Code implementer".

## Status

The daemon, ACP bridge, and SQLite job store are implemented. The `fixture` runner simulates every stage. The opt-in `git-fixture` publishes a real document-only commit and simulates coding and tests. The `opencode` pilot adds a coding session, a separate review of every acceptance criterion, then Work4Me's own checks and real command execution in Node containers before branch delivery.

## Run

### Install uv

Work4Me installs with [uv](https://docs.astral.sh/uv/). Install it as your own user, not with `sudo`, so it lands in `~/.local/bin`:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Without `curl`, use `wget -qO- https://astral.sh/uv/install.sh | sh`. Open a new terminal, or run `export PATH="$HOME/.local/bin:$PATH"` in the current one, then check that it works:

```sh
uv --version
```

If the command is not found, `~/.local/bin` is not on your `PATH`. Run `uv tool update-shell` and open a new terminal. You don't need to install Python separately: when the system Python is older than 3.12, uv downloads a suitable one for Work4Me. Avoid the distribution's `uv` package or `pip install uv` into the system Python; they are often outdated or end up off `PATH`. Update uv later with `uv self update`. For other installation methods, see the [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/).

### Install Work4Me

On Linux with uv and Git, run the installer once from the project directory.

```sh
./scripts/install-work4me
```

The installer prints the executable's full path. It installs from this checkout in editable mode, so source changes take effect the next time you launch the command. Keep the checkout in place while using the installed command.

It also runs `work4me init`, which creates `work4me.env` and `opencode.json` in `${XDG_CONFIG_HOME:-$HOME/.config}/work4me/` from commented templates, with mode 0600. It never replaces an existing file, so you can run the installer again after an update. It then checks the `opencode` runner's prerequisites and prints the remaining steps, including the AI-SDLC registration for this checkout. The template's `opencode.json` holds a placeholder API key, and the daemon refuses to start until you replace it or remove `apiKey` and set `WORK4ME_OPENCODE_AUTH`. Run `work4me init --config /path/to/work4me.env` to create the files somewhere else.

Start the daemon from any directory and leave it running. Press Ctrl+C to stop it.

```sh
work4me serve --runner fixture
```

Use `work4me serve --runner git-fixture` to exercise Git delivery against a test repository. The runner builds the commit with a temporary Git index and publishes a local `work4me/<jobId>` branch. A successful publication includes `"gitDelivered": true`. It verifies the branch is free to check out, and an existing branch pointing elsewhere blocks delivery. Use `fixture` for a simulation with zero Git writes.

Neither fixture runner needs a model provider.

### Run with OpenCode

The pilot needs OpenCode on the daemon's PATH, Bubblewrap, and Docker. The installer creates these files in `${XDG_CONFIG_HOME:-$HOME/.config}/work4me/`; edit them to give your installation its own provider settings.

`work4me.env`

```dotenv
WORK4ME_RUNNER=opencode
```

`opencode.json`

```json
{
  "model": "openai/gpt-5",
  "provider": {
    "openai": {
      "options": {
        "apiKey": "replace-with-your-api-key"
      }
    }
  }
}
```

Replace the model ID with one available to your account. For other provider IDs and custom endpoints, see [Supported OpenCode providers](#supported-opencode-providers).

Keep any file containing API keys private (`chmod 600`) and outside submitted repositories. To keep credentials in a separate OpenCode `auth.json`, omit `apiKey` above and set `WORK4ME_OPENCODE_AUTH` in `work4me.env` to the file's absolute path. For API-key authentication, that file uses the format `{"openai":{"type":"api","key":"replace-with-your-api-key"}}`, with the provider ID as the key.

```sh
docker pull node:22-bookworm-slim
work4me serve
```

For a portable setup, put both files in a directory of your choice and run `work4me serve --config /path/to/work4me.env`. Work4Me looks for `opencode.json` beside the selected settings file. `WORK4ME_OPENCODE_CONFIG` can point to a different file using an absolute path or a path relative to `work4me.env`. Restart the daemon after changing provider or model settings.

`WORK4ME_CODING_MODEL` overrides the JSON `model`. The review session uses the coding model by default. Set `WORK4ME_ORCHESTRATOR_MODEL` to select a different review model. If you launch the pilot alongside another Work4Me service, set a separate `WORK4ME_STATE_DIR` and point your ACP bridge at its socket.

When no Work4Me OpenCode JSON file is present, `WORK4ME_CODING_MODEL` selects the model and Work4Me uses the device's OpenCode `auth.json` unless you specify `WORK4ME_OPENCODE_AUTH`. With a Work4Me OpenCode JSON file, the runner uses the configured provider settings and any explicitly selected credential file.

Use `"testProfile": "node-npm"` with a root `package.json` and `package-lock.json`. The pilot installs locked dependencies with lifecycle scripts disabled, then runs the two submitted commands in fresh containers without network access. Set `WORK4ME_NODE_IMAGE` to override the local Node image. The pilot uses one implementation session at a time. It requires a checkout without symbolic links.

A job runs in this order. Testing starts only after the review has approved every acceptance criterion.

1. **Implement and check acceptance criteria.** The implementer edits the checkout, then a separate read-only review checks the staged change against the plan and every AC in the spec. The AC check passes when the review's `COVERED:` line names every AC in the spec, even if the reviewer rejects the change for other reasons, such as how the tests are written. Those other findings stay in the review file, in the committed `.e2e/implement/` record, and in the result's `reviewVerdict` and `reviewFile`. A review that leaves any AC uncovered goes back to the implementer, even if it approves. A spec without AC IDs needs the reviewer's approval. There are 3 review rounds per attempt. If an AC is still uncovered after the third, the attempt fails with error kind `review` and nothing is published.
2. **Commit the reviewed change.** Work4Me publishes the approved change to `work4me/<jobId>` as commit 1.
3. **Test.** On a checkout of commit 1, Work4Me regenerates `package-lock.json` if `package.json` changed (the coding agent has no shell, so it edits only `package.json`). If npm cannot resolve peer dependencies, it retries with `--legacy-peer-deps` and says so in the check report. Then it installs the locked dependencies and runs the two submitted commands. A failure goes back to the implementer with the output in a check-fix turn, up to 3 per attempt. If the checks still fail, the attempt fails with error kind `checks`. Once they pass, the final tests run both commands again in fresh checkouts. A failure there is error kind `test`.
4. **Commit the tested change.** When the final tests pass, `work4me/<jobId>` moves to commit 2 on top of commit 1. Commit 2 holds the regenerated lock file and any check fixes, or is an empty commit recording the passed tests when nothing changed.

If testing fails, `work4me/<jobId>` keeps commit 1 for a person to read. A retry starts testing from commit 1 without implementing or reviewing again. The state folder keeps the last review and check report as `<jobId>-attempt-<n>-review.md` and `<jobId>-attempt-<n>-checks.md`. Each OpenCode session may run for up to 60 minutes.

Configure your ACP client with `work4me` as the executable and `acp` as its argument. Use the installed executable's full path if the client has a different `PATH`. The client launches this command and communicates over stdin and stdout.

```sh
work4me acp
```

The daemon creates its state directory on first start. The daemon and bridge default to the same socket at `${XDG_STATE_HOME:-$HOME/.local/state}/work4me/work4me.sock`. To keep the runner selection across launches, set `WORK4ME_RUNNER=fixture` in the settings file and start with `work4me serve`.

### Supported OpenCode providers

Work4Me uses the provider catalog and configuration syntax of your installed OpenCode version. These are common API-key providers. Use the provider ID as the JSON provider key and as the prefix in `model`. For the full catalog and provider-specific requirements, see the [OpenCode v1 provider directory](https://opencode.ai/v1/docs/providers/) or the [OpenCode v2 provider guide](https://opencode.ai/docs/providers/).

| Provider | ID |
| --- | --- |
| OpenAI | `openai` |
| Anthropic | `anthropic` |
| Google Gemini API | `google` |
| OpenRouter | `openrouter` |
| OpenCode Zen and Go | `opencode` and `opencode-go` in v1 |
| Groq | `groq` |
| Mistral AI | `mistral` |
| DeepSeek | `deepseek` |
| xAI | `xai` |
| Together AI | `togetherai` |

For a custom OpenAI-compatible endpoint, including Ollama, LM Studio, vLLM, or a hosted gateway, set its base URL and list its model IDs in the provider entry. In OpenCode v1, use `provider`, `npm: "@ai-sdk/openai-compatible"`, and `options.baseURL` for a Chat Completions endpoint. In v2, use `providers`, `package`, and `settings.baseURL`. Choose a chat model that supports tool calls for implementation. [OpenCode v1 custom provider setup](https://opencode.ai/v1/docs/providers/#custom-provider) · [OpenCode v2 custom provider setup](https://opencode.ai/docs/providers/#custom)

For a built-in account sign-in such as ChatGPT or GitHub Copilot, complete the sign-in in OpenCode and select the resulting `auth.json` with `WORK4ME_OPENCODE_AUTH`. Cloud services such as Azure OpenAI, Amazon Bedrock, and Google Vertex AI may need endpoint, region, project, or additional credential settings. Work4Me clears the host environment and runs OpenCode without external plugins, so host-only environment variables, credential files, and plugin-based sign-ins are unavailable inside the runner. [OpenCode provider authentication and cloud setup](https://opencode.ai/docs/providers/)

### Settings

Settings come from `${XDG_CONFIG_HOME:-$HOME/.config}/work4me/work4me.env` as `KEY=VALUE` lines. `WORK4ME_*` environment variables override the file. `serve --runner` overrides `WORK4ME_RUNNER` from either source.

| Key | Default | Meaning |
| --- | --- | --- |
| `WORK4ME_RUNNER` | required unless `--runner` is passed | `fixture`, `git-fixture`, or `opencode` |
| `WORK4ME_STATE_DIR` | `$XDG_STATE_HOME/work4me` | Database, lock and default socket. Created with mode 0700 |
| `WORK4ME_SOCKET` | `<state dir>/work4me.sock` | Private daemon socket, mode 0600. Its directory must not be writable by other users |
| `WORK4ME_CODING_MODEL` | `model` from Work4Me's OpenCode JSON | Coding model in `provider/model` format |
| `WORK4ME_ORCHESTRATOR_MODEL` | coding model | Review model in `provider/model` format |
| `WORK4ME_OPENCODE_CONFIG` | `opencode.json` beside `work4me.env`, if present | Provider and model settings for the OpenCode runner |
| `WORK4ME_OPENCODE_AUTH` | Device's OpenCode `auth.json` when no Work4Me OpenCode JSON is present | Absolute path to an OpenCode credential file |
| `WORK4ME_NODE_IMAGE` | `node:22-bookworm-slim` | Local Docker image for Node checks |
| `WORK4ME_MAX_SESSIONS` | `4` | Concurrency ceiling, recorded on each attempt |
| `WORK4ME_FIXTURE_STEP_DELAY` | `0.05` | Seconds between fixture steps |
| `WORK4ME_LOG_LEVEL` | `INFO` | Log level for stderr logging |

## Protocol

Set `repository` to the absolute path where you want the result branch to appear. Work4Me creates its own isolated checkouts for implementation and testing, then publishes `work4me/<jobId>` back into the submitted repository. With the `opencode` runner, the branch gets the reviewed commit as soon as the review approves, and a second commit once the final checks pass. Your active checkout stays in place. Each independent clone has its own branches.

The caller sends one JSON object as the text of a `session/prompt`. The five operations are:

```json
{"version": 1, "op": "submit", "requestId": "…", "repository": "/abs/path", "baseCommit": "<full sha>",
 "planMd": "…", "specMd": "…", "testProfile": "…", "unit": ["…"], "integration": ["…"],
 "testEnvRef": "… (optional)", "prompt": "… (optional)"}
{"version": 1, "op": "status", "jobId": "j1"}
{"version": 1, "op": "follow", "jobId": "j1", "afterSeq": 0}
{"version": 1, "op": "retry", "requestId": "…", "jobId": "j1"}
{"version": 1, "op": "cancel", "jobId": "j1"}
```

`cancel` stops a queued or running job. It replies with the job snapshot once the job is terminal. The attempt fails with error kind `cancelled` and stays retryable. A job that has already finished is returned unchanged.

Every reply payload arrives as an `agent_message_chunk`, and its text is one JSON object followed by a newline. A `type` field identifies the payload:

- `event`: one persisted job event, sent only by `follow`. Deduplicate events by `(jobId, seq)`.
- `ack`: the reply to `submit` or `retry`. It carries `jobId`, `attempt`, `cursor` and `duplicate`. `cursor` is the sequence number of the acceptance event. `state` is the job's current state.
- `job`: a status snapshot. `follow` ends with one, described below. Once a change has passed review and is on the branch, the snapshot carries `reviewedCommit`, even when the job later fails in testing. A completed result has `commit` (the branch head, the tested commit), `reviewedCommit` and `testedCommit`.
- `error`: a request failed, with a `code` and `message`. No job state changed, except for `outcome_unknown`. That code means the connection dropped after the request was sent, so a `submit` or `retry` may have been applied. Repeat it with the same `requestId` to get the result. `service_unavailable` means the daemon could not be reached and nothing was sent.

The turn then ends with `stopReason: "end_turn"`. A `session/cancel` sent during `follow` ends the subscription and the turn ends with `cancelled`. The job keeps running.

`follow` watches the job's current attempt. It ends after emitting that attempt's terminal event, even if another client's retry has already started the next attempt. In that case the final snapshot describes the watched attempt and carries `supersededByAttempt`. To watch the next attempt, follow again from the returned `cursor`.

The bridge reads only the socket path and log level from the configuration, so settings meant for the daemon never stop it from starting. `--socket` skips the config file entirely.

### Fixture control

For tests, a job's `prompt` can contain a line like this:

```text
work4me-fixture: {"failBefore": "tests_passed", "kind": "setup", "retryable": true, "attempts": [1], "stepDelay": 0.1}
```

## Use as the AI-SDLC Code implementer

[`ai-sdlc-provider/`](ai-sdlc-provider/SKILL.md) is a skill folder for AI-SDLC's external Code stage. Its launcher `bin/work4me-acp` runs `work4me ai-sdlc-acp`. That ACP agent accepts AI-SDLC's configure and status extension methods and its plain-text request. It submits one job, then puts the tested commit into the Code worktree. A job that fails after review leaves its reviewed change on `work4me/<jobId>` in the project's repository but delivers nothing to the worktree, and the status says so in `failed_phase`, `review_passed`, `reviewed_commit` and `review_branch`. In `commit` mode, the worktree's branch moves to one new commit. In `working_tree` mode, the change is applied uncommitted. `session/cancel`, SIGTERM, a closed stdin, and AI-SDLC's deadline all cancel the job.

Work4Me chooses its own checks. A root `work4me.json` such as `{"unit": ["npm", "test"], "integration": ["npm", "run", "build"]}` sets them per project. Otherwise they come from `package.json` scripts: `test:unit`, `test`, `typecheck`, `lint` or `build` for unit, and `test:integration`, `build`, `typecheck`, `lint` or `test` for integration, preferring a different script for each. The result record is written under `${XDG_STATE_HOME:-$HOME/.local/state}/work4me/ai-sdlc/`.

1. Run `./scripts/install-work4me`, fill in `opencode.json`, and keep `work4me serve` running with the `opencode` runner, as the same OS user as AI-SDLC. AI-SDLC launches the agent with only `HOME`, `PATH` and a few other variables. Keep the daemon on its default socket, or set `WORK4ME_SOCKET` in `~/.config/work4me/work4me.env`, which the agent also reads.
2. Register the folder in `~/.config/ai-sdlc/external_agents.yaml`, then propose and activate it with `ai-sdlc agents`:

   ```yaml
   providers:
     work4me:
       skill_dir: "/absolute/path/to/Work4MeServer/ai-sdlc-provider"
       bind: git
       roles: [implementer]
   ```

3. Set `agent_plugin: work4me` on the `implementer` profile in `~/.config/ai-sdlc/stage_profiles.yaml`.

The activation covers only this folder, so Work4Me source changes need no reactivation. Changing a file in `ai-sdlc-provider/` does.

## Test

```sh
uv run --locked pytest
```

This command smoke-tests the daemon and bridge without setting up an ACP client.

```sh
uv run --locked pytest -q tests/test_acceptance.py -k submission_survives_disconnect
```
