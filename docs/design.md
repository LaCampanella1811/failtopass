# Design

## Problem

A bug-fix pull request makes two claims: (1) the code now behaves correctly, (2) the added or
changed tests guard against the bug coming back. Claim (2) is hard to check by reading the diff.
AI-assisted contributors can produce plausible-looking tests that assert too little, pass on the
old code as well, or never run. Maintainers then spend review time reproducing the issue by hand.

`failtopass` makes claim (2) cheap to check and produces evidence a maintainer can look at:

- **verify** — for the test files changed between a base and a head commit, run them on the base
  commit (with only the test changes applied) and on the head commit. Report red/green with a
  verdict and the raw output. This is deterministic, needs no model, and can run in CI.
- **repro** — for a GitHub issue, prepare an isolated worktree plus a prompt for a coding agent
  to write a failing test. Optionally run the agent. Refuse to certify if the agent touched
  non-test files; run the test and report whether it produced a real failure.

The name refers to the TDD evidence pattern: no red (failing test without the fix), no green
(passing test with the fix).

## Non-goals (for now)

- Reviewing code style, security or design correctness.
- Running a model itself. `repro` wraps your agent; `verify` uses no model.
- Posting PR comments, labels, or interacting with the GitHub API beyond reading an issue.
- Detecting AI authorship. The gate cares about evidence, not who wrote the patch.

## verify: algorithm

Inputs: repository path, base ref, head ref (default `HEAD`), test command (CLI or config),
optional test files/globs, timeout.

1. Resolve base and head to commit SHAs.
2. Compute changed files with `git diff --name-only base...head` (diff from the merge-base).
3. Select changed test files: explicit `--test-file` paths, `test-globs`, or built-in naming
   conventions (test directories; `test_*.py`, `*_test.py`, `*.test.*`, `*.spec.*`, Java/Go
   patterns). If none, verdict `no_tests`.
4. Create two detached worktrees in a temporary directory: one at base, one at head.
5. Build a patch containing only the changes to the selected test files between merge-base and
   head (`git diff --binary merge-base head -- <tests>`), and apply it to the base worktree.
   (The base side must fail before the fix, so it needs the new tests but not the fix.)
6. Run the formatted test command on the base worktree = red run; run it on the head worktree
   = green run. The same command and test paths are used on both sides.
7. Classify each non-zero run:
   - `load_error`: the test runner reported a collection/load structure failure (pytest
     `ERROR collecting`, Jest `Test suite failed to run`, ...).
   - `environment_error`: the test command could not run properly (missing runner or modules
     without a failed-test summary, command not found, pytest exit codes 2/3/4/5, usage errors,
     ...).
   - `test_failure`: tests ran and failed.

   Then decide:

| Red (base) | Green (head) | Verdict |
|---|---|---|
| loads/runs, tests pass | passes | `not_proven` |
| test failure | passes | `proven` |
| load error | passes | `inconclusive` |
| tests pass | fails | `head_failed` |
| fails | fails | `head_failed` |
| either run is an environment error | — | `error` |
| either run times out | — | `error` |

`inconclusive` exists because a test that cannot load on base (new module, new fixture outside
the test patch) still yields a non-zero exit, but not evidence about behaviour. Classifying it as
`proven` would be misleading. Failures are never classified by searching for words like
`ImportError` anywhere in the output, because a normal assertion message can contain them
(a real false positive found during dogfooding; see the regression test in
`tests/test_verify.py`).

## Evidence semantics

- The check covers **only test files changed in the diff**; it does not run the rest of the suite.
- The base-side test patch contains only test-file changes. If tests depend on non-test changes
  in the PR, base may fail to load → `inconclusive`. This is a deliberate conservative choice.
- A red→green result demonstrates that the changed tests distinguish the base from head. It
  does not prove the tests are good, exhaustive, or that the fix is correct.
- Flakiness is not retried in 0.1.0. A timeout is reported, not swallowed.
- The tool never proves a negative for unrelated parts of a PR.
- Test infrastructure changes outside the selected test files (root `conftest.py`, test
  configuration, fixtures) are not applied to the base worktree.
- Default test-file selection treats every file under test-like directories as a test, including
  non-Python files. Use `test-globs` / `--test-file` to narrow it.
- If the project under test is installed editable in the environment, the base worktree may
  import head code and hide failures. Use `PYTHONPATH` or a clean environment. (Not automated in
  0.1.0.)
