# General-purpose application-stack testing

**Phases 6–10 implemented. Configured stacks are opt-in.** The [order benchmark](application-stack-testing.md) exercises independent verification. The [external http-server run](benchmarks/http-server.md) demonstrates onboarding through configuration and project tests.

## First release decision

Start with a Node/npm application, zero or one PostgreSQL service, optional setup commands and HTTP readiness. Support two verification modes. A project can run its existing integration command alone, or an operator can require an independent verifier as well. Both modes require the unit suite, integration command, final SHA checks and verified cleanup. Record which mode ran so callers can distinguish the two guarantees.

Keep `node-npm` and `node-postgres` compatible. Reserve those names. The latter continues to require all six order checks, including the API restart. Never turn it into a weaker generic profile. New profiles are opt-in. Do not add a third hardcoded application.

The first release excludes arbitrary Compose execution, project Docker builds, external shared databases, production credentials, browser automation and cross-machine deployment. Phase 10 adds multiple HTTP applications and an optional isolated Chromium client. Other language runtimes require their own dependency preparation and isolation tests.

## What a project supplies

Keep ACP version 1 and the existing submit fields. Place the following object in a project's tracked root `work4me.json` for AI-SDLC, or include the same three fields in an ACP submit request. The CLI checks this file before rollout. Direct ACP requests can omit the file. If present, its profile and commands must match the request.

```json
{
  "testProfile": "notes-api-v1",
  "unit": ["npm", "test"],
  "integration": ["npm", "run", "test:http"]
}
```

The adapter reads the selected profile and commands again from the pinned revision, including carried changes. The daemon resolves the profile by name and authorizes it against the canonical Git common directory. A missing profile, denied repository, absent command or disabled stack testing fails before model work. Never fall back to script discovery for an explicit invalid configuration. Preserve the current default for projects without a profile.

## What the daemon operator supplies

Use an optional absolute `WORK4ME_PROFILE_DIR` outside submitted checkouts. Load one versioned JSON document per profile on daemon startup. Require regular files, unique names and strict validation of unknown fields, types, command arrays, service names, references, port ranges, paths and deadlines. Reject a profile whose filename and ID differ. Keep daemon-owned runtime and service catalogs in code. A project can select an authorized profile but cannot add mounts, choose images, change network access or read arbitrary environment files.

Proposed `notes-api-v1.json` for the second fixture

```json
{
  "version": 1,
  "id": "notes-api-v1",
  "repositories": ["/srv/work4me/notes/.git"],
  "runtime": "node22-npm",
  "services": [
    {"id": "db", "type": "postgres16", "database": "notes"}
  ],
  "setup": [
    {"id": "schema", "argv": ["npm", "run", "db:init"], "database": "db"}
  ],
  "applications": [
    {
      "id": "backend",
      "argv": ["npm", "run", "serve"],
      "database": "db",
      "port": 8080,
      "ready": {"httpPath": "/readyz", "status": 200}
    }
  ],
  "client": {"target": "backend"},
  "verification": {"mode": "project"},
  "limits": {"readySeconds": 30, "setupSeconds": 60, "suiteSeconds": 230, "totalSeconds": 450}
}
```

- The runtime maps to a trusted local image and locked npm installation with lifecycle scripts disabled. Only dependency preparation gets registry access. Keep the current root package layout for this increment.
- The daemon generates fresh credentials and database storage per execution. A declared database binding injects `DATABASE_URL`. The backend receives `PORT` and listens on all container interfaces. The client receives `BASE_URL=http://backend:8080` on an internal network. No published host ports. No named environment references for new profiles in the first release.
- Setup commands run in declaration order after database readiness. Omit the array or use an empty array for a stateless service. Setup, API and client use separate disposable copies of the same revision. Persist setup effects through declared services only. File-based build artifacts need a separate handoff contract.
- Run commands as argv arrays without interpolation by a host shell. Keep the existing resource limits as ceilings. The overall deadline includes startup, setup, probes, suites and verification. Keep the independent cleanup deadline.
- In `project` mode, explicit project checks define coverage. A passing command cannot establish independent acceptance coverage. In `independent` mode, require a daemon-registered verifier ID and version, a trusted artifact digest and a successful structured report. Only a supervisor can restart an application. The order verifier remains the compatibility example.
- The operator command `work4me profiles check notes-api-v1 --repository /srv/work4me/notes` validates the definition, repository authorization, image availability, pinned input files and effective limits without starting a model or modifying Git. A failed prerequisite returns exit code 2.

