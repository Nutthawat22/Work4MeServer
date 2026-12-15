# Application-stack integration testing

**Implementation and validation.** The existing `node-npm` runner already verifies a candidate in fresh Docker checkouts. Its integration command runs offline in a single container. Work4Me also supports an opt-in profile that exercises a running application and its dependencies while preserving the current job, review and delivery flow.

## What counts as a pass

The integration client must perform a real operation through the application, then verify the observable result. For the first fixture, create a record through HTTP, read it back through the API and verify that the expected row exists in a new database connection. Seed a known record and assert there is no data from earlier executions. Readiness checks, successful migrations, builds and container exit codes alone cannot establish this result.

The branch may advance from the reviewed commit only when the unit and integration receipts belong to the same candidate SHA and resolved profile, both final suites passed and cleanup was verified. A staged check can request a repair but cannot authorize delivery. Keep the existing five-turn budget across checks, repair reviews, final failures and retries.

## Integration points

| Current boundary | Planned change |
| --- | --- |
| `protocol.py` and `service.py` | Reuse the existing `testProfile`, `testEnvRef`, `unit` and `integration` fields. Validate profile selection before model work. Keep the current request fingerprint and duplicate-submit behavior. |
| `aisdlc.py` | Extend `Checks`, `discover_checks`, submission and result reporting. Preserve automatic script discovery for existing projects. Require explicit commands for a stack. |
| `opencode.py` | Route staged checks and final verification through the same suite executor. Keep dependency synchronization, review and repair decisions in the job runner. |
| New `profiles.py` and `stack.py` | Resolve a trusted profile, supervise resources, run probes and commands, and return structured outcomes. Keep Docker operations behind a small interface for deterministic tests. |
| `store.py`, `server.py` and `runner.py` | Persist execution intent and receipts, reconcile interrupted resources before new work, and propagate cancellation through cleanup. |

## Execution contract

1. Resolve profile settings, local image IDs and synthetic environment values once per attempt. Persist the non-secret profile digest and image IDs. A retry may pick up corrected settings and must run fresh suites when inputs change. Keep the submitted command arrays fixed throughout repairs.
2. Prepare locked dependencies before starting services. Keep registry access confined to dependency preparation. Unit tests retain their offline execution path. Give each process that can write files its own disposable copy of the staged tree or exact candidate and dependencies.
3. Persist a unique execution ID before creating resources. Include the daemon state identity, job, attempt and execution ID in ownership labels. Use an internal Docker network per integration execution. Expose services by network aliases only. Allow no host ports, shared data volumes, host networking, Docker socket, provider credentials or caller checkout mounts.
4. Start dependencies in order, probe readiness with deadlines, migrate and seed once, start the application and probe it from the test network. Run the submitted integration argv from the repository root. Bound each step and the entire run. Publish phase events through existing `follow` calls.
5. Capture bounded logs before teardown. Redact generated credentials and configured test values before writing events, reports, SQLite details or agent inputs. Include phase, service, command, elapsed time, exit status and evidence in the receipt. Staged runs use a tree identifier. Final runs use the candidate SHA.
6. Stop clients and application writers before dependencies. Remove owned containers, disposable data and network in reverse order on success, failure, timeout or cancellation. Verify removal before marking the execution clean. On daemon restart, reconcile pending intents against labels, including a crash between Docker creation and ID persistence. Preserve ambiguous resources for inspection and block affected delivery.
7. Repeat the entire integration lifecycle for every repair, final verification and confirmation run. Never reuse a running service or database across executions. Store both passing final receipts before recording `tests_passed`. Verify receipt identity again before publishing.

## Repair decisions

| Observation | Action |
| --- | --- |
| Missing image, missing environment, Docker failure, failed readiness probe or unavailable dependency | Return retryable setup failure with phase and service evidence. Preserve the candidate and budget. |
| Harness timeout, ambiguous migration failure or inconsistent failures across clean runs | Return a retryable diagnostic for inspection. Do not guess a code fix. |
| Explicit assertion failure from a healthy stack | Send sanitized evidence to the existing repair loop. Confirm final failures on a fresh stack before dispatch. |
| Failed repair review or repeated unchanged failure | Apply the existing review and stall rules. Never advance the reviewed branch. |
| Cancellation or failed cleanup | Stop execution, retain ownership evidence and reconcile before retry. Charge no additional repair. |

