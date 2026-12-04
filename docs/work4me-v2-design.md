# Work4Me v2 design

**Status** — Proposed design for a clean implementation. The commands, paths and job format below are proposed v2 interfaces.

## 1. What a completed job means

An external agent gives Work4Me a project, a pinned Git commit, a plan and a specification. Work4Me implements the features, reviews the integrated changes, and runs the project's unit and integration tests in a sandbox. For the first release, the caller and service share a local Git repository. A successful response gives the caller a branch it can immediately check out and the full commit SHA it will find there.

The service checks four conditions before reporting `complete`.

- The main agent has reviewed the integrated changes against the supplied plan and spec, and recorded the disposition of every required item.
- The result commit contains the implementation and the completed documents at `.e2e/implement/plan.md` and `.e2e/implement/spec.md`.
- Both required suites passed against that exact commit. Work4Me has persisted their execution records.
- The result branch resolves to that commit in the caller's repository. All job-owned worktrees have been released and Git reports the result branch is free for checkout.

For a caller with a clean checkout, the handoff is `git switch <branch>`, followed by `git rev-parse HEAD` if the caller wants to verify the SHA. The caller controls when to switch. Delivery does not depend on a remote, a PR, web-sdlc, or a human cleanup step.

## 2. Service and responsibilities

The proposed first implementation uses Python, SQLite, a private Unix-domain socket, an ACP stdio bridge, an OpenCode session adapter and a Docker test executor. A single service process owns the queue. Initially it executes one job at a time. One active job can still have several coding sessions running concurrently.

| Component | Responsibility |
| --- | --- |
| ACP bridge (`work4me acp`) | Speaks Agent Client Protocol to the caller over stdio. Forwards job operations to the service, returns receipts and streams events. It can exit while a job runs. |
| Service (`work4me serve`) | Owns job identity, immutable inputs, state transitions, checkpoints, events and retry accounting. It owns Git operations, sandbox execution and the final verdict. |
| Main agent | Reads the brief and the pinned source, chooses feature boundaries and the number of coding sessions, schedules work, reviews diffs, and assigns repairs. |
| Coding subagents | Each session receives a feature, relevant requirements, a starting revision and an isolated working directory. It implements the feature and its tests and reports changes and outstanding issues to the main agent. |
| Git and sandbox executors | Create and verify refs and worktrees, capture feature changes as commits, assemble the candidate, run actual commands against its SHA and release owned resources. |

Use a private socket accessible to the service account for the local release. Other workflows launch their own lightweight bridge and connect to the same daemon. The public integration is ACP. The local socket is an implementation detail. A later cross-machine release would need repository transfer or fetching, caller authentication and a fetchable result ref.

## 3. Job submission and feedback

The caller starts the bridge, performs ACP `initialize` and `session/new`, then sends one JSON object as a text block in `session/prompt`. The bridge parses the object directly. Only the implementation brief is routed to the main agent. This proposed encoding allows ordinary ACP clients to use the service through standard prompts and session updates.

### Example submission

```json
{
  "version": 1,
  "op": "submit",
  "requestId": "billing-184-build-1",
  "repository": "/srv/projects/billing",
  "baseCommit": "0123456789abcdef0123456789abcdef01234567",
  "planMd": "# Plan\nAdd invoice export and account search.",
  "specMd": "# Specification\nExport invoices as CSV. Search accounts by email.",
  "testProfile": "billing-ci",
  "unit": ["python", "-m", "pytest", "-q", "tests/unit"],
  "integration": ["python", "-m", "pytest", "-q", "tests/integration"],
  "testEnvRef": "billing-integration"
}
```

The caller sends the full Markdown documents inline. The service resolves the repository to its Git common directory, verifies the full base SHA identifies an available commit, and preserves the submitted bytes and their digests. An optional `prompt` field can supply implementation context. Conflicting requirements produce a planning failure with the conflict identified. The test profile names a server-configured sandbox environment. The two command arrays come from the job. The optional environment reference resolves on the service host.

| Operation | Caller-visible behavior |
| --- | --- |
| `submit` | Persist the job, then return `jobId`, `state` and event cursor. Repeating a request ID with identical inputs returns the original job. Different inputs under that ID produce a conflict. |
| `status` | Given a job ID, return the current state, stage, latest checkpoint, repair round, and the result or failure when present. Works from a fresh ACP session. |
| `follow` | Given a job ID and the last seen event sequence, replay later events, then stream new ones until terminal state or disconnect. Dropping the connection stops this subscription. |
| `retry` | Given a failed job ID and a new request ID, resume from its verified checkpoint when the failure is retryable. Duplicate retries return the same attempt. Changed requirements or base revision require a new submission. |

Each operation returns its structured payload as JSON text in an ACP agent-message update. The prompt turn then ends normally. A `follow` turn can emit several updates. Clients use the job's `state` for the outcome. They can deduplicate events by `(jobId, seq)`. Each persisted event includes sequence, time, stage and a human-readable message. Feature IDs and suite names are included when relevant. A lost submission acknowledgement is recoverable with the same request ID.

### Example terminal responses

