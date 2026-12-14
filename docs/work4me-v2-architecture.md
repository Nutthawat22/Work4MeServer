# Work4Me v2 architecture draft

**Status** — Proposed first implementation for one service account, one host and a shared local Git repository. The [v2 design](./work4me-v2-design.md) defines the caller contract. This draft proposes how the daemon can prove that a job satisfies it.

## Design review

The design has a testable release criterion. A caller submits a pinned revision through ACP, disconnects, and later switches a clean checkout to the exact commit that passed both suites. Three details affect whether that guarantee survives a disconnect or crash.

| Design question | Proposed decision | Check |
| --- | --- | --- |
| What does a retry identify? (§§3, 5–6) | Keep one logical job, result branch, event sequence and repair budget. An accepted retry creates a numbered attempt under that job. Persist the request ID and its acknowledgement together. | Replaying a retry after the daemon restarts returns the same attempt. Two different retry requests racing for the same failed job can start at most one attempt. |
| Who can write Git metadata? (§§2, 4, 7) | The Git executor is the only Work4Me component with write access to the shared Git directory. Agents can read revision data through the adapter and edit only the files assigned for that turn. The Git executor alone stages changes, commits and advances refs. | A worker edits and deletes tracked files and adds a new test. The feature commit captures all three changes and the caller's branch and index retain their original state. |
| When can a partial test run count? (§§5–7) | Group suite receipts by candidate and test execution. Promote to `tests_passed` only when both receipts belong to one execution with the same resolved configuration. Before that checkpoint, a retry starts both suites afresh. | Interrupt between receipts and restore a missing test service. The first receipt remains available for diagnosis and the next execution supplies both passing receipts. |

## Process and ownership boundaries

```text
ACP client ── stdio ── work4me acp ── private Unix socket ── work4me serve
                                                              ├─ SQLite + private job files
                                                              ├─ Git executor → shared repo, owned worktrees
                                                              ├─ OpenCode adapter → main and worker sessions
                                                              └─ Docker executor → disposable suite environments
```

Use one Python daemon with an asynchronous socket handler and one job runner. A service-account lock prevents a second daemon from claiming the same state directory. The runner claims the next queued attempt transactionally. Socket handlers can still accept jobs and stream progress while Git, agent and Docker operations run. Within the active job, the main agent may dispatch independent features up to the configured concurrency ceiling. A single integration path serializes changes to the result branch.

| Component | Interface and authority |
| --- | --- |
| ACP bridge | Handle `initialize`, `session/new` and the four job operations carried by `session/prompt`. Translate a single JSON text block into a socket request. Emit JSON receipts and events as ACP agent-message updates. Closing a turn or bridge releases its subscription. The daemon continues the job. |
| Job service and store | Validate requests, assign IDs, admit attempts, persist transitions, dispatch work and decide the verdict. A transition and its sequenced event share a SQLite transaction. Never hold that transaction open across external work. |
| OpenCode adapter | Give the main session the pinned brief, tree, diffs and test evidence. Receive a feature plan, assignments, review dispositions and completion annotations. Give each worker its feature ID, requirement references, starting SHA and workspace. Return session IDs, outputs and termination status to the runner. |
| Git executor | Resolve repository identity, manage owned resources, capture and integrate commits, and verify delivery using Git's view of the caller's repository. Every mutating call carries the job ID and its expected starting state. |
| Docker executor | Resolve the service-managed test profile and optional environment reference. Prepare isolated suite environments, execute the submitted argument arrays at the repository root, enforce timeouts and return observed receipts. |

Load daemon configuration at startup from `$XDG_CONFIG_HOME/work4me/work4me.env` with the design's home-directory fallback. Record effective model IDs and non-secret settings per job. Keep the socket, database, logs and worktree roots under service control. Run project tools with access to the assigned workspace and declared resources only. Enforce wall-time limits on planning and coding turns as well as suite runs. Keep provider credentials in the agent runtime and the Docker socket in the executor's control plane.