Use a fixture-specific structured assertion report with a stable test ID and failure category. Match the suite, test ID, category and exit status across confirmation runs. Keep timestamps, generated IDs and ports out of the comparison. Missing or malformed evidence cannot count as a pass. Test the classifier independently of Docker.

## First benchmark and profile

Use the original [order retry benchmark](benchmarks/order-retry.md). It exercises a Node/npm HTTP API and PostgreSQL without a browser, external account or public service. Phase 1 is implemented as a standalone Docker harness. Phase 2 shares the offline suite executor and persists staged and final receipts. Phase 5 exposes the following opt-in profile to ACP and AI-SDLC.

```json
{
  "testProfile": "node-postgres",
  "unit": ["npm", "test"],
  "integration": ["npm", "run", "test:integration"]
}
```

Direct ACP clients submit these fields with the usual pinned job. AI-SDLC reads them from the starting revision's root `work4me.json`. Existing files without a profile keep `node-npm`. Reject unsupported profiles, missing stack commands or disabled testing before implementation starts. Never silently downgrade a stack job to a build or bypass. This profile generates its own credentials and rejects `testEnvRef`.

The daemon owns the profile and Docker arguments. Start with a built-in manifest for Node 22 and PostgreSQL 16, resolved to local image IDs. Use a disposable database with synthetic credentials and a fresh data directory. Wait for a database query, run `npm run migrate` and `npm run seed`, then start `npm start` on `0.0.0.0:3000`. Require HTTP 200 from `http://api:3000/health` with a successful database query. Inject `DATABASE_URL` only into database consumers and `BASE_URL` into the HTTP client. Use a separate read-only database account for the independent benchmark verifier. Keep the expected results and verifier outside agent-editable files. Validate a starting budget of 30 seconds per readiness probe, 60 seconds per setup command, 230 seconds for the integration command and 450 seconds overall, with a separate bounded cleanup window. Reject arbitrary Compose files, build directives, mounts and network settings in project configuration.

## Phase 3 runtime and recovery

The internal [stack supervisor](../src/work4me/stack.py) accepts a fresh execution ID, resolved local image IDs and a disposable Git-free export containing locked dependencies. Each Node container copies its read-only input to private temporary storage. The database uses a 512 MiB temporary data directory. The API, setup commands and independent verifier have separate roles. Only the verifier receives read-only SQL access. The submitted client receives the API URL. The supervisor returns per-step outcomes after cleanup. The internal Phase 4 executor interprets these outcomes for repair and delivery.

Before creating a network, Work4Me records the Docker engine ID and an ownership token in SQLite. The token combines the state database identity, job, attempt and execution ID. Docker resources carry the token as the `work4me.stack` label. Cleanup checks names and labels, removes containers by ID before the network and verifies an empty inventory. Cleanup has a separate 30-second timeout. The daemon repeats unfinished cleanup under its state lock before reconciling interrupted jobs. A state database without pending stacks requires no Docker connection at startup.

If recovery fails, restore access to the original Docker engine and restart the daemon. For unexpected resources, inspect `docker ps -a --filter label=work4me.stack` and `docker network ls --filter label=work4me.stack` against the pending token. The daemon preserves the journal and refuses startup if it cannot establish ownership or verify cleanup. It does not remove resources by a shared name prefix.

Run the [supervisor tests](../tests/test_stack.py) with local Node 22 and PostgreSQL 16 images and npm registry access for dependency preparation.

```sh
WORK4ME_DOCKER_TEST=1 uv run --locked pytest -q tests/test_stack.py
```

The restart test injects a test executor into a separate daemon process, kills it after Docker creates the database but before the executor receives its ID, and restarts the daemon against the same state directory. It checks that the interrupted job is retryable and an unrelated container survives.

## Phase 4 repair and delivery

The [stack suite executor](../src/work4me/stack_suites.py) connects the order benchmark to the existing OpenCode job runner. The operator selects a trusted directory with `WORK4ME_ORDER_BENCHMARK`. The runner rejects a stack job before coding when the trusted benchmark is absent, testing is disabled or a named environment is requested.

The executor prepares a private verifier from the host's script, package manifest and lockfile once per attempt. These inputs stay outside the agent checkout. Unit tests run offline. Each staged check, confirmation and final integration run starts a new network, database and API. The submitted client must pass before the independent verifier runs. The verifier checks AC-1 through AC-5, restarts the API through the supervisor and checks AC-6 against the original order.

