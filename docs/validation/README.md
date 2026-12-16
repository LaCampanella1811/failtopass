# Validation

All runs below were done on 2026-12-16 (Asia/Shanghai) by independent agents. Each issue agent
was given only an issue URL and a fresh clone of the upstream repository, asked to write a
minimal failing test (not to fix the bug), to verify a candidate fix if possible, and to avoid
any upstream writes. No PR, issue or comment was created on GitHub.

## Issue reproduction: issue → failing test

| Issue | Upstream HEAD | Agent time | Outcome | Evidence |
|---|---|---|---|---|
| [psf/requests#6102](https://github.com/psf/requests/issues/6102) — HTTPDigestAuth fails on non-latin credentials | `76dfda3` (requests main, 2026-12-03) | ~15.5 min | **PASS** — reproduced (8/9 new tests fail on HEAD) + candidate fix verified | [requests-6102.md](requests-6102.md) · [test](requests-6102/test_digest_auth_non_latin.py) · [fix](requests-6102/fix.patch) |
| [psf/requests#4965](https://github.com/psf/requests/issues/4965) — response read error is forgotten | `76dfda3` (requests main, 2026-12-03) | ~8.5 min | **PASS** — reproduced (real `ChunkedEncodingError` replay failure) + candidate fix verified | [requests-4965.md](requests-4965.md) · [test](requests-4965/test.patch) · [fix](requests-4965/fix.patch) |
| [pallets/jinja#758](https://github.com/pallets/jinja/issues/758) — `deepcopy(Template)` raises TypeError | `5ef7011` (jinja main, 2025-06-14) | 10m 26s | **PASS** — reproduced (exact MCVE) + candidate fix verified (full suite 912 passed) | [jinja-758.md](jinja-758.md) · [test](jinja-758/test.patch) · [fix](jinja-758/fix-return-self.patch) |

All three issues are still open upstream. The candidate fixes are local, unreviewed proposals
used to check that each failing test can turn green; they are not claims that the upstream
projects should accept them as-is. For jinja#758, all five recent linked PRs were closed
unmerged (Pallets has an explicit LLM/AI contribution policy), so no merged fix exists there.

### What these runs show

- Each reported bug could be turned into a minimal, offline, deterministic test that fails on
  current upstream code for the reported reason (not an import/collection error).
- Writing that test from just the issue took 8–15 minutes and 25–45 shell commands per issue,
  including environment setup — the kind of work `failtopass repro` is meant to make repeatable.
- A candidate fix could then flip the test to green, which is the fail-to-pass evidence that
  `failtopass verify` checks for in CI.
- Several practical traps were catalogued (API rate limits, Windows encoding, editable installs
  shadowing worktrees, test runners needing plugins, stale `b'...'` fixes in open PRs). These are
  reflected in the tool's limitations and in [design.md](../design.md).

## Dogfooding: `failtopass verify` on real merged commits

An independent agent ran the working-tree `failtopass 0.1.0` CLI against real commits in
[more-itertools](https://github.com/more-itertools/more-itertools) and
[loguru](https://github.com/Delgan/loguru) (using separate venvs and clones). Summary:

| Case | Repo / PR | Base → Head | Verdict |
|---|---|---|---|
| POS1 | more-itertools PR #1345 | `08dca284` → `c629214760` | **PROVEN** — red: 9 failed (OverflowError), green: all passed |
| POS2 | more-itertools PR #1342 | `4aeb4338` → `fbd55137` | **PROVEN** — red: 2 failed, green: passes |
| POS3 | more-itertools commit adding `test_seekable_memory.py` | `b5e3886a` → `3eb4053e` | **PROVEN** |
| POS4 | loguru PR #1576 | `5a371fa0` → `0c9c8141` | **PROVEN** — red: 1 failed / 171 passed, green: 172 passed |
| POS5 | loguru commit (`parse_size("1EB")`) | `54a89869` → `58e8b731` | **PROVEN** — red: 4 failed / 50 passed, green: 54 passed |
| NEG1 | more-itertools test-only commit | `1f0053e0` → `a3d5d2eb` | **NOT PROVEN** (tests also pass on base) |
| NEG2 | more-itertools source-only commit | `2fcba765` → `c4ce05e3` | **NO TEST CHANGES** (exit 0 by default) |
| NEG3 | crafted head with tests but no fix | `08dca284` → `22369158` | **NOT PROVEN** (still fails on head) |
| NEG4 | crafted head with a new-module test | `08dca284` → `e72a45b5` | **INCONCLUSIVE** (test cannot load on base) |

The run also found real problems in the tool. Fixed before finalizing 0.1.0:

- **Fixed**: a genuine fail-to-pass test whose assertion text contained `No module named` was
  misclassified as `INCONCLUSIVE` (substring-based load-error detection). Classification now
  keys off collection/runner structure and exit codes; an assertion-message regression test was
  added.
- **Fixed**: when the changed tests passed on base but failed on head, the verdict only said
  "tests also pass on base" and ignored the head failure. Now the verdict is `head_failed` with
  an explanatory note.
- **Fixed**: missing runners or broken test invocations (e.g. pytest exit 4, "no module named"
  without failed tests) are now reported as `environment_error` → verdict `error` instead of
  being treated as test evidence.
- **Documented, not changed**: `no_tests` exits 0 by default (use `--fail-on-no-tests` or the
  Action input); default test-file detection includes every file under test-like directories
  (use `test-globs`); only the changed test files are patched onto base, so test-infrastructure
  changes elsewhere are not included; editable installs can make the base run import head code
  — use `PYTHONPATH`/a clean environment for the project under test.

The full raw report (with commands, SHAs and logs) is kept in the agent workspace; the case
table and findings above are the durable summary.

## Reproducing these checks

See the per-issue folders for the exact test and fix patches. The upstream repositories and
commit SHAs are listed above; running `failtopass verify` on a commit pair requires the project's
test dependencies in the environment (per-issue notes describe what was needed).

