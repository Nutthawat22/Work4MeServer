---
name: work4me-ai-sdlc
description: Work4Me as AI-SDLC's external Code implementer. Gives the server command and the ACP extension methods the host's ACP client needs, and how to read Work4Me's result.
---

# Work4Me for the AI-SDLC Code stage

Work4Me implements the approved request in the Code worktree, reviews the change, runs its own checks and commits the result. The host never commits. Start values:

```text
Server command: bin/work4me-acp
Configure method: work4me/session/configure
Status method: work4me/job/status
```

`server_command` is the list `["bin/work4me-acp"]`. Resolve it against this skill folder. The command takes no arguments. The host's ACP client adds the leading underscore to both methods on the wire.

## Before the host starts it

The machine owner keeps `work4me serve` running as the same OS user as AI-SDLC. If the daemon is not running, Work4Me reports `outcome` `failed` with an `error` that starts with `cannot reach the work4me daemon`. That is a setup problem for a person, not a retry case.

## Configure

Send these values: `mode` `existing_project`, `projectPath` (the Code worktree), `deliveryMode` (`commit` or `working_tree`), `branch` (the worktree's checked-out branch), `commitPrefix` (the ticket key), `deadline` (ISO 8601), and `continueWorktree` `true` only for a Code retry. A Code retry continues from the code and review that the failed job saved, when the spec is unchanged and the worktree is clean and on the same commit.

Work4Me refuses with a JSON-RPC error whose message says why. Examples are a worktree on a different branch, uncommitted changes without `continueWorktree`, a deadline less than 2 minutes away, or a project with no `package.json` and `package-lock.json`. Report that message as the failure. Do not retry it unchanged.

## Prompt

Send the approved request once, as plain text. Work4Me keeps the prompt open until the job ends, then answers `end_turn`. Work4Me finishes at least 2 minutes before `deadline`. An ACP cancel or SIGTERM stops the job, and nothing is delivered.

Work4Me chooses its own checks. It uses a `work4me.json` file at the project root if one exists. Otherwise it picks the project's `package.json` scripts. These checks are Work4Me's own and are separate from AI-SDLC's Test stage.

## Status and result

Read `provider_status`:

- `outcome`: `passed` only when Work4Me's review found every active acceptance criterion covered and no blocking finding open, testing passed and the change is in the worktree. `failed` and `cancelled` come with `error`, a reason a person can read. `null` means the job is still working.
- `failed_phase`: with `outcome` `failed`, why: `review` (an acceptance criterion was still uncovered, or a blocking finding still open, after the last review round), `checks` (Work4Me's checks kept failing after the review), `test` (the final tests failed after the review), or another kind such as `setup`, `agent` or `git`. `null` otherwise.
- `error_details`: structured facts about a failure, or `null`. For `review`: `missingCriteria`, `coveredCriteria`, `reviewerVerdict`, `openFindings` (blocking findings still open: data loss or a broken criterion), `notes` (findings that do not block), `findings` (the reviewer's lead finding), `reviewFile` and `roundHistory` (each round's `covered`, `missing`, `findings`, `notes`, `reviewFile` and `passed`). Name the missing criteria and the open findings to the person.
- `review_passed`, `reviewed_commit`, `review_branch`: `review_passed` is `true` once Work4Me's review passed. Its commit `reviewed_commit` is then on `review_branch` (`work4me/<jobId>`) in the project's repository, even when the job fails afterwards. A failed job never puts that change in the worktree. A person can read it on that branch.
- `review_verdict`, `review_file`: the reviewer's own verdict (`approved` or `rejected`) and its notes. `rejected` with `outcome` `passed` means the review passed but the reviewer flagged something that does not block, such as the tests. Mention it in `risk_flags`.
- `delivery`: `mode`, `branch`, `commits` (`[{"task": "T-001", "sha": ...}]`), `head` (the worktree's HEAD after delivery) and `uncommitted`. In `commit` mode, `uncommitted` is `false` and `head` is the one new commit: `<commitPrefix> T-001: <title>`. In `working_tree` mode, `head` is unchanged and the change is uncommitted.
- `tasks`: Work4Me's task list for your information. Work4Me delivers one task, `T-001`, with `id`, `title`, `status` (`done`), `commits` and `files` (the changed project files).
- `ac_coverage`: the acceptance criteria Work4Me's own review says the change implements, already in `code_manifest.json` form: `[{"ac_id": "AC-1", "tasks": ["T-001"], "files": [...]}]`. Copy it as given. Do not add criteria. With `outcome` `passed`, it names every active AC ID in the approved spec, because Work4Me does not accept a change that leaves one uncovered. An AC marked `[obsolete` right after its ID is cancelled and left out.
- `lint` is `not_run`. `unit_tests` is `null`, because Work4Me reports whether each check passed, not test counts.
- `implementation_result_path`: the same record as a JSON file, which adds the base, tested and delivered commits and the check commands.

The delivered commit also adds `.e2e/implement/plan.md` and `.e2e/implement/spec.md`, which are Work4Me's record of what it was asked to do.

## Write `code_manifest.json`

Write only these keys. AI-SDLC records the branch, delivery mode and commit itself, and it rejects any other key:

```json
{
  "tasks": [{"id": "T-001", "status": "done"}],
  "ac_coverage": [{"ac_id": "AC-1", "tasks": ["T-001"], "files": ["src/..."]}],
  "confidence": 0.8,
  "risk_flags": []
}
```

Each task has only `id` and `status`. Leave out `title`, `files` and `commits`, even though `tasks` in `provider_status` has them. Copy `ac_coverage` from `provider_status`. Do not write `branch`, `delivery_mode`, `commit_sha`, `pr_url`, `lint` or `unit_tests`.