- `no_tests` exits 0 by default; `--fail-on-no-tests` (and the Action input) makes it exit 1.

## repro: workflow

1. Parse the issue URL (or accept a local issue JSON file). Fetch the issue with the GitHub REST
   API; `GITHUB_TOKEN`/`GH_TOKEN` is used if present.
2. Create a worktree at the requested ref and a prompt from the issue title/body/labels plus
   instructions (test-only changes, do not fix the bug, run the configured test command).
3. If an agent command is configured, run it with the worktree as cwd. `{prompt_file}` and
   `{worktree}` placeholders are substituted; `FAILTOPASS_PROMPT_FILE`, `FAILTOPASS_WORKTREE` and
   `FAILTOPASS_ISSUE_URL` are set in the environment. Model API keys are left intact because
   the agent needs them; GitHub tokens are cleared.
4. After the agent finishes, list files it changed (including untracked files). Any non-test
   file change is rejected (`non_test_changes`) because modifying source code could fake the
   failure.
5. Run the test command on the changed test files. A real test failure means `reproduced`; a
   pass means `not_reproduced`; a load error means `inconclusive`. Clean up the worktree unless
   `--keep` or no agent was run.
6. Optionally (future) the resulting test and the fix can be fed to `verify` for the green half.

## Trust and security model

- `verify` executes the repository's test command and test code. In a PR workflow that means
  executing untrusted code: use `pull_request` (not `pull_request_target`), request minimal
  permissions, and do not expose secrets.
- The test command is configuration read from the checkout (CLI/config). A PR can change it;
  that is equivalent to changing the test code itself. Keep workflow permissions minimal.
- `verify` creates no commits, pushes nothing, makes no GitHub API calls.
- `repro` reads untrusted issue text and passes it to an agent. Prompt injection is possible.
  The tool enforces a test-files-only outcome before certifying, but cannot prevent an agent from
  exfiltrating data or doing damage in its environment. Run it in a sandbox/VM for untrusted
  repos, and use a token with the least privilege for the issue read.
- Temporary worktrees and reports stay local; reports embed command output tails (up to 8000
  characters) — review before publishing if the output may contain sensitive data.

## Portability

- Python 3.10+; git required; `tomllib` only exists from Python 3.11, so on 3.10 config parsing
  is skipped (use 3.11+ if you want TOML config).
- Works on Windows and POSIX shells (`cmd.exe` or bash). The test command is run through the
  platform shell; test file lists are quoted for the platform.
- CI: `.github/workflows/ci.yml` runs the test suite on Python 3.10 to 3.13.

## Related work

Checked while designing this (GitHub search, December 2026):

- `talhayme/pr-witness` (3 stars) — runs the base branch's tests against a PR's code and checks
  the description; different question (old tests on new code, not new tests on old code).
- `prproof` (3 stars) — "prove your regression tests fail before the fix and pass after it";
  similar idea, early stage.
- `proofcheck-ai` (PyPI 1.0.3) — evidence checks that a PR does what it claims.
- `npm failfirst` — related fail-to-pass tooling.
- `fairpr/fairpr` (2 stars, Nov 2026) — policy checker for AI-slop PRs, benchmarked on 972 PRs.
- `Blue-B/slopguard` (66 stars) — quarantines AI-slop PRs and issues.

`failtopass`'s bet: start from the strongest verifiable signal (does the regression test fail
without the fix?), keep it local and zero-dependency, and pair it with an explicit agent
workflow for the earlier step (issue → failing test) instead of a suspicion score.

## Roadmap

- 0.2: PR comment workflow (opt-in), evidence artifacts, test-result awareness (tests that
  pass on both sides but never fail).
- 0.2: config read from the base ref for PR runs (so a PR cannot loosen its own gate).
- 0.3: language presets (pytest, npm test, cargo test, go test), flaky retry policy, and
  container-backed runs.
- 0.3: `repro` on issue labels (GitHub App) and a follow-up verify of an agent-written test
  plus the fix.
- Later: multi-pass evidence (mutation-lite), coverage deltas, evidence badges.

## Validation

See [validation/](validation/) for the issue-reproduction reports from real upstream issues and
the dogfooding runs of the verifier on real commits.

The dogfooding run found two classification/verdict bugs (a load-error substring false positive
and a base-pass/head-fail verdict gap), both fixed before finalizing 0.1.0, plus an environment-error gap
that is now reported as `error`. The remaining documented sharp edges are listed under
"Evidence semantics" above.