The [evidence classifier](../src/work4me/order_evidence.py) recognizes explicit verifier assertions and named Node TAP assertion failures. The supervisor probes the API again after a failed command. An unhealthy service, invalid report or ambiguous failure ends the attempt for inspection without charging another repair. Confirm final assertions by suite, exit code and stable failure ID across two fresh executions. A different failure requires a retry. An unchanged candidate with repeated identical failures still triggers the existing stall limit.

Each integration receipt records the PostgreSQL image ID, verifier digest, ordered step outcomes and timings, passed criteria and cleanup status. Delivery checks these in addition to the normal receipt pair and blocks if an execution for this job still needs cleanup. On retry, the runner reconciles leftover ownership records before preparing another stack.

Run the [repair controls](../tests/test_stack_repair.py) with the same prerequisites as Phase 3.

```sh
WORK4ME_DOCKER_TEST=1 uv run --locked pytest -q tests/test_stack_repair.py
```

The Docker control runs a scripted coding agent and reviewer with real Git, SQLite, npm, Node and PostgreSQL. It points the first readiness probe at a closed port, retries the reviewed commit, detects the in-memory implementation losing state after restart, applies one repair and compares both final receipt SHAs with the published branch. This exercises the job runner directly.

## Phase 5 public profile and validation

Follow the [daemon setup](../README.md#order-benchmark-through-acp-and-ai-sdlc). Selection is opt-in and specific to the order benchmark. The adapter defaults to `node-npm` when a project omits the profile. It compares the configured commands and profile with the pinned revision before submission. Duplicate requests replay the original job even after a profile is disabled.

The [ACP acceptance tests](../tests/test_stack_acp.py) pin baseline Git tree `aac92f1d6e337d0737e1217b7d004c69aad39e0b`. The scripted Docker lane exercises the public ACP daemon, reconnects through another client, and checks both durable receipts. It also drives the AI-SDLC provider's configure, prompt and status methods against a linked Code worktree. Commit mode creates a new commit, so the test compares the delivered tree with the daemon's tested tree.

**Live ACP result, December 14, 2026.** One run with `litellm/gpt-6-luna` for implementation and `litellm/gpt-6.2-sol` for review completed in 105.1 seconds from submission through reconnect and completion. All six independent criteria passed with zero test repair turns. Both receipts matched the published commit `5a9e1ff9d3606c85180e49b43247beaacec9a89d` in the disposable repository. Cleanup was verified. The test removed that repository afterwards. This is a single observation. The AI-SDLC delivery check used a scripted agent and the real provider bridge, Docker and Git.

## Implementation order and exit criteria

| Step | Deliverable | Evidence required before moving on |
| --- | --- | --- |
| 1. Establish the benchmark (verified) | Check in a minimal npm fixture, locked dependencies, migrations, seed, external verifier and known-good patch. | The untouched baseline fails the duplicate-order assertion while health and existing tests pass. The reference patch passes twice with fresh data. |
| 2. Extract suite execution (implemented for node-npm) | Introduce the profile interface and structured receipts. Route both current execution paths through it. | Existing offline tests and the real Docker repair test still pass. Reject mismatched SHA, profile or suite receipts. |
| 3. Supervise the stack (internal implementation) | Implement the Docker lifecycle, timeouts, ownership journal and restart reconciliation. | Run the reference patch on real Docker. Cancel during startup and during tests, kill the daemon after resource creation, then restart. Verify zero owned leftovers and an unrelated control container remains running. |
| 4. Connect repair and delivery (internal implementation) | Feed structured stack evidence into checks and final verification. Bind delivery to verified receipts. | Script a faulty implementation and one successful repair. Verify exactly one charge, an unchanged reviewed parent, fresh data on every run and matching final SHAs. Break readiness, correct setup and retry with zero extra charges. |
| 5. Expose and validate (verified) | Enable explicit profile selection through ACP and AI-SDLC, update client guidance and add an opt-in Docker test lane. | Submit the benchmark through ACP, reconnect and inspect receipts. Run through AI-SDLC and verify the delivered tree. Separately report a live OpenCode run, including model, elapsed time, repair count and outcome. |

The order benchmark remains opt-in. Disable new stack admissions if rollout fails, while retaining cleanup and recovery for existing executions. The [general-purpose stack plan](general-purpose-stack-support.md) describes the next milestones for onboarding independent projects, generalizing verification and supporting multiple services.