## Phase 6 preflight

1. Copy [notes-api-v1.json](../examples/profiles/notes-api-v1.json) or [stateless-v1.json](../examples/profiles/stateless-v1.json) to an operator-controlled directory outside the checkout. Set `WORK4ME_PROFILE_DIR` to its absolute path. Each JSON filename must match its profile ID. Replace the example allowlist with the canonical path from `git rev-parse --path-format=absolute --git-common-dir` in the target project.
2. Commit the root `work4me.json` above with the selected ID, `package.json` and `package-lock.json` (lockfile version 1–3). The notes example expects scripts named `db:init`, `serve`, `test` and `test:http`. For the stateless profile, use `start` in place of the first two. Keep `WORK4ME_OPENCODE_TESTS=true` (the default).
3. Run `work4me profiles check notes-api-v1 --repository /srv/work4me/notes`. Supply `--config PATH` to select a daemon settings file or `--commit SHA` for a full commit ID. Uncommitted edits are ignored. The checker reports the selected commit, profile digest, role order, deadlines, verification mode and local image IDs. It does not install dependencies, run scripts, test readiness or contact a model.

The catalog supports `node22-npm` and optional `postgres16`. Independent verification currently recognizes only `{"mode":"independent","id":"order-retry","version":1}` with a database binding and a trusted `WORK4ME_ORDER_BENCHMARK`. Changing the verifier or its dependency manifests changes the profile digest.

The store can pin a normalized definition in the admission record without changing the request fingerprint or migrating legacy rows. The runner and retry path compare it against the catalog loaded at startup. Restart to apply policy changes. The OpenCode daemon accepts configured profiles when tests are enabled and the repository is authorized.

## Execution and evidence

1. **Admit and pin.** Replay previously accepted request IDs before evaluating current admission policy. Keep the existing request fingerprint. Store a canonical snapshot of the execution definition and verifier identity with the job, separately from the request. Recheck authorization at claim and retry. Reject revoked or materially changed definitions with a clear reason to resubmit. Resolve local image IDs once per attempt. A corrected missing image can be retried. Changed execution inputs require fresh suites.
2. **Prepare.** Resolve a typed execution plan from the snapshot. Record the ordered service, setup, application, probe, client and verifier roles. Reject duplicates, cycles, unresolved targets and unsupported topologies before any external mutation. Use the same plan for staged checks, final verification and confirmation runs.
3. **Supervise.** Persist the Docker engine, ownership token, role names and reverse cleanup order before resource creation. Extend recovery to read the persisted plan even after a profile is removed or renamed. Preserve the Phase 3 token-only recovery path for interrupted legacy stacks. Clean up only matching owned resources and block delivery on ambiguity.
4. **Classify.** A readiness failure, missing image or ambiguous migration error is retryable without spending a repair. An explicit assertion from a healthy stack can drive repair. Match confirmed failures by suite, category, stable test ID and exit code. Treat malformed, missing or contradictory evidence as inconclusive. Preserve the shared five-turn budget and existing stall rule.
5. **Prevent weakened checks.** Compare the submitted commands, referenced npm script definitions and relevant test changes against the pinned base during review. Reject removal or replacement of required checks with no-ops. Keep independent verifier files and dependencies outside candidate control. Record project-only coverage honestly.
6. **Verify and deliver.** Require receipts for both suites from the same final execution, attempt, SHA and resolved plan. Check exact expected roles, successful outcomes, required verifier checks and cleanup against the frozen plan. Reject missing, duplicated, reordered or unexpected steps. Revalidate immediately before branch advancement. AI-SDLC commit mode compares delivered tree identity with the tested tree because it creates its own commit.