```json
{
  "jobId": "j42",
  "state": "complete",
  "stage": "deliver",
  "checkpoint": "delivery_verified",
  "result": {
    "branch": "work4me/j42",
    "commit": "abcdef0123456789abcdef0123456789abcdef01",
    "documents": [".e2e/implement/plan.md", ".e2e/implement/spec.md"],
    "unit": "passed",
    "integration": "passed"
  }
}
```

```json
{
  "jobId": "j43",
  "state": "failed",
  "stage": "test",
  "error": {"kind": "setup", "message": "Test environment billing-integration is unavailable"},
  "checkpoint": "candidate_committed",
  "retryable": true,
  "repairRoundsUsed": 0
}
```

## 4. Workspace and feature lifecycle

1. **Prepare.** Allocate a stable job ID and a unique local result branch such as `work4me/j42`. Create the integration worktree from the pinned commit in a service-owned directory. Check for ref and path collisions. Record each owned path and ref so cleanup can identify it after a restart. The caller's checkout and index are outside the job workspace.
2. **Plan.** The main agent inspects the pinned tree, plan and spec. It records a feature list with stable IDs, requirement references, dependencies, likely shared files and acceptance checks. It chooses how many sessions to open within the configured concurrency limit. For example, an API contract may need to land before two independent consumers can work in parallel.
3. **Implement.** The service creates a private worktree at the recorded starting commit for each dispatched feature. The agent runtime confines a worker's writes to its workspace. The service captures each completed diff, including new files, as a feature commit. Git ref updates and integration stay service-owned. The service keeps a ref to accepted feature commits until delivery or deliberate disposal of the job.
4. **Review and integrate.** The main agent inspects the actual diff, tests and requirement coverage. It can return a feature for correction, split work or serialize changes that overlap. The service integrates accepted commits into the job branch in dependency order. A conflict returns the affected changes to the main agent for reconciliation and review. Only one operation advances the integration branch at a time.
5. **Finalize the candidate.** The main agent reviews the integrated diff from the input SHA. It writes completion annotations into copies of the two submitted documents, preserving the original requirements and recording feature IDs, changed paths and relevant test cases. The service commits those documents with the candidate before testing. Actual pass/fail receipts live in the job store so recording a pass cannot change the tested commit.

The service bounds concurrent sessions and wall time. These limits protect against a stuck planning or coding session. The main agent owns feature decomposition and dispatch within those limits. A worker's completion message is a request for review. The service records integrated work only after inspecting Git state.

## 5. Sandbox tests and the repair loop

Each project test profile identifies a reproducible runtime image, dependency preparation, any required test services, and suite timeouts. The job selects a profile and supplies separate unit and integration argument arrays. A service-side mapping resolves `testEnvRef` to a test-only env file. Projects can change a referenced test credential or restore a missing service and then retry the testing checkpoint.

1. Materialize a clean copy of the candidate SHA in a disposable sandbox. Run the commands from the repository root. Each suite starts from that revision with its declared fixtures and services. Generated files and test writes remain in the sandbox.
2. Give the sandbox only the selected test environment and the resources declared by its profile. Keep service model credentials, caller files, host Git credentials and the container runtime socket outside it. Apply the same workspace isolation to coding tools that execute project code. Record the resolved image, executed arguments, exit status, timing and redacted output under the job and candidate SHA.
3. An initial test run can be followed by **up to three code repair rounds per job**. On a reproducible code or assertion failure, the main agent gets the failing suite and relevant output, assigns the repair, reviews the change, integrates it and produces a new candidate. Refresh the completion documents where needed. Rerun both suites against the new SHA.
4. Charge a round when a code repair is dispatched and persist its number before starting work. A reconnect, duplicate retry or service restart cannot reset the count or charge the same round twice. After round three, a remaining code failure ends the job as `failed`, with the failing suite and a concise reason.
5. Classify failures using observed evidence. A missing environment reference, unavailable sandbox runtime or failed service startup is a setup or infrastructure failure. Preserve the candidate and repair count. An unclassified execution failure reports the observed error and checkpoint for inspection. An agent cannot declare the tests passed, skip a required suite, or silently weaken a failing test to satisfy the gate.

## 6. Durable state and recovery

The public states are `queued`, `running`, `failed` and `complete`. The stage is initially `null`, then takes one of `prepare`, `plan`, `implement`, `integrate`, `test` or `deliver`. Store the state transition and its progress event in one database transaction. Keep redacted logs in private job storage and put their references in the database.

| Last verified checkpoint | Evidence retained | What a retry does |
| --- | --- | --- |
| `inputs_accepted` | Original request, input digests, canonical repository identity and pinned SHA | Rechecks setup, then creates or reopens the job's recorded workspace. |
| `plan_recorded` or `feature_integrated` | Feature plan, feature refs, reviewed commits, integrated HEAD and remaining tasks | Resumes outstanding work from verified commits. A partially written worker directory is inspected before reuse. |
| `candidate_committed` | Candidate ref and SHA, document digests, active repair round | Recreates the sandbox and runs required suites on that SHA. |
| `tests_passed` | Passing receipts for both suites on the same SHA and resolved test configuration | Resumes delivery without repeating coding or tests. |
| `delivery_verified` | Branch, SHA, cleanup record and result payload | Returns the stored result on later queries or duplicate requests. |

