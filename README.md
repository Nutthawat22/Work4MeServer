# Work4Me v2

Work4Me takes a pinned commit, a plan and a specification, and publishes the reviewed implementation to a local Git branch. See the [HTML overview](docs/work4me-first-version.html), [design](docs/work4me-v2-design.md), and [architecture](docs/work4me-v2-architecture.md).

External agents and pipelines that drive the daemon directly can load [skills/work4me/SKILL.md](skills/work4me/SKILL.md) for the ACP contract and job workflow. AI-SDLC uses the separate [`ai-sdlc-provider/`](ai-sdlc-provider/SKILL.md) skill instead, described under "Use as the AI-SDLC Code implementer".

## Status

The daemon, ACP bridge, and SQLite job store are implemented. The `fixture` runner simulates every stage. The opt-in `git-fixture` publishes a real document-only commit and simulates coding and tests. The `opencode` pilot implements the change and reviews it against every acceptance criterion before publishing it.

**OpenCode testing runs by default.** Work4Me checks the reviewed implementation in Docker, gives OpenCode up to five repair turns, then runs both suites on the exact commit it delivers. Set `WORK4ME_OPENCODE_TESTS=false` to explicitly skip testing. In that mode the branch gets an empty second commit and both suites report `bypassed`.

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

The pilot needs OpenCode on the daemon's PATH and Bubblewrap. For the default testing path, start Docker. Before coding, Work4Me pulls `node:22-bookworm-slim` if missing and reuses the cached image on later jobs. For offline use, preload the image on the daemon host. The installer creates these files in `${XDG_CONFIG_HOME:-$HOME/.config}/work4me/`. Edit them to give your installation its own provider settings.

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
work4me serve
```

For a portable setup, put both files in a directory of your choice and run `work4me serve --config /path/to/work4me.env`. Work4Me looks for `opencode.json` beside the selected settings file. `WORK4ME_OPENCODE_CONFIG` can point to a different file using an absolute path or a path relative to `work4me.env`. Restart the daemon after changing provider or model settings.

`WORK4ME_CODING_MODEL` overrides the JSON `model`. The review session uses the coding model by default. Set `WORK4ME_ORCHESTRATOR_MODEL` to select a different review model. If you launch the pilot alongside another Work4Me service, set a separate `WORK4ME_STATE_DIR` and point your ACP bridge at its socket.

When no Work4Me OpenCode JSON file is present, `WORK4ME_CODING_MODEL` selects the model and Work4Me uses the device's OpenCode `auth.json` unless you specify `WORK4ME_OPENCODE_AUTH`. With a Work4Me OpenCode JSON file, the runner uses the configured provider settings and any explicitly selected credential file.

Use `"testProfile": "node-npm"` for ordinary npm projects. The pilot uses one implementation session at a time and requires a checkout without symbolic links. Submit both command arrays even while testing is bypassed.

By default, the OpenCode job runs in this order.

1. **Implement and check acceptance criteria.** A separate read-only review checks the staged change against the plan and spec. The AC check passes when the review's `COVERED:` line names every AC in the spec, even if the reviewer rejects the change for another reason. An AC marked `[obsolete` right after its ID, such as `AC-15 [obsolete; reason: ...]`, is cancelled: Work4Me does not require it, never lists it in `missingCriteria`, and tells the reviewer it is out of scope. A spec without active AC IDs requires the reviewer's approval. An open [blocking finding](#review-findings) fails the round even when every AC is covered. Work4Me sends review findings back to the implementer for up to three review rounds per attempt. If the gate still fails, the attempt ends with error kind `review` before branch publication.
2. **Publish the reviewed change.** Work4Me publishes commit 1 to `work4me/<jobId>` with the implementation and the `.e2e/implement/` record. The result preserves the reviewer's verdict and report path in `reviewVerdict` and `reviewFile`.
3. **Check, repair and deliver.** Run both commands on the staged tree. Send failures back to the coding agent, review source repairs and verify the candidate in fresh checkouts. Advance the branch only after both final suites pass.

The state folder keeps every review as `<jobId>-attempt-<n>-review-round-<r>.md`, and the last review of each attempt also as `<jobId>-attempt-<n>-review.md`. If a retry has a recorded reviewed commit, it resumes from that commit. Otherwise it continues from the code and review of the job's last review round. Each OpenCode session may run for up to 60 minutes.

When testing is enabled, the Node/npm path uses a root `package.json` and `package-lock.json` and defaults to the local Docker image `node:22-bookworm-slim`. Set `WORK4ME_NODE_IMAGE` to use a different image. Custom images and stack profile images must already be available locally. Work4Me synchronizes the lockfile as needed, installs locked dependencies with lifecycle scripts disabled, and runs both commands in offline containers. If npm reports a stale base lockfile, Work4Me regenerates it once before asking for code repairs. It retries lockfile generation and peer resolution failures during installation with `--legacy-peer-deps`.

For offline commands, a final failure is confirmed when the same suite fails twice with the same exit code and output. Different failures across clean runs require a retry. Failed checks and confirmed final-suite failures share a budget of five code repair turns per job. Each repair receives recent failures and diffs, and the next check runs the failing suite first. Work4Me stops after two turns with the same candidate and failure. Setup failures keep the candidate and budget for a retry. Read `repairRoundsUsed` in job status, the latest report in `<jobId>-attempt-<n>-checks.md`, and the job history in `<jobId>-check-history.md`. The reviewed commit stays on the branch until source repairs pass a read-only review and both final suites pass in fresh checkouts of the exact commit Work4Me delivers.

### Run a configured stack through ACP or AI-SDLC

Copy an [example profile](examples/profiles/) into an operator-controlled directory outside the project, update its repository allowlist and commit the [project inputs](docs/general-purpose-stack-support.md#phase-6-preflight) in the target repository.

```sh
WORK4ME_PROFILE_DIR=/etc/work4me/profiles uv run --locked work4me profiles check notes-api-v1 --repository /srv/work4me/notes
```

The checker reads the checkout's HEAD by default. Use `--commit` with a full SHA to check another revision. It inspects local images without pulling them or starting containers. The checker runs locally. It does not query the running daemon.

To enable submissions, set `WORK4ME_PROFILE_DIR` in the OpenCode daemon configuration, keep `WORK4ME_OPENCODE_TESTS=true` and restart the daemon. The profile must allow the repository's canonical Git common directory. Keep the directory outside all of its worktrees. Leave it unset to disable configured profiles.

AI-SDLC reads the profile and both commands from the root `work4me.json`. Direct ACP submissions can supply those three fields without the file. When the file exists, the submitted fields must match the pinned revision. Stack profiles reject `testEnvRef`. The daemon checks repository access and required npm scripts before queueing work. A changed or revoked profile blocks execution and retry. Submit a new request after correcting the configuration.

Read `result.verificationMode` in ACP or `verification_mode` in AI-SDLC status and delivery records. In `project` mode the project's own tests define coverage. In `independent` mode a registered verifier must also pass.

For a frontend and API, see [multiple HTTP applications](docs/general-purpose-stack-support.md#multiple-http-applications). The [notes web example](examples/profiles/notes-web-v1.json) starts PostgreSQL, prepares the schema, waits for the API and then starts the frontend. The project checks the form over HTTP. The [Chromium example](docs/general-purpose-stack-support.md#run-the-browser-example) fills it in a browser and verifies persistence after reload.

### Order benchmark through ACP and AI-SDLC

The opt-in `node-postgres` profile targets the [order retry API](docs/benchmarks/order-retry.md). It requires that fixture's schema, npm scripts, health endpoint and order contract. Use `node-npm` for offline checks or a configured profile for other HTTP applications.

From the Work4Me checkout, start an OpenCode daemon with the trusted benchmark directory outside the submitted project. Keep the verifier, reference solution and dependency manifests under daemon operator control.

```sh
docker pull node:22-bookworm-slim
docker pull postgres:16-alpine
WORK4ME_ORDER_BENCHMARK="$PWD/benchmarks/order-retry" uv run --locked work4me serve --runner opencode
```

Alternatively, set `WORK4ME_ORDER_BENCHMARK` to that absolute directory in the daemon's `work4me.env` and restart it. Keep testing enabled and omit `testEnvRef`. Use only the contents of [app/](benchmarks/order-retry/app/) as the target repository. Include these fields in the ACP submit request. For AI-SDLC, the same object belongs in the project's tracked [work4me.json](benchmarks/order-retry/app/work4me.json).

```json
{
  "testProfile": "node-postgres",
  "unit": ["npm", "test"],
  "integration": ["npm", "run", "test:integration"]
}
```

The unit suite runs offline. Each integration run gets a fresh internal Docker network, PostgreSQL database and API. Work4Me runs the submitted client, independently checks all six order criteria including an API restart, and verifies cleanup before delivery. An unsupported profile, disabled stack testing or named stack environment fails before coding. The adapter rechecks its selection against the pinned Git revision and refuses to deliver an unverified stack result. Its status and saved result include `checks.testProfile`, `tested_commit`, `test_execution_id` and `profile_digest`.

### Test receipts

Each staged check and final verification gets a separate execution ID. SQLite stores one receipt per completed suite in `suite_receipts`, including the staged Git tree or final commit, command, image ID, profile digest, environment reference, start time, elapsed milliseconds, exit code and bounded output. The digest covers the profile name, image ID and environment reference. Environment values are excluded. The daemon upgrades a version 1 database to version 2 on startup. Back up the state directory before upgrading if you need to run an older daemon again.

Successful tested jobs return `result.testProfile`, `result.testExecutionId` and `result.profileDigest`. Stack digests also cover the PostgreSQL image and verifier. Both final receipts must match the same attempt, execution, SHA, profile and submitted commands before Work4Me records success and again before it advances the branch. Missing or inconsistent evidence causes a retryable `verification` failure without a repair charge. Explicitly bypassed jobs omit the evidence fields.

For `node-npm`, to try a named test environment, submit `"testEnvRef": "billing"` and create `test-env/billing.env` beside the daemon's `work4me.env`. Put non-secret test values in that file as `KEY=VALUE` lines. Leave a required value blank to have Work4Me report the variable name as a retryable setup error. After supplying the value, retry the same job to reuse its reviewed commit. The daemon reads the file again on each attempt and passes it only to the offline suite containers. Work4Me masks literal environment values in suite output before saving receipts and reports. Use synthetic values because transformed or partial values may still appear.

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
| `WORK4ME_OPENCODE_TESTS` | `true` | Set to `false` to skip Docker checks and final tests |
| `WORK4ME_PROFILE_DIR` | unset | Absolute directory of operator-managed JSON stack profiles for preflight and OpenCode jobs. |
| `WORK4ME_ORDER_BENCHMARK` | unset | Absolute path to the trusted order benchmark. Enables `node-postgres` with testing turned on. |
| `WORK4ME_MAX_SESSIONS` | `4` | Concurrency ceiling, recorded on each attempt |
| `WORK4ME_FIXTURE_STEP_DELAY` | `0.05` | Seconds between fixture steps |
| `WORK4ME_LOG_LEVEL` | `INFO` | Log level for stderr logging |

## Protocol

Set `repository` to the absolute path where you want the result branch to appear. The `opencode` runner works in an isolated checkout and publishes `work4me/<jobId>` to the submitted repository as soon as the AC check passes. Your active checkout stays in place. Each independent clone has its own branches.

The caller sends one JSON object as the text of a `session/prompt`. The five operations are:

```json
{"version": 1, "op": "submit", "requestId": "…", "repository": "/abs/path", "baseCommit": "<full sha>",
 "planMd": "…", "specMd": "…", "testProfile": "…", "unit": ["…"], "integration": ["…"],
 "testEnvRef": "… (optional)", "prompt": "… (optional)", "resumeReview": false}
{"version": 1, "op": "status", "jobId": "j1"}
{"version": 1, "op": "follow", "jobId": "j1", "afterSeq": 0}
{"version": 1, "op": "retry", "requestId": "…", "jobId": "j1"}
{"version": 1, "op": "cancel", "jobId": "j1"}
```

**Continue earlier work with `resumeReview`.** The `opencode` runner saves the code and review of every review round in the submitted repository, under `refs/work4me/reviews/`. It keeps them until a job for that work is delivered, so they also survive a later failure in testing, a cancel or a daemon stop.

- Submit a new job with `"resumeReview": true` to start from the last saved round of any job with the same repository, `baseCommit` and `specMd`. The plan, prompt and commands may differ.
- Without a match, or without the field, the job starts from `baseCommit`.
- Saved code counts as unreviewed. The new job reviews the whole change and runs every test before delivery.
- A `retry` of the same job needs no field. It continues by itself.
- Restart a daemon that was running before this field existed. It rejects unknown fields.

**Cancel an acceptance criterion with `[obsolete`.** Put the marker right after the ID in `specMd`, as in `AC-15 [obsolete; reason: replaced by AC-20]` or `**AC-15** [obsolete]`. The ID then counts as cancelled everywhere in the specification.

`cancel` stops a queued or running job. It replies with the job snapshot once the job is terminal. The attempt fails with error kind `cancelled` and stays retryable. A job that has already finished is returned unchanged.

Every reply payload arrives as an `agent_message_chunk`, and its text is one JSON object followed by a newline. A `type` field identifies the payload:

- `event`: one persisted job event, sent only by `follow`. Deduplicate events by `(jobId, seq)`.
- `ack`: the reply to `submit` or `retry`. It carries `jobId`, `attempt`, `cursor` and `duplicate`. `cursor` is the sequence number of the acceptance event. `state` is the job's current state.
- `job`: a status snapshot. `follow` ends with one, described below. Once a change has passed review and is on the branch, the snapshot carries `reviewedCommit`, even when the job later fails. A completed OpenCode result has `reviewedCommit` and the branch head in both `commit` and `testedCommit`. The suite outcomes are in `result.unit` and `result.integration`. With the bypass active, both are `"bypassed"` and the `tests_passed` checkpoint records that no command ran.
- `error`: a request failed, with a `code` and `message`. No job state changed, except for `outcome_unknown`. That code means the connection dropped after the request was sent, so a `submit` or `retry` may have been applied. Repeat it with the same `requestId` to get the result. `service_unavailable` means the daemon could not be reached and nothing was sent.

The turn then ends with `stopReason: "end_turn"`. A `session/cancel` sent during `follow` ends the subscription and the turn ends with `cancelled`. The job keeps running.

Each review round reports coverage through `follow`. On a terminal review failure, `error.message` summarizes the failure and `error.details` includes `missingCriteria`, `coveredCriteria`, `reviewerVerdict`, the lead `findings`, `reviewFile` (the last review) and `roundHistory`, where each round names its own `reviewFile`, its `findings` with their status, and its new `notes`. `openFindings` and `notes` list what is left at the end. `check` is `blocking_findings` when every AC is covered and only a finding is open.

`follow` watches the job's current attempt. It ends after emitting that attempt's terminal event, even if another client's retry has already started the next attempt. In that case the final snapshot describes the watched attempt and carries `supersededByAttempt`. To watch the next attempt, follow again from the returned `cursor`.

The bridge reads only the socket path and log level from the configuration, so settings meant for the daemon never stop it from starting. `--socket` skips the config file entirely.

### Review findings

The `opencode` runner sorts what the reviewer reports into blocking findings and notes.

- **Blocking:** the change loses data, or breaks an active AC in normal use. Work4Me numbers these `F1`, `F2` and so on. An open one fails the round.
- **Note:** everything else, including bugs from before the change. Notes are saved in the review file and never fail a round.
- **Later rounds:** the reviewer first marks each open finding `fixed` or `not fixed`, then looks mainly at what changed since the last round. A finding without an answer counts as `not fixed`.
- **Retries:** findings and notes are saved with the code, so a retry or a `resumeReview` job keeps the same numbers. Its first round reviews the whole change again.

### Fixture control

For tests, a job's `prompt` can contain a line like this:

```text
work4me-fixture: {"failBefore": "tests_passed", "kind": "setup", "retryable": true, "attempts": [1], "stepDelay": 0.1}
```

## Use as the AI-SDLC Code implementer

[`ai-sdlc-provider/`](ai-sdlc-provider/SKILL.md) is a skill folder for AI-SDLC's external Code stage. Its launcher `bin/work4me-acp` runs `work4me ai-sdlc-acp`. That ACP agent accepts AI-SDLC's configure and status extension methods and its plain-text request. It submits one job, then delivers the result tree into the Code worktree. In `commit` mode, the worktree's branch moves to one new commit. In `working_tree` mode, the change is applied uncommitted. For a Code retry (`continueWorktree`), it submits a new job with `resumeReview`, so the job continues from the code and review the failed one saved. `session/cancel`, SIGTERM, a closed stdin, and AI-SDLC's deadline all cancel the job.

With testing explicitly disabled, `outcome: passed` means the reviewed change reached the Code worktree. AI-SDLC's separate Test stage is outside this bypass. A daemon job that fails after review leaves the reviewed change on `work4me/<jobId>` for inspection. The adapter reports `failed_phase`, `review_passed`, `reviewed_commit` and `review_branch`. A review failure also exposes the daemon's structured details as `error_details`.

The adapter requires a root `package.json` and `package-lock.json` and still selects commands for the job. A root `work4me.json` such as `{"unit": ["npm", "test"], "integration": ["npm", "run", "build"]}` sets them per project. Otherwise the adapter looks for scripts in order, using `test:unit`, `test`, `typecheck`, `lint` or `build` for unit, and `test:integration`, `build`, `typecheck`, `lint` or `test` for integration. It prefers a different script for each. The result record is written under `${XDG_STATE_HOME:-$HOME/.local/state}/work4me/ai-sdlc/`.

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

For a real Docker repair test, make sure the default Node image is available locally. This test scripts the agent responses and runs npm, both suites and Git delivery without a provider account.

```sh
WORK4ME_DOCKER_TEST=1 uv run --locked pytest -q tests/test_opencode_checks.py -k real_docker
```

The [order retry benchmark](docs/benchmarks/order-retry.md) exercises a Node API and PostgreSQL independently of the daemon. Run `python3 benchmarks/order-retry/run.py` to verify the original defect and two fresh runs of the reference fix.

The internal [Node and PostgreSQL stack supervisor](docs/application-stack-testing.md#phase-3-runtime-and-recovery) runs the benchmark in disposable containers and reconciles interrupted resources on daemon startup. Run `WORK4ME_DOCKER_TEST=1 uv run --locked pytest -q tests/test_stack.py` to exercise it.

The [stack repair control](docs/application-stack-testing.md#phase-4-repair-and-delivery) uses the OpenCode job runner with scripted agent responses. Run `WORK4ME_DOCKER_TEST=1 uv run --locked pytest -q tests/test_stack_repair.py` to verify setup retry, one repair, independent order checks and Git delivery on real Docker. This internal benchmark requires no model credentials.

Run `./scripts/test-stack` for the Docker acceptance tests, including ACP reconnect and AI-SDLC worktree delivery with scripted agent responses. The tests require Git, Bubblewrap, local Node and PostgreSQL images, and npm registry access.

For [browser acceptance](docs/general-purpose-stack-support.md#run-the-browser-example), build the operator image with `docker build -t work4me/chromium:node22-bookworm-v1 docker/browser` and run `./scripts/test-stack --browser`. This exercises real Chromium with a scripted coding agent.

Run `./scripts/test-stack --external-live` for the [external http-server project](docs/benchmarks/http-server.md). This opt-in test downloads a pinned public repository and calls the configured coding and review models, which may incur charges. It uses an isolated daemon and temporary Git repository. Only the local Node image is required for this stateless profile.

To run the [live benchmark](docs/application-stack-testing.md#phase-5-public-profile-and-validation), use the following command. It calls your configured model provider and may incur charges. The test uses a temporary daemon, state directory, socket and repository.

```sh
WORK4ME_LIVE_TEST=1 uv run --locked pytest -q -s tests/test_stack_acp.py -k live_order_benchmark
```