Add a versioned stack evidence object to integration receipts. Include the profile ID and digest, verification mode, all image IDs, ordered role results, timings, sanitized failure evidence, verifier identity when applicable and cleanup confirmation. Keep raw credentials out of events, logs, prompts and persisted definitions. Project status should summarize the mode, execution ID, profile digest and tested commit. Keep existing result fields readable.

## Implementation sequence

| Phase | Changes | Exit test |
| --- | --- | --- |
| 6. Define profiles and pin policy | Add a strict profile loader, runtime catalog and dry-run validation. Centralize resolution in `catalog.py` and load it through `config.py`. Persist the accepted definition in `store.py`. Keep new execution disabled. | Valid notes and stateless definitions resolve deterministically. Invalid, unauthorized, bypassed and changed profiles fail before model work. Duplicate submission still replays after configuration changes. Existing databases reopen with legacy jobs intact. |
| 7. Generalize the supervisor | Replace fixed role lists, database name, commands, HTTP target and probe path in `stack.py` with the execution plan. Persist dynamic ownership and recovery details before Docker creation. | Run notes and the original order reference on Docker. Cancel during setup and testing. Kill after creation, remove the profile, restart and prove only owned resources disappear. |
| 8. Generalize verification and repair | Move fixture-specific rules from `profiles.py`, `stack_suites.py` and `opencode.py` behind verifier and evidence interfaces. Keep `order_evidence.py` isolated. | Project-only and independent results are distinct. Missing evidence, changed commands and incomplete cleanup block delivery. A real failed assertion uses one repair. An outage and retry use zero extra turns. |
| 9. Enable clients and onboard a real project | Update `aisdlc.py`, ACP admission, documentation and `scripts/test-stack`. Add an opt-in end-to-end lane for a separate project. | Submit through ACP, reconnect and verify receipts. Deliver through AI-SDLC in both modes. Onboard a repository outside the fixtures using only configuration and project tests. Record one live-model result separately. |
| 10. Extend topology after validation | Add multiple HTTP applications with declared dependencies, a frontend, an isolated browser client and bounded failure artifacts. Add another service or runtime when a project needs it. | A browser creates a record through the UI and reads it after reload. A broken API or UI fails the appropriate check. No host ports or leftover resources. |

## Second benchmark and release criteria

Use a tiny notes API to expose accidental coupling to the order fixture. It listens on port 8080, serves `/readyz`, initializes an empty `notes` database with one setup command, has no seed and uses different npm scripts. The task is to support updating a note and returning the latest text on a subsequent read. A missing note must return 404. Include a failing baseline that returns the old text, a reference patch and an integration command that checks persisted data through HTTP. Also test a stateless HTTP server without PostgreSQL to catch unconditional database startup.

| Control | Required observation |
| --- | --- |
| Compatibility | Existing offline jobs, order benchmark, replay, private candidate retry and legacy receipt checks remain green. |
| Negative and positive | Baseline fails for the intended assertion. Reference passes twice on fresh data. No order-specific paths, criteria or verifier are used for notes. |
| Isolation | Two executions have distinct credentials, names and databases. Neither can access the other's data. No Docker socket or host port is exposed. |
| Recovery | Cancellation, timeouts, daemon death, profile removal and changed Docker engine leave recoverable evidence. Unrelated resources survive. |
| Integrity | Missing role, fake success, stale SHA, wrong version, mismatched profile digest and weakened tests block delivery. |
| Operational fit | Capture setup time, suite time, repair count, cleanup time and total elapsed time. Compare with the existing order control and identify bottlenecks before extending topology. |

Roll out with the profile directory unset by default. To stop new admissions, disable the relevant profile and restart the daemon. Preserve pending cleanup records and previously accepted job history. Do not silently change a queued job's test contract. Keep the original order compatibility path available throughout migration.

## Phase 7 status

`stack.ProfileStack` now runs a resolved `catalog.Plan`. The order benchmark is expressed as the fixed `ORDER_PLAN`, so its roles, commands, database name and `api:3000/health` target are unchanged. `NodePostgresStack` remains as a compatibility name.