The OpenCode pilot reads per-installation provider and model settings from `opencode.json`. See the [supported providers and credential setup](../README.md#supported-opencode-providers).

## Admission and durable records

On submit, resolve the repository's Git common directory, verify the full base SHA names a commit, and retain the exact UTF-8 contents of the decoded Markdown strings. Compute the request fingerprint from the canonical repository identity, base SHA, document digests, command arrays in order, profile, environment reference, protocol version and optional prompt. Preserve the original submission as evidence. For a replay, consult the stored request before scheduling work. Equal inputs return the recorded job identity. Reusing a key for a different payload returns a conflict.

| Durable record | Minimum contents |
| --- | --- |
| Job and inputs | Job ID, canonical repository identity, immutable input snapshot and digest, result branch, public state, stage, latest verified checkpoint, current attempt and repair rounds used. |
| Request and attempt | Unique request ID in the service account's namespace, operation, fingerprint, job and attempt IDs, acknowledgement, attempt start/end and failure classification. Enqueue and record the acknowledgement atomically. |
| Plan, feature and review | Stable requirement and feature IDs, dependencies, acceptance checks, expected start SHA, feature ref and commit, review disposition, integrated SHA. Keep the final integrated review against the candidate's implementation and completed documents. |
| Resource and operation | Job-owned refs, paths, worktree registrations and executor IDs. For each mutation, record an operation ID, intent, precondition, expected outcome and observed outcome. |
| Test execution and suite receipt | Candidate SHA, execution ID, resolved image digest, non-secret profile settings and environment reference, suite, argv, timing, exit status and private redacted log reference. |
| Event and delivery | Monotonic sequence per job, timestamp, stage, message and optional feature or suite. The delivery receipt records branch, SHA, document paths, passing execution and cleanup verification. |

A new job enters `queued` with a null stage. Claiming it sets `running`. Success at delivery sets `complete`. A failure sets `failed` and records the stage, observed cause, checkpoint and retryability. To accept a retry, atomically check for a retryable failed job, create the attempt, move the job to `queued` and append its event. Check the request ID first so a duplicate can recover its acknowledgement in any state.

`status` reads the current job snapshot from any ACP session. `follow(jobId, afterSeq)` reads persisted rows in sequence order, waits for a change, and reads again from the last emitted sequence. Register the wakeup before checking for new rows, or use bounded polling, so an event committed between reading and waiting cannot strand a subscriber. Finish after emitting the terminal event for the observed attempt. A later retry continues the same job's sequence.

## From pinned source to tested commit

1. **Prepare and plan.** Record ownership intent before creating a unique `work4me/<jobId>` branch and integration worktree. Check path and ref collisions. The main agent reads the pinned source and identifies requirements from each document, preserving their original text. Store its feature graph, file overlaps and acceptance checks at `plan_recorded`. A conflict in requirements fails planning with the conflicting passages identified.
2. **Dispatch and capture.** Dispatch only features whose dependencies have landed. Record the feature's starting SHA and give its worker a private worktree at that revision. Expose workspace files to coding tools through an isolated mount with service-owned Git metadata outside the writable scope. On completion, stop its writers, capture the Git diff including eligible new files, and retain the feature commit under a job-owned ref. The main agent reviews the actual commit and can return it for correction.
3. **Integrate.** Use a detached integration worktree to assemble each accepted change. Record the intended new commit, verify that no checkout holds the result branch, then advance it with a compare-and-swap against its recorded head. Journal the observed head and feature disposition at `feature_integrated`. Route conflicts back for reconciliation and review. An unexpected branch head blocks advancement and preserves the evidence.
4. **Finalize.** Review the integrated diff from the submitted base. Require a disposition for every required item. Write the annotated plan and spec to `.e2e/implement/plan.md` and `.e2e/implement/spec.md`. Commit them and advance the result branch with the same checks used for integration. Bind the final review and document digests to that SHA, verify the tree, and persist `candidate_committed`. Changes after finalization require a newly reviewed candidate.
5. **Test.** For each suite, materialize that SHA into a fresh disposable workspace with its declared fixtures and services. Resolve the execution configuration once for the pair. Record the actual command, image, timing, exit status and redacted output. Persist `tests_passed` only after validating both passing receipts for the current candidate. Test results live in service state so recording them preserves the tested SHA.
6. **Repair or fail.** On an evidenced code failure, send the failure and relevant output to the main agent. Allocate the next repair round and record its dispatch intent in one transaction under a unique `(jobId, round)` key. A resumed dispatch consumes the same round. Review the repair, check changes to tests against the original requirement, finalize the new candidate, and rerun both suites. A code failure after the fifth repair is terminal. Setup and infrastructure failures preserve the candidate and budget for retry. Record an unclassified failure with its observed evidence for inspection.

## Delivery and recovery

At delivery, record intent for the tested SHA. Check the final review, completed documents, both receipts and expected branch head. Quiesce job-owned writers and remove only worktrees whose ownership and cleanliness the executor can verify. Preserve unexpected or dirty paths and report them in the failure. Remove the temporary feature refs after verifying integration. From the caller's repository, re-read the branch and inspect `git worktree list --porcelain` for any remaining job worktree or any checkout holding the result branch. Commit the result payload, `delivery_verified`, terminal event and `complete` together. The checkout guarantee applies at that observation.

On startup, quiesce surviving job-owned executors, then reconcile unfinished operations against Git and executor state. If the observed state matches the journaled outcome, record it. If it matches the recorded precondition, the operation can be retried. An ambiguous state fails with evidence for inspection. Resume queued jobs. Mark interrupted running attempts failed at the last verified checkpoint and expose retryability. A delivery already verified and committed remains complete.

| Verified checkpoint | Entry point for an accepted retry |
| --- | --- |
| `inputs_accepted` | Recheck the pinned source and inspect or create the recorded workspace before planning. |
| `plan_recorded` / `feature_integrated` | Verify refs and integrated head. Resume remaining features in fresh sessions using saved evidence. Inspect partial workspaces before reuse. |
| `candidate_committed` | Verify the candidate and document digests, then start a fresh sandbox execution. Honor an existing repair dispatch and its charged round when resuming an interrupted repair. |
| `tests_passed` | Verify the retained receipts and SHA, then retry delivery. A recorded, already removed worktree can be reconciled without running the suites again. |
| `delivery_verified` | Serve the stored terminal receipt. |

## First implementation slice

Build `work4me serve`, `work4me acp`, the socket protocol and the SQLite store first. Use a deterministic runner fixture so the first acceptance test can disconnect one ACP client after submission, replay the same request from a second client, follow from its cursor and observe a single job and ordered events.

Next, replace the fixture one boundary at a time. Exercise real Git delivery to a clean caller checkout, then OpenCode dispatch and review for independent and overlapping features, then Docker suites and repair accounting. At each boundary, interrupt the runner between an external effect and its database acknowledgement. For the full milestone, drive the job through ACP and assert that the caller's checked-out HEAD, the returned SHA and both passing suite receipt SHAs match. Ship the client-facing `SKILL.md` alongside the executable when these interfaces are implemented.

See the [application-stack testing plan](application-stack-testing.md) for the proposed service lifecycle, recovery checks and first benchmark.

## Decisions to validate

- **Agent isolation.** Prototype the OpenCode tool runner on a real linked worktree. Demonstrate revision inspection, creation of new files, and process-tree shutdown while keeping writable host Git metadata and provider secrets outside project tools. This determines the adapter's concrete mount and process layout.
- **Failure classification.** Agree on the per-profile signals that distinguish an assertion failure from a service startup or test harness failure. Use an observed, unclassified failure when the available signals are ambiguous.
- **Repository materialization.** Determine which repository features the first executor supports, particularly submodules and Git LFS. The full milestone needs a fixture representative of the intended first project so the tested tree matches what its caller will check out.
