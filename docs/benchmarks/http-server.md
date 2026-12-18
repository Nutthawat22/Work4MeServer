# Phase 9 external project run

On 2026-12-15, Work4Me delivered an accessibility change to a disposable copy of [http-party/http-server at 0d3b7bb](https://github.com/http-party/http-server/tree/0d3b7bb5b6e8a59fd450ae2dca65870009cfcd8b). The coding model added descriptive alt text to the existing turtle illustration on the default page. The upstream repository was untouched.

## Reproduce the live run

Run `./scripts/test-stack --external-live` from the Work4Me checkout. This downloads the pinned public tree from GitHub, uses npm registry access, and calls your configured OpenCode models. Provider charges may apply. It requires Git, Bubblewrap, Docker and the local `node:22-bookworm-slim` image. The ordinary `./scripts/test-stack` command excludes both live provider tests.

The test creates a temporary repository, daemon, socket and state directory. It verifies the imported Git tree before adding the [project commands](../../examples/http-server/work4me.json) and [HTTP regression test](../../examples/http-server/homepage.test.js). It writes the [operator profile](../../examples/http-server/static-site-v1.json) outside that repository with the temporary Git common directory as the sole authorized path. No server code changes are needed for onboarding.

The test submits through ACP, disconnects, replays the same request and follows the original job. The server runs its existing `npm start` on port 8123. The offline command runs the upstream MIME tests. The HTTP client checks the image source, alt text and PNG response through `BASE_URL`. This is project-mode coverage of the selected checks. It excludes the rest of the upstream suite and has no independent verifier.

## Live result

| Measurement | Observed |
| --- | --- |
| Coding and review | `litellm/gpt-6-luna` and `litellm/gpt-6.2-sol` |
| Outcome | AC-1 approved on the first review, staged and final checks passed, zero repairs |
| Submission through terminal event | 93.1 seconds |
| Final unit and integration receipts | 313 ms and 2,698 ms |
| Tested commit and temporary branch head | `b050f6cf611b09b1b2a3f064b46edae3675a0a1e` |
| Final execution | `011c45157bd8455b977ab89674144e48` |
| Resolved profile digest | `3fa64127aaaa4bdd4719a4ce5001de5a6eedbf022702cff1d80a770cbaaa32f4` |
| Cleanup | Verified, no pending journal entries |

An earlier harness attempt stopped during reconnect because the test compared the queued state with the current running state. The corrected check requires a duplicate acknowledgement with the same job ID. The measured run above started from a fresh repository. The temporary delivery commit identifies that run and is not published upstream.

## Docker timing comparison

Docker events give these wall times for one external execution and one scripted order control on the same host. Setup runs from network creation to client creation. Checks run until the final check container exits, including the independent restart and recheck for orders. Teardown ends at network destruction. The intervals exclude model calls, dependency installation, exports and final cleanup inventory checks.

| Execution | Setup | Checks | Teardown | Network lifetime |
| --- | ---: | ---: | ---: | ---: |
| Static site, live agent | 743 ms | 645 ms | 329 ms | 1,717 ms |
| Order control, scripted agent, execution `262d903c95c046919b144f2187fc0a88` | 2,730 ms | 2,097 ms | 540 ms | 5,367 ms |

The static site's first locked dependency installation took about 35 seconds before the staged unit check began. Dependency preparation dominated the time spent running checks. These are single observations from different workloads, unsuitable for estimating a general speedup.