- The plan supplies the service alias and database name, setup commands and limits, application argv, alias, port and readiness path and status. Commands with a database binding receive `DATABASE_URL`. The application receives `PORT`. Probes and the client use `BASE_URL=http://<application>:<port>`. A plan without a service never starts PostgreSQL or resolves its image.
- Before the first Docker mutation, the store journals the engine and the plan's full cleanup order (including `diagnose`) as JSON. The supervisor refuses to create any role outside that order. Recovery reads only the journal, so it works after a profile is removed or renamed. Token-only records from earlier releases still use the legacy order roles. An undecodable or invalid record fails closed and keeps the journal.
- `network` is now a reserved role ID because it names the stack network during inventory.
- [benchmarks/notes-api](../benchmarks/notes-api/app) is the second benchmark (port 8080, `/readyz`, `db:init`, `serve`, `test`, `test:http`). The app is the failing baseline: `PUT` echoes the new text without saving it, so a later read returns the old text. `reference.patch` makes it persist.
- `tests/test_profile_stack.py` runs in `scripts/test-stack`. On Docker, the baseline fails only the persistence assertion (the 404 check passes) and the reference passes twice on fresh databases. Two concurrent notes executions have distinct networks and credentials, no host ports, cannot read each other's notes and cannot reach each other's database. The file also covers a stateless stack, cancellation during setup and testing, and a daemon killed after creation that restarts without `WORK4ME_PROFILE_DIR`. Only owned resources disappear and an unrelated `w4m-*` container survives. The order reference tests still pass.

## Phase 8 status

The suite executor accepts a resolved plan and an optional trusted verifier. The verifier registry selects the order compatibility plan and checks pinned verifier artifacts before installing dependencies. Only the order adapter interprets the six order criteria and requests the supervised restart.

Integration receipts contain version 1 stack evidence. Project mode requires every setup step, the readiness probe and the submitted client command. Independent mode also requires the verifier, second probe, recheck and all registered criteria. The final gate checks ordered roles, timings, image IDs, plan digest, verification mode, verifier identity and cleanup. A pending cleanup journal blocks delivery. Offline Node profiles retain their original digest format.

A named Node TAP assertion can drive a repair after the diagnostic probe succeeds. Mixed failures and malformed verifier reports are inconclusive. The Docker tests exercise the notes baseline and reference through the project executor. The order job exercises an outage, retry, one repair and final publication.

Stack candidates must preserve the submitted npm test scripts and their lifecycle hooks. The Git comparison flags removed test files, fewer recognizable test cases or assertions per file, and added skip, only or todo markers. These checks are heuristic. Review still needs to assess whether the assertions test the intended behavior.

## Phase 9 status

