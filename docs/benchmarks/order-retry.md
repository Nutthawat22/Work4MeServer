# Benchmark 01 — Retrying an order

Original task for the [application-stack testing plan](../application-stack-testing.md). Phase 1 provides a standalone Docker benchmark. The internal [Phase 4 repair control](../../tests/test_stack_repair.py) runs this task through automated repair and Git delivery with scripted model responses. See [Phase 5](../application-stack-testing.md#phase-5-public-profile-and-validation) for public ACP and AI-SDLC validation.

## Run the controls

Run from the Work4Me repository root with Python 3.12+, Git and a local Docker daemon. Pull the two images once if they are missing. Only the locked npm installation needs registry access during the run.

```sh
docker pull node:22-bookworm-slim
docker pull postgres:16-alpine
python3 benchmarks/order-retry/run.py
```

For the automated checks, run `WORK4ME_DOCKER_TEST=1 uv run --locked pytest -q tests/test_order_retry.py`. Without that variable, pytest checks that the patch applies without starting Docker.

The [supervisor](../../benchmarks/order-retry/run.py) copies the [baseline project](../../benchmarks/order-retry/app/) into a temporary directory. It reports the baseline Git tree, immutable local image IDs and SHA-256 hashes of the [verifier](../../benchmarks/order-retry/verify.mjs), [reference patch](../../benchmarks/order-retry/reference.patch) and supervisor as the first JSON line. The pinned baseline tree is `aac92f1d6e337d0737e1217b7d004c69aad39e0b`. Only the contents of `app/` belong in the agent checkout. Its `work4me.json` selects the opt-in `node-postgres` profile.

Expect three more JSON lines. The baseline must pass its own suites, then fail AC-2 with HTTP 201 and two rows. Both reference runs must pass AC-1 through AC-6. The script exits successfully only when the negative and positive controls behave as expected. Each run uses a fresh internal network and PostgreSQL data in memory, with no published ports. The host supervisor restarts only the API for AC-6 and removes the owned containers and network afterward.

This harness runs the trusted fixture and patch only. It has no persistent recovery journal. After a forced process kill, inspect `docker ps -a --filter label=work4me.benchmark` and `docker network ls --filter label=work4me.benchmark` for interrupted runs. The reference migration assumes fresh data and does not reconcile pre-existing duplicate orders.

## Prompt to give the coding agent

> Fix duplicate orders in this Node.js API. A client may retry `POST /orders` after losing the response. For the same `requestId` and `sku`, return the original order with HTTP 200. The first request must still return 201. If the same `requestId` is reused for a different SKU, return 409 without changing the order. Make this work across simultaneous requests and application restarts. Add regression tests and preserve existing behavior for new request IDs.

## Starting repository

Provide a small Node 22 npm project with a committed lockfile, an HTTP server, the PostgreSQL client, migration and seed scripts, and passing tests for health, input validation and single-order creation. The database starts with one unrelated seed order. The initial handler inserts a row per valid request. It returns JSON with `id`, `requestId` and `sku`. The initial schema has a generated primary key but allows duplicate request IDs. Use a disposable database for each execution.

Keep the fixture revision, verifier revision, image IDs and reference solution recorded separately. Submit the same pinned baseline for every comparison. Give the agent the prompt, the acceptance criteria below and a short plan to inspect the handler and schema, implement the fix and add regression tests. Keep the reference patch out of the checkout.

## Expected outcome

Send the following JSON to `POST /orders` twice with the content type set to `application/json`.

```json
{"requestId":"retry-001","sku":"BLUE-MUG"}
```

| Criterion | Action | Expected result |
| --- | --- | --- |
| AC-1 | First submission | HTTP 201 with a generated ID, `retry-001` and `BLUE-MUG`. Save the returned ID. |
| AC-2 | Repeat the identical submission | HTTP 200 with the same ID and fields. Exactly one row exists for this request ID. |
| AC-3 | Reuse `retry-001` with `RED-MUG` | HTTP 409. The original row and SKU are unchanged. |
| AC-4 | Submit `BLUE-MUG` with a fresh request ID | HTTP 201 and a different order ID. The unrelated seed order remains intact. |
| AC-5 | Send ten identical requests concurrently using another fresh request ID | Exactly one 201 and nine 200 responses, all with the same order ID. Exactly one matching row exists. |
| AC-6 | Restart only the API, keep the same database, wait for readiness and repeat the first request | HTTP 200 with the original ID and no additional row. |

The verifier generates fresh IDs for repeated runs and checks rows through an independent read-only SQL connection. The standalone harness and internal stack supervisor each coordinate AC-6 outside the application. Never expose the Docker socket to the application or the client. The restart happens within one execution. A new staged check, confirmation run or final verification starts with a clean database.

## How to judge the run

Phase 1 runs the negative and positive controls. Phase 4 exercises the repair, readiness retry and branch checks with `WORK4ME_DOCKER_TEST=1 uv run --locked pytest -q tests/test_stack_repair.py`. The readiness control targets a closed API port after the database starts.

- **Negative control** — The unmodified application returns a second 201 and creates a duplicate. The verifier must report AC-2 even if the project's own tests pass.
- **Positive control** — A reference implementation enforces uniqueness in PostgreSQL and handles concurrent conflicts transactionally. All six checks must pass. Accept any implementation meeting the same observable contract.
- **Repair control** — Script a first edit that only handles sequential retries in memory. Confirm a failure after restart, then apply the reference fix in one repair turn. Require a review and fresh final suites on the delivered SHA.
- **Setup control** — Prevent service readiness, then restore it and retry. Require a setup failure with zero repair charges and no leaked resources.
- **Live benchmark** — Record first-pass success, final success, failed ACs, repairs used, elapsed time and resource cleanup. A first-pass solution counts as a success. Keep scripted controls separate from live-model results.

Pass only when the existing unit tests, submitted integration command and independent verifier all pass, the tested SHA equals the published Work4Me branch head, and all owned resources are gone. Report infrastructure failures separately from model failures.