Persist an operation's intent before external side effects, then record the observed outcome. On service startup, reclaim interrupted jobs and compare stored operations with Git refs, registered worktrees, sandbox executions and worker processes. Quiesce owned executors before reusing a workspace. Resume queued jobs normally. Mark interrupted active jobs `failed` with their last verifiable checkpoint and a retry message. Reconcile an already completed merge, cleanup or delivery before attempting it again. An uncertain external agent turn resumes from saved feature evidence in a fresh session.

Failure responses contain the stage, cause, message, checkpoint, and whether retry can make progress. A failed job has no successful delivery result. Preserve the committed evidence for diagnosis. A repair-budget failure is terminal for that job. A setup or cleanup failure can be retried after its cause is addressed.

## 7. Branch delivery

The result branch belongs to the job. The service remembers its expected head on every update and verifies it before advancing or releasing the branch. This protects both the caller's work and the test evidence if another local process moves a ref.

1. Record a delivery intent containing the tested SHA. Verify that the branch still resolves to it, both suite receipts passed for it, and the completed documents exist in its tree.
2. Stop all job-owned writers. Verify ownership and cleanliness before removing the job's feature and integration worktrees. Preserve a dirty or unexpected worktree, fail delivery and identify the path and cause. A retry may skip a worktree whose recorded removal already completed.
3. Query Git again from the caller's repository. Check the branch ref and SHA, confirm all recorded job worktrees are gone, and verify through `git worktree list --porcelain` that no worktree holds the result branch. Clean up temporary feature refs after their commits are safely integrated. Never switch the caller's branch as a delivery probe.
4. Persist the receipt, terminal event and `complete` state together. If cleanup or verification fails, return `failed` at the delivery stage with the tested checkpoint. Once the issue is resolved, retry cleanup and verify the same SHA. A changed candidate requires fresh test evidence.

The checkout guarantee is measured at the time of handoff. A caller's unrelated local changes can still prevent Git from switching its own checkout. The end-to-end acceptance test uses a clean caller checkout and performs the actual switch.

## 8. Configuration and repository outputs

The proposed service config is `$XDG_CONFIG_HOME/work4me/work4me.env`, defaulting to `~/.config/work4me/work4me.env`. It selects the agent runtime, orchestrator and coding models, provider connection settings, concurrency ceiling and timeouts. Proposed model keys are `WORK4ME_ORCHESTRATOR_MODEL` and `WORK4ME_CODING_MODEL`. Validate configuration at daemon startup. Record model IDs and effective non-secret settings with each job.

Keep sandbox profiles and test env references in service-managed configuration. The service account resolves them at execution time. The external client's `SKILL.md` must give the config path, daemon and bridge launch commands, request format, events, recovery operations, and the condition for trusting a result. Ship the guide with the v2 executable.

| Location | Contents |
| --- | --- |
| Returned branch | Implementation, project tests, `.e2e/implement/plan.md` and `.e2e/implement/spec.md`. |
| Service state directory | SQLite job and event records, input snapshots, checkpoint identifiers, feature review records, redacted test logs and delivery receipts. |
| Job work directory | Temporary integration and worker worktrees. Successful delivery releases them. Failed jobs retain the owned resources needed for a safe retry. |

## 9. Build sequence and acceptance

| Increment | Deliverable and acceptance check |
| --- | --- |
| Service and ACP | Start the daemon and connect two independent bridges. Submit a job, disconnect and reconnect, retrieve its state, replay events, and repeat the submission without creating another job. |
| Git lifecycle | Drive preparation and delivery with a deterministic fixture. Create a branch from a pinned SHA while the caller is on another branch. Verify generated documents, remove worktrees and switch to the returned SHA from the caller checkout. |
| Agent orchestration | Wire the main agent and coding runtime. Exercise two independent features and one overlapping-file case. Inspect feature assignments, reviews and the integrated diff. The caller supplies no worker count. |
| Sandbox and repair | Run real unit and integration commands. Exercise a passing candidate, a repair that passes, three exhausted repairs, and a missing environment corrected before retry. Verify counters, checkpoint choice and receipt SHAs. |
| Full service milestone | Submit one two-feature job through ACP against a disposable shared repo using the configured agent runtime and real sandbox. Observe feature delegation, review, passing suites and completed documents. From the original clean checkout run `git switch <returned-branch>` and assert `HEAD == returned SHA == tested SHA`. |
| Recovery checks | Interrupt after integration, after a passing test receipt, and during cleanup. Repeat a submission and a retry across reconnects. A deliberately dirty owned worktree must block success and retain its contents. Retrying delivery after resolving it must preserve the tested SHA and avoid another test run. |

The first release targets the same-host, shared-repository workflow. Cross-machine Git delivery and a web-sdlc adapter are separate integrations. Both can use the branch-and-SHA result once they define how the caller obtains that exact revision.