The daemon validates pinned project inputs before admission. The runner passes the reauthorized plan to OpenCode. A replay of an accepted request still returns the original job even after the operator removes the profile. See the [operator setup](../README.md#run-a-configured-stack-through-acp-or-ai-sdlc).

The Docker lane uses a scripted coding agent with the real daemon and ACP processes. It covers notes submission and reconnect, AI-SDLC commit and working-tree delivery, and independent order verification with both the compatibility name and a configured profile. AI-SDLC exposes the verification mode alongside the tested commit, execution ID and profile digest.

The [external project acceptance test](benchmarks/http-server.md) runs separately with `./scripts/test-stack --external-live`. It delivered a change to a temporary copy of the public http-server project using live coding and review models. Both final receipts matched the delivered SHA and cleanup succeeded with zero repair turns. Phase 10 covers broader application topologies.


## Phase 10 status

### Multiple HTTP applications

A version 1 profile can now declare one to four Node applications in the existing `applications` array. The initial cap bounds the number of simultaneous containers on a worker. The [notes web profile](../examples/profiles/notes-web-v1.json) declares a frontend that depends on a backend.

```json
{
  "id": "web",
  "argv": ["node", "web.js"],
  "dependsOn": ["backend"],
  "port": 9000,
  "ready": {"httpPath": "/health", "status": 204}
}
```

- Set `client.target` to the application the integration command will use. Every other application must be a direct or transitive dependency of that target. Use `database` for PostgreSQL bindings. Only application IDs belong in `dependsOn`.
- The catalog starts from the target and visits dependencies in alphabetical order. It rejects missing references, cycles, duplicate edges, disconnected applications and collisions with generated role names. Array ordering does not affect the resolved plan. Each shared dependency starts once.
- Each application receives its own `PORT`. A direct dependency named `backend` supplies `WORK4ME_BACKEND_URL=http://backend:8080`. IDs are uppercased and hyphens become underscores. The client receives the target's `BASE_URL`. The applications share the stack's internal network, so declaring dependencies controls startup and URL injection without providing network access control.
- The supervisor waits for each application to pass readiness before launching its dependents. The dependency probes are named `probe-1`, `probe-2` and so on in startup order. The target keeps `probe`. The final receipt must include every probe in order. A failed check triggers a health check of every application before the runner can spend a repair turn. Readiness errors identify the affected application.
- The journal covers every application and probe, including conditional diagnostic probes. Cleanup removes dependents before dependencies. Single-application profiles retain their previous pinned definition, digest and role names.

### Run the web example

Copy the contents of [the notes application](../benchmarks/notes-api/app) into a disposable project. Overlay [the web example](../examples/notes-web), replacing the original `work4me.json`. Commit the combined files. The form exercises create and read, so the benchmark's separate update bug does not affect this example. Install the operator profile outside the project, update its repository allowlist and follow the [preflight steps](#phase-6-preflight) with `notes-web-v1`.

The HTTP test loads the form, submits a note, follows its redirect and fetches the saved note twice. It also checks that the server escapes HTML. The Docker tests exercise each failed readiness endpoint and a rendering error while both services are healthy.

### Run the browser example

Build the browser image from the operator-controlled Work4Me checkout. The daemon only resolves local images. It never builds Dockerfiles from the submitted repository. The image uses Node 22 and Debian Chromium Headless Shell. Rebuild with updated packages as part of worker maintenance.

```sh
docker build -t work4me/chromium:node22-bookworm-v1 docker/browser
./scripts/test-stack --browser
```

The browser lane also needs the Node and PostgreSQL images used by `./scripts/test-stack`, npm registry access, Git and Bubblewrap. It uses a scripted coding agent and real Chromium. The default Docker lane stays usable without a browser image.

To try the example in a disposable project, start with the notes web files above. Overlay [notes-browser](../examples/notes-browser), including both package manifests and `work4me.json`. The lockfile supplies `playwright-core`. Commit those files. Install [notes-browser-v1.json](../examples/profiles/notes-browser-v1.json) in the operator profile directory and replace its repository path with the canonical Git common directory. Run `work4me profiles check notes-browser-v1 --repository /path/to/checkout` and restart the daemon with that profile directory.

For another project, set `"client": {"target": "web", "browser": "chromium"}` in its operator profile. Use the target application's actual ID. The submitted integration command launches Chromium through `process.env.WORK4ME_CHROMIUM_EXECUTABLE` and navigates to `process.env.BASE_URL`. The browser image is used only for this command. Unit tests, setup, applications and probes keep their existing runtime. The resolved browser image ID is included in the profile digest and checked against the final integration receipt.

The browser runs inside the disposable integration container with a read-only root, private shared memory, a writable temporary filesystem, dropped capabilities and the stack's internal network. No host port, host IPC namespace, Docker socket, database credentials or writable host mount is provided to the client. The network allows the browser to reach stack services. The project controls the test, so this remains project-mode coverage unless a registered independent verifier is also configured.

The example fills the labelled input, clicks **Save note**, checks the redirect and verifies the exact rendered text before and after a real page reload. Separate negative controls break the API response, change the UI label and remove the record before reload. After a failed assertion, the supervisor rechecks each application before permitting repair.

### Browser failure artifacts

The example emits the last interaction stage and up to 12 HTTP status codes on failure. It omits URLs, headers, cookies, response bodies, screenshots and HTML. The supervisor captures the last 2,048 UTF-8 bytes of the failed check and each application log after masking the generated database passwords. With four applications this is at most 10 KiB of log text. No paths supplied by the checkout are read for artifacts.

For a repairable failure, inspect `stack.failureLogs` in the integration receipt in the daemon's `suite_receipts` table. For an inconclusive browser command, inspect `error.details.failureLogs`. Startup failures use the existing bounded setup diagnostics. Successful receipts exclude failure logs. Use synthetic data because application output can contain project-specific information.
