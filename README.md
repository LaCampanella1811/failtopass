# failtopass

**No red, no green.** Evidence that a bug-fix PR's changed tests fail without the fix: they
must **fail on the base commit** and **pass with the fix**.

`failtopass` is a zero-dependency Python CLI and GitHub Action for maintainers. It writes a
Markdown + JSON evidence report you can attach to a PR, and it can hand an issue to a coding
agent to write the failing test in the first place.

English · [中文](https://github.com/LaCampanella1811/failtopass/blob/main/README.zh-CN.md)

Python 3.10+ · zero runtime dependencies · MIT

## Why

- "Tests pass" does not tell a reviewer whether the new test would have caught the bug.
- Polished PR descriptions, human or AI-assisted, can hide tests that assert nothing useful.
- Maintainers still reproduce the same issue by hand, on every review.

`failtopass verify` automates the check. It selects the test files changed between a base and
a head commit, creates throwaway worktrees at both commits, applies the changed tests (and
changed test-harness files) to the base worktree, and runs the same test command on both
sides. The base side should fail as a test failure; the head side should pass with positive
evidence that tests actually ran and passed. No model or network connection is needed.

## What it ships

| Piece | Purpose |
|---|---|
| `failtopass verify` | Red/green evidence gate for the test files changed between two refs. Runs locally and in the Action. |
| `failtopass repro` | Prepare a worktree and prompt for a coding agent to reproduce an issue with a failing test, optionally run your agent, then certify the test and optionally check a fix ref. Local CLI only. |
| GitHub Action (`action.yml`) | Run `verify` on `pull_request`, append the report to the step summary, and expose the verdict and report path. |

## Install

The repository is public and tagged `v0.1.0`. The PyPI distribution is `failtopass-cli`;
install it from PyPI, or from the tagged source:

```bash
python -m pip install failtopass-cli==0.1.0
# or from the tagged source:
python -m pip install "git+https://github.com/LaCampanella1811/failtopass@v0.1.0"
# or from a checkout:
git clone https://github.com/LaCampanella1811/failtopass
cd failtopass
python -m pip install -e .
```

The PyPI distribution is named `failtopass-cli` because `failtopass` is too similar to the
existing [`fail-to-pass`](https://pypi.org/project/fail-to-pass/) project; the command and import
name remain `failtopass`.

The Action snippets below use `LaCampanella1811/failtopass@v0.1.0`; pin a tag or commit SHA (see
[GitHub Action](#github-action)).

You need Git and Python 3.10+, and the project's test dependencies installed in the
environment that runs failtopass. It runs your test command inside temporary worktrees and does
not create a virtualenv or install anything, so a project installed editable can shadow the
base worktree (see [Limits and trust](#limits-and-trust)). For `repro` you also need an agent
command that takes a prompt non-interactively, plus the issue (a GitHub URL, or `--issue-json`).

On Python 3.10, TOML config requires `tomli` (`python -m pip install tomli`). Without it,
`tomllib` is unavailable and both commands skip config entirely: `verify` needs `--test-cmd`
and explicit selection, timeout and pass-evidence flags, and `repro` needs `--test-cmd` (and
any selection/timeout/pass-evidence flags). Python 3.11+ reads TOML with the standard library.
The test suite needs `tomli` on 3.10 as well (CI installs it on that job); without it, 13 CLI
TOML tests and one verify TOML test are skipped and other TOML-dependent tests fail.

## Quick start: verify locally

`verify` reads its configuration from the commit you pass as `--base`, never from `HEAD` or
the working tree. That commit is normally the target branch tip, which the PR author does not
control. Commit the config on that branch (or pass an explicit `--test-cmd`):

```toml
# .failtopass.toml on the base ref (or [tool.failtopass] in that ref's pyproject.toml)
test-command = "python -m pytest -q {tests}"

# optional
test-globs = ["tests/**"]
timeout = 900
pass-evidence = "summary"
```

Then, from the repository you want to check:

```bash
failtopass verify --base origin/main
# or, when the base ref has no failtopass config:
failtopass verify --base origin/main --test-cmd "python -m pytest -q {tests}"
```

How the arguments work:

- `--repo` is the repository path (default: current directory). `--base` is required and
  resolves to a commit; branches, tags and remote refs work. `--head` defaults to `HEAD`.
- The diff is `merge-base(base, head)..head`, not `base..head`. Pass the target branch tip;
  passing a commit further back includes everything since its merge-base. The base worktree is
  checked out at `--base`, and the test/harness patch from the merge-base to head is applied to
  it. If the target branch changed those same files since the merge-base, the patch can
  conflict; that is an `error` note, not guessed around.
- `{tests}` is replaced by the selected changed test files, quoted for the platform shell;
  without `{tests}` the files are appended. The same command runs on both sides.
- Selection precedence: `--test-file` (repeatable), `--test-glob` (repeatable), base config
  `test-files`, base config `test-globs`, built-in naming rules. Only changed `--test-file`
  paths are selected; unchanged or missing ones are skipped and listed in the notes. A path
  selected explicitly (or by a glob/config pattern) is treated as a test even if it does not
  look like one: it is applied to base and passed to the runner. Harness files are the exception
  and are never passed as tests.
- A test renamed to a new test path runs under the new path. A change with no added or modified
  test file (deletion or rename-away only) is `no_tests`, with a note listing what was removed.
  `--fail-on-no-tests` makes `no_tests` exit 1.
- `--json FILE` and `--markdown FILE` write the reports; Markdown is also printed to stdout.
  A report that cannot be written exits 2 with a message; if both are requested and the first
  target fails, the later one is not attempted. Files are written before printing.
- Built-in selection treats every file under `test`, `tests`, `__tests__`, `spec` or `specs`
  as a test, including non-Python files, plus names such as `test_*.py`, `*_test.py`,
  `*.test.*`, `*.spec.*`, `*Test.java`, `*Tests.java` and `*_test.go`. Narrow it with globs or
  explicit paths. Changed harness files (below) are not run as test cases.

### Sample report

Trimmed output for a small repo where `calc.add` was fixed and `tests/test_calc.py` was added
(no harness files changed in this example); `calc.py` and `docs/notes.md` are not applied to
base:

```text
# failtopass evidence report

**Verdict: PROVEN (test fails on base, passes on head)**

- base: 2072e41d6a780e03da79847ca5e3eef2aad439e3
- head: 885a0e385a50b93fdb32daccef6e4904be73b3df
- test files: `tests/test_calc.py`
- non-test files (not applied to base): `calc.py`, `docs/notes.md`
- test command: `python -m pytest -q "tests/test_calc.py"`

## Red: test changes applied to base

### Run on base

- command: `python -m pytest -q "tests/test_calc.py"`
- exit code: 1
- status: failed
- failure kind: test_failure
- duration: 0.53s

~~~
FAILED tests/test_calc.py::test_add - assert -1 == 5
1 failed in 0.16s
~~~

## Green: full change at head

### Run on head

- command: `python -m pytest -q "tests/test_calc.py"`
- exit code: 0
- status: passed
- pass evidence: passed
- duration: 0.41s

~~~
1 passed in 0.03s
~~~

## Notes

- Changed files NOT applied to the base worktree: calc.py, docs/notes.md. Only selected changed
  tests and recognised test-harness files are applied to base, ...

---
Generated by failtopass 0.1.0. No red, no green.
```

When harness files changed, the report also has a `- test harness files: ...` line and a note
that they were applied to the base worktree. Output tails are capped at the last 8000
characters per run. The JSON report carries the same data: `verdict`, `proven`, `base_sha`,
`head_sha`, `test_files`, `harness_files`, `non_test_files`, `test_command`, `red`, `green`,
`notes`, `tool` and `tool_version`; [design.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/design.md#reports-and-json) lists the run
fields.

### Verdicts

| Verdict | Exit code | Meaning |
|---|---|---|
| `proven` | 0 | The base run failed as a test failure, and the head run passed with positive pass evidence. |
| `no_tests` | 0 (1 with `--fail-on-no-tests`) | No test files were added or modified. Deletion-only and harness-only changes land here with notes. |
| `not_proven` | 1 | The changed tests also passed on base (positive pass evidence on both sides), so they do not demonstrate the fix. |
| `inconclusive` | 1 | No behavioural red/green evidence: base could not load while head passed; base exited 0 without positive pass evidence while head passed; head exited 0 without positive pass evidence; or both sides failed to load. |
| `head_failed` | 1 | Head failed: a test failure, or a load error not paired with a base load error; base may have passed or failed. |
| `error` | 1 | The check could not be completed: bad ref, missing/invalid config, patch conflict, a symlinked harness file, a test command that could not run or timed out, an unquotable test path, or a non-zero exit when the runner's summary reported no failing tests (coverage/lint/tooling failure). |

`no_tests` is decided before the test command is resolved, so a repository with no base config
and no test changes reports `no_tests`, not `error`. A change that touches only harness files
reports `no_tests` and still lists `harness_files`. CLI usage errors, invalid `repro` input
(bad issue JSON, wrong config types) and report write failures exit 2.

### What counts as passed

An exit code of 0 is not enough, on either side. Set the rule with `pass-evidence` in the base
config, `--pass-evidence` at the CLI, or the Action input. Three modes:

| Mode | Exit-0 run counts as passed when |
|---|---|
| `summary` (default) | A recognised runner summary reports at least one real passed test and no failed/errored tests, skips, pending/todo/ignored/cancelled tests, or xfail/xpass results. |
| `summary-allow-skipped` | A recognised summary reports at least one real passed test and no failures/errors; skipped, pending, ignored, cancelled and xfail/xpass results are allowed and noted. An all-skipped run is still rejected. |
| `exit-code` | There is no recognised summary (custom runner): exit code 0 alone is accepted. A recognised summary that reports failures, skips, xfails or no tests is still rejected. |

Recognised summaries are pytest, unittest, Jest, Mocha, `node --test`, `cargo test` and
`go test -v`. Vitest is detected as a known runner and Ruby/TypeScript have load-error markers,
but their passing summaries are not parsed: those projects need `exit-code` (or a wrapper that
emits a recognised summary). Go needs `-v`: a bare `ok pkg` cannot distinguish a `t.Skip` test
from a passing one, so it is unverified unless you use `exit-code`.

For pytest 9, subtest counts (`N subtests passed/failed/skipped`) are parsed: subtest failures
count as failures and subtest skips (including subtest xfail/xpass) as skips, while subtest
passes do not satisfy the "at least one real passed test" requirement. Test output printed
before pytest's progress output (for example a summary-like line printed with `-s`) is ignored.
If more than one pytest summary line appears after the progress output (for example from an
`atexit` hook, a wrapper running pytest twice, or a test printing one after the summary), pass
evidence is ambiguous and rejected; unittest requires exactly one `Ran N tests`/`OK` pair.

A green run with no tests, an empty run, or a summary the parser does not recognise is
unverified. The report's `- pass evidence:` line and notes say which case applied; the JSON run
object carries `evidence`, `passed`, `skipped`, `failed`, `xfailed`, `xpassed` and `note`.

### How failures are read

Failures are classified structurally from the runner's output and exit code (banners, summaries,
exception forms, exit codes), not by keyword search. pytest and unittest get the most structural
handling; other recognised runners use their standard markers, and unknown runners fall back to
exit code and environment patterns. The decision order is in
[design.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/design.md#failure-classification).

- **Load error** (collection/startup crash, lazy import of a head-only module, Go build failure,
  Cargo/TypeScript compile error, Ruby `LoadError`, Jest suite load failure, a Node test file
  that cannot resolve a module in spec or TAP reporter output): tests did not run. A base load error with a passing head, or
  load errors on both sides, gives `inconclusive`; a base load error with a failing head gives
  `head_failed`, as does a head load error unless base also failed to load.
- **Environment error**: missing runner/command, usage errors, missing modules at runner start,
  npm/make failures, pytest exit 2/3/4/5 without a failing-test summary, shells 126/127, or a
  non-zero exit when the runner's summary reports no failing tests (coverage threshold, lint
  step, `pytest && lint`, a skipped run exiting 1, unittest `OK` with one or more runs). A
  column-0 `FAILED ...` line (for example `FAILED lint check` from a wrapper or test print) is
  not a pytest failure entry: only `FAILED`/`ERROR` entries inside pytest's real short-summary
  section, in pytest's nodeid/file shape, count. Gives `error`, never `proven`.
- **Test failure**: tests ran and failed. A wrapper exiting 2 while pytest reports failing tests
  is a test failure. **Timeout**: `error` (`--timeout` seconds per run; default 900 or config).
- Captured or `-s` output containing fake section headers, block headers, collection banners,
  terminal lines or `Interrupted` lines is handled structurally: a terminal summary only ends a
  capture at the end of output, `-rN`/`--no-summary` disables the short-summary anchor, and a
  collection error must be claimed by pytest's own summary after the last failure section (or
  a real short-summary `ERROR` entry). Output after pytest's last terminal summary line is
  dropped. Two residuals remain: a test that prints a complete fake failure block in
  summary-suppressed output (`-rN` or `--no-summary`) can still make a real failing run
  `inconclusive`, and fake text printed after pytest's summary by a test that also prints its
  own terminal summary line is post-summary input. Test output and harness are trusted code.
  ANSI is stripped and `--tb=native` is handled.
- Suppressed failure detail (`--no-summary`, `--tb=no -rN`) is treated as a load error, so a
  real assertion failure there gives `inconclusive`; `--tb=no` alone and `-rN` alone keep enough
  detail. A plugin or wrapper that hides output (`-p no:terminal`) leaves a failing run an
  environment error and a green run unverified.

## GitHub Action

The Action runs `verify` only. It sets up Python 3.12, installs failtopass from the action
checkout, runs it against the PR, appends the Markdown report to the step summary, and exposes
`verdict` and `report` outputs. `repro` is a local CLI workflow, not an Action input.

The Action is tagged `v0.1.0` (commit `c6f17e3`) and has been run on GitHub against that tag in
a smoke pull request; see [Validation](#validation). Use `LaCampanella1811/failtopass@v0.1.0` (or
a commit SHA) in `uses:`; `@v0` is not a moving tag. The example workflow in
[examples/workflows/failtopass.yml](https://github.com/LaCampanella1811/failtopass/blob/main/examples/workflows/failtopass.yml) is a starting point.

```yaml
name: evidence
on: pull_request
permissions:
  contents: read
jobs:
  failtopass:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: actions/setup-python@v7
        with:
          python-version: '3.12'
      # Install the project's test dependencies; failtopass runs your test command in worktrees.
      - run: python -m pip install -e . pytest
      - id: failtopass
        uses: LaCampanella1811/failtopass@v0.1.0
        with:
          base: ${{ github.event.pull_request.base.sha }}
          test-command: python -m pytest -q {tests}
```

`fetch-depth: 0` makes the base commit available locally. `persist-credentials: false` keeps the
checkout token out of `.git/config` while PR test code runs. Keep `permissions` minimal and
trigger on `pull_request`, never `pull_request_target`.

| Input | Notes |
|---|---|
| `base` | Required. PR base SHA; config is read from it and the diff is `merge-base(base, head)..head`. |
| `test-command` | Trusted override; empty reads the base ref's `.failtopass.toml`/`pyproject.toml`. A PR cannot change it. |
| `test-file`, `test-glob` | Whitespace/comma-separated; override base config selection and auto-discovery. |
| `timeout` | Seconds per run; empty uses base config's `timeout`, else 900. |
| `pass-evidence` | `summary`, `summary-allow-skipped` or `exit-code`; empty uses base config, else `summary`. |
| `fail-on-no-tests` | `'true'` makes `no_tests` exit 1 (default `'false'`). |

On `pull_request`, the example checkout checks out GitHub's merge ref by default, so `HEAD`
(the green run) is the PR merged into the base branch, not `pull_request.head.sha`. To grade
the raw PR head, set `ref: ${{ github.event.pull_request.head.sha }}` on the checkout step.

Outputs: `verdict` (a verdict, or `error` when the Action rejects an input before verify runs
or failtopass exits before writing a report) and `report` (the Markdown report's absolute path
under `RUNNER_TEMP`, outside the checkouts, or empty when no report was written, including
rejected inputs). `RUNNER_TEMP` is removed at the end of the job; upload
`steps.<id>.outputs.report` with `actions/upload-artifact` to keep it.

The Action removes `GITHUB_STEP_SUMMARY`, `GITHUB_ENV`, `GITHUB_OUTPUT`, `GITHUB_PATH`,
`GITHUB_TOKEN`, `GH_TOKEN` and the `ACTIONS_*` runtime/token variables from the verify process,
and `verify` removes the same variables from test children. Reports are written under
`RUNNER_TEMP`, read back for the step summary and output, and never placed in the PR-writable
workspace. PR test code still runs with the rest of the ambient environment, network access
and filesystem write access. See [Security](#security).

## Reproducing an issue with a coding agent

`repro` creates a detached worktree at the chosen commit, builds a prompt from a GitHub issue
(or local issue JSON), and can run your agent inside the worktree. Afterwards it checks what
changed, refuses to certify if any changed path is outside the test selection, runs the changed
test files on that commit, and reports what happened. It ships no model: bring Codex CLI, Claude
Code, DSH, Aider or any command that takes a prompt non-interactively.

```bash
failtopass repro https://github.com/psf/requests/issues/6102 \
  --repo . --workdir ../failtopass-issue-6102 \
  --agent-cmd 'YOUR_AGENT_NONINTERACTIVE_COMMAND "{prompt_file}"' \
  --test-cmd 'python -m pytest -q {tests}'
```

`{prompt_file}` and `{worktree}` are substituted in `--agent-cmd`, which runs with the worktree
as cwd. The agent gets `FAILTOPASS_PROMPT_FILE`, `FAILTOPASS_WORKTREE` and
`FAILTOPASS_ISSUE_URL`; `GITHUB_TOKEN` and `GH_TOKEN` are cleared, while model API keys and the
rest of your environment are inherited. stdout/stderr are saved to `agent.log` and not streamed
while it runs. A non-zero agent exit is noted but does not decide the verdict: a failing test the
agent left still gives `reproduced`. The prompt tells the agent not to fix the bug, to write a
minimal failing test, and that only paths matching the selected test rules count (root-level
helpers and fixtures outside those paths are rejected as non-test changes). Commits are
detected even though the prompt asks for working-tree changes.

Configuration is read from the working tree of `--repo` (`.failtopass.toml`, else
`[tool.failtopass]` in `pyproject.toml`): `test-command`, `test-globs`, `timeout` (default 1800
seconds, for the agent and each test run) and `pass-evidence` (`summary` or `exit-code`).
`--test-cmd`, `--test-glob`, `--timeout` and `--pass-evidence` override it. `test-files` is a
`verify` setting; `repro` uses `test-globs` or the built-in rules. `summary-allow-skipped` is a
`verify` mode only: setting it in config makes `repro` stop with a config error that says to
pass `--pass-evidence summary` (or `exit-code` for a custom runner). The `pass-evidence`
resolved at preparation is stored in the work-directory state; on resume the order is explicit
flag, working-tree config, recorded state, then `summary`, and a per-run override is not written
back to the state. Config values are type-checked before a
worktree is created; a wrong type exits 2, while a missing/empty `test-command` gives an `error`
verdict before any worktree. A malformed working-tree config blocks `repro` unless `--test-cmd`
is given; then the unreadable config is ignored with a warning, and malformed `test-globs` is
ignored when an explicit command or glob is given.

### Artifacts and keeping the worktree

The work directory (explicit `--workdir`, or a temp directory whose path is printed) holds:

| Path | What it is |
|---|---|
| `prompt.md` | The generated prompt; never overwritten on reuse. |
| `.failtopass-repro.json` | State for resuming: repo, ref, prepared commit, worktree, issue, test command, test globs and `pass-evidence`. |
| `repo/` | The detached git worktree at the prepared commit. Kept by default. |
| `agent.log` | Agent stdout + stderr when an agent ran (including timeout and error paths). |
| `changes.patch` | Net diff from the prepared commit to the final worktree state for every changed non-generated path: committed, uncommitted and untracked files, deletions, renames and binary files. Applies with `git apply` to a clean worktree at the prepared commit. Written when certifying or after an agent run (including timeout/error and refused-agent paths); empty when nothing changed; not written for a fresh `prepared` run. |

The worktree is kept by default, so a failed or timed-out run never loses the test. `--cleanup`
removes it only after artifacts are saved; the note gives the `git worktree add` + `git apply`
commands to recreate it. `--keep` is a deprecated no-op. Cleanup is skipped and the worktree is
kept when `changes.patch` could not be written or is empty while changes exist, when the
worktree already had changes and `--agent-cmd` was refused, and for a prepared worktree.
`repro` warns when `--workdir` is inside the target repository (it appears as untracked files
there); prefer a directory outside the repository or add it to `.gitignore`.

Generated caches (`__pycache__`, `.pytest_cache`, `.coverage*`, `junit*.xml`, egg-info and
similar) are listed in `ignored_files`, not counted as changes and not put in `changes.patch`.
`changed_files` is the net change against the prepared commit; `committed_files` and
`working_tree_files` are informational. Committed-then-reverted work is not a change: it gives
`no_changes`, an empty patch and a note. The JSON report carries verdict, issue/commit identity,
artifact paths, changed/ignored/test files, the test and fix run objects, `fix_verified` and
notes; [design.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/design.md#report-and-json) lists every field.

### Prepared, manual, certify

Without `--agent-cmd`, `repro` creates the worktree and prompt; if the worktree has no changes
it stops with `prepared` (exit 0). If changes already exist (you ran your agent or edited
files), it certifies them. Run your agent (or edit `prompt.md`) and re-run with the same
`--workdir` and without `--agent-cmd` to certify existing changes:

```bash
failtopass repro --repo . --workdir ../failtopass-issue-6102 --test-cmd 'python -m pytest -q {tests}'
# run your agent inside ../failtopass-issue-6102/repo
failtopass repro --repo . --workdir ../failtopass-issue-6102 --json failtopass-repro.json
```

On reuse the state is validated first. A non-empty directory without failtopass state, corrupt
state, another repository or issue, a missing/unregistered worktree, or a different explicit
`--ref` is refused without touching files; a moved `HEAD` with no `--ref` reuses the prepared
commit with a note. Omitted `--test-cmd`, `--test-glob` and `--pass-evidence` fall back to the
state (explicit flag and working-tree config take precedence); notes say when state values are
used and when `prompt.md` was generated for different instructions. `prompt.md` is regenerated only if missing. `--agent-cmd` on a worktree with
changes is refused (patch saved, worktree kept) so the agent cannot overwrite prior work. If no
flag, config or state supplies a test command, resume fails with a message and leaves the
worktree and prompt alone. Use a new `--workdir` for a different issue, ref or prompt.

### Checking a fix ref

`--fix-ref REF` adds a green half to a `repro` run that produced a test failure:

```bash
failtopass repro --repo . --workdir ../failtopass-issue-6102 --fix-ref origin/fix-6102
```

The red and green runs must see the same test-side files. The check needs a saved non-empty
`changes.patch` and a fix ref that resolves and differs from the prepared commit (same commit ->
`fix_failed`; unresolved ref or missing patch -> `fix_unverified`). If the fix ref changes any
test-side path relative to the prepared commit (a harness file, a built-in test path, or a
path matching the effective `test-globs`; additions, edits and removals all count), that
test-side state is applied to a temporary worktree at the prepared commit together with
`changes.patch`, and the tests run again: the test must still fail as a test failure. If it
passes with positive evidence, the failure came from test-side changes that exist only at the
fix ref, and the verdict is `not_reproduced`; when the base run had failed and only this replay
passed, the report label reads `NOT REPRODUCED (test passes on the prepared commit once the fix
ref's test-side changes are applied; the failure is not from the source fix)`. If the red replay
cannot run/load, times out, or exits 0 without positive evidence, the verdict is
`fix_unverified`. Otherwise the green side runs at the fix commit with `changes.patch` applied:
exit 0 with positive pass evidence gives `reproduced` with `fix_verified: true` (label
`REPRODUCED AND FIX-VERIFIED`); a test failure gives `fix_failed`; a timeout, load/environment
error or unverified exit 0 gives `fix_unverified`. The red replay is recorded as `fix_red_test`
in JSON and shown in the report.

Positive evidence follows the resolved `pass-evidence` mode (`summary`, or `exit-code` when
configured or passed with `--pass-evidence exit-code`). Test-side changes at the fix ref are
replayed on the red side rather than refused by filename, so a fix that adds its own tests or
touches harness files is accepted when the test still fails with those changes on base, and
rejected when they make it pass. Two glob caveats: with a narrow glob such as
`checks/*_check.py`, a fix-ref helper in the selected test file's own directory that does not
itself match the glob is not replayed; a note names it as a trusted fix-side change. Helpers
higher in the tree (for example at a glob root above a nested selected test directory) are also
not replayed and stay trusted without that note. With a broad glob such as `*.py`, the fix
ref's production source matches, so the fix itself is replayed on red and the result can come
out `not_reproduced`; keep test globs scoped to test paths. A patch conflict on either side
(for example the fix already edits the same test file) is `fix_unverified`; run
`failtopass verify` on that PR. Fix worktrees are temporary. When `--fix-ref` was requested but
not reached, a note says why.

The fix ref's test-side changes are replayed; its non-test changes are trusted as the fix,
with the same residual trust as any changed non-test file. A fix-to-pass result still does not
prove the failure was caused by the reported bug or that the fix is correct.

### Issue input

Pass a GitHub issue URL, a local JSON file (`--issue-json FILE`), or both. A URL is fetched from
the GitHub REST API (`GITHUB_TOKEN`/`GH_TOKEN` is used if set; without it the API rate limit
applies); network, HTTP and JSON read errors are clean exit-2 errors. Local JSON is UTF-8 (a BOM
is accepted) and must be an object: `title`, `body` and `html_url` are strings or null; `labels`
is a list of strings or objects with a string `name`; `user` is an object with a string `login`;
other fields are ignored. Arrays, scalars, `null` and wrong field types exit 2 before any
worktree or work directory is created. If both a URL and JSON are given, their GitHub identities
must agree and the URL fills in a missing `html_url`. A work directory prepared from a JSON
without `html_url` can be resumed with an issue URL; the state adopts it (matched by title when
both sides have one) and a later different URL is refused.

### Repro verdicts

| Verdict | Exit code | Meaning |
|---|---|---|
| `reproduced` | 0 | The changed test files fail as a test failure on this commit. Without `--fix-ref`, any failing test (including `assert False`) qualifies. |
| `reproduced` + `fix_verified: true` | 0 | Also passes at the fix ref with positive pass evidence, with a clean red comparison under the fix ref's test-side changes. Label: `REPRODUCED AND FIX-VERIFIED`. |
| `prepared` | 0 | No agent command and no changes in the worktree: worktree and prompt are ready; nothing certified yet. |
| `no_changes` | 1 | The net change is empty. Committed-then-reverted work counts as empty. |
| `not_reproduced` | 1 | The base run exited 0 with positive pass evidence, or `--fix-ref`'s red comparison passed under the fix ref's test-side changes (the report label says the failure is not from the source fix). |
| `inconclusive` | 1 | The test could not load, or exited 0 without positive pass evidence (skipped/xfailed/no tests/unrecognised summary). |
| `non_test_changes` | 1 | Changed paths include something outside the test selection. Tests are not run; the report says how to revert the non-test files and re-certify. |
| `agent_timeout` | 1 | The agent exceeded `--timeout`. Log, partial changes and patch are saved; worktree kept by default. |
| `fix_failed` | 1 | The test fails at the fix ref as a test failure, or the fix ref is the prepared commit. |
| `fix_unverified` | 1 | The fix ref could not be validated: unresolved ref, missing patch, red comparison not comparable, patch conflict, timeout/load/environment error at either side, or exit 0 without positive pass evidence. |
| `error` | 1 | The run could not be prepared or completed: bad repo/ref, missing test command, no changed test paths exist, an unquotable platform path, test environment error or timeout, existing changes with `--agent-cmd`, or an inspection failure. |

The base run uses the same pass-evidence rules as `verify` (with the resolved mode, and no
`summary-allow-skipped`): exit 0 gives `not_reproduced` only with positive evidence, otherwise
`inconclusive`. The `test`, `fix_test` and `fix_red_test` run objects in JSON carry the
pass-evidence fields. A non-test change is rejected before tests run; the note gives recovery
steps for working-tree and committed non-test changes (changes are measured against the prepared
commit, so restoring the non-test files in the worktree is enough; `git reset --mixed` is
optional if you also want to drop the agent's commits).

## Limits and trust

`failtopass` gives specific, re-runnable evidence and states what it does not establish.

**`proven` is file-level, not per-test.** `verify` compares two runs; it does not identify a
per-test fail-to-pass pair. A pre-existing failing test in the same changed file can make base
fail while a weak new test passes at head, and the verdict is still `proven`. Test files are not
compared with their previous version, so rewriting or weakening an existing test in the same
file is not flagged (deletion-only changes are `no_tests`; deletions inside a modified file are
not flagged). `proven` means "the changed test files fail under base + changed tests + harness
and pass at head", not "the new test catches the bug" or "the fix is correct".

**Changed files not applied to base are listed and trusted.** The base worktree gets the
selected changed tests, deleted/renamed-away test paths, and changed harness files. Every other
changed path keeps its base state on the red side and its head state on the green side: source
and data files, docs, and unselected test-path files (helpers, fixtures) when selection is
narrowed. A test that reads changed source text or data, expects a new or modified file, or
inspects git state can fail on base and pass at head for reasons unrelated to the fix. The
report lists `- non-test files (not applied to base): ...` (JSON key `non_test_files`; the note
says "Changed files NOT applied to the base worktree"). Review that diff; this residual trust
cannot be removed by the test-patch design.

**Harness files are trusted PR-controlled code.** Changed harness files are applied to base so
both sides run under the same harness: `conftest.py`, pytest/tox/pyproject/setup/coverage config,
Jest/Vitest/Vite/Mocha/package/tsconfig/Babel config, `Makefile`/`makefile`/`GNUmakefile`,
`justfile`, `noxfile.py` (case-insensitive basename; full list in
[design.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/design.md#harness-symmetry-and-residual-trust)). A harness can read the
checkout, git state or source and behave differently on base and head; a symlinked harness file
at head is refused with `error`. Treat the harness as trusted for the PR, and run untrusted PRs
in a sandbox.

**Pass evidence is summary-based.** The modes trade strictness for coverage: `summary` rejects
any skip/xfail, `summary-allow-skipped` accepts at least one real pass alongside them,
`exit-code` trusts the exit status when no recognised summary exists (a custom runner that
silently skips and exits 0 is accepted there). `summary-allow-skipped` is `verify`-only and
trusts Go `--- PASS:`/`--- SKIP:` lines printed by tests alongside real skips. Output
is parsed as text: a wrapper that hides or rewrites output can defeat the parser. Test output
printed before pytest's progress output (for example with `-s`) is ignored; a second summary
line after progress (for example from an `atexit` handler or a wrapper running pytest twice)
makes pass evidence ambiguous and rejected. Output after pytest's last terminal summary line
is dropped; fake post-summary text that includes its own terminal summary line is a residual, as
is a complete fake failure block printed inside captured output under `-rN`/`--no-summary`
(conservative `inconclusive`). Test code and harness are trusted for the run.

**Runs are single-shot.** Each side runs once; flakiness is not retried or measured. A timeout
is `error`, and killing the shell does not kill every child process, so a timed-out run can take
longer than `--timeout` and leave stray processes (same for the `repro` agent). failtopass does
not create a virtual environment or install dependencies; an editable install in the active
environment can make base import head code and hide failures. Use `PYTHONPATH` or a clean
environment.

**Platform.** On Windows, selected test paths are double-quoted so ``& | < > ^ ( ) ; , = $ ` ~``
and spaces are literal; `%`, `!`, `"` and control characters are refused with a clear error (in
`repro`, an `error`/`fix_unverified` note). POSIX uses `shlex.quote`. Paths containing `[]` are
passed literally but pytest itself rejects explicit `[]` paths. On Python 3.10 without `tomli`,
TOML config is skipped. On Windows consoles with a legacy code page (for example GBK),
characters the console cannot encode are replaced (shown as `?`) in printed output; UTF-8
consoles are unchanged, and `--json`/`--markdown` files are written as UTF-8 before printing,
so console encoding cannot lose a report. Test children still inherit the ambient environment
and encoding: if your tests print non-ASCII under `-s` on a legacy-code-page host, a Python
test can raise `UnicodeEncodeError` inside the child (reported as `head_failed`); run the CLI
with `PYTHONIOENCODING=utf-8` (children inherit it) in that case.

**`repro` limits.** Without `--fix-ref`, `reproduced` only means a test fails on this commit;
`assert False` qualifies. `--fix-ref` checks the replay rules above but not the failure against
the issue's traceback or the fix's correctness. The prompt uses the issue title, body, labels,
author and URL; comments and linked PRs are not read. Runs are single-shot. The agent runs with
your ambient environment (GitHub tokens cleared), so a malicious agent or prompt injection can
exfiltrate data or modify the machine; use a sandbox or VM. `repro` reads config from the working
tree, not a base ref; `verify` is the base-ref-pinned gate. Helpers and fixtures must live inside
selected test paths. Under narrow test globs, a fix-ref helper in the selected test file's own
directory that does not match the glob is trusted as a fix-side change and named in a note;
helpers higher up stay trusted without that note. Broad globs that match source files replay
the fix on red.

**No tamper detection or baseline.** No sealed oracle, no hash of previous test content, no
per-test result map, no related-regression check, no coverage or mutation hint.
See [Related work](#related-work).

## Security

- **Running PR test code is running untrusted code.** Use a hosted runner, `pull_request` (never
  `pull_request_target`), `contents: read`, no secrets, and `persist-credentials: false` on
  checkout. The Action removes workflow command files, tokens and `ACTIONS_*` runtime variables
  from the verify process and writes reports under `RUNNER_TEMP`; `verify` removes the same
  variables from test children. The runner's command files still exist under `$RUNNER_TEMP`, and
  test code runs on the same filesystem with the rest of the ambient environment and network
  access. The env scrub is defense in depth, not a sandbox.
- **Config trust for `verify` is base-ref based.** The command, selection, timeout and
  pass-evidence mode come from the `--base` commit or trusted inputs; a PR cannot change them by
  editing HEAD or the worktree. The base ref itself is trusted. `repro` reads config from the
  working tree.
- **Harness and changed files.** Harness files are PR-controlled code applied to both sides;
  other changed files are not applied and are listed. Neither replaces reviewing the PR. See
  [Limits and trust](#limits-and-trust).
- **Reports contain untrusted output.** Tails (up to 8000 characters), agent output and issue
  text are untrusted. Untrusted fields are code-spanned or fenced with content-derived
  delimiters, notes are escaped, and the verdict and SHAs stay outside. Read a report as
  untrusted data before publishing; raw ANSI can remain in tails from `--color=yes`.
- **`repro`.** Issue text goes into the prompt; prompt injection is possible. `repro` clears
  `GITHUB_TOKEN`/`GH_TOKEN` for the agent, uses a token only for the issue read, and never posts
  comments, labels or pushes. It cannot stop an agent from exfiltrating data or damaging its
  environment; use a sandbox or VM and a least-privilege token. Artifacts are plain local files.
- **No writes.** `verify` makes no GitHub API calls and creates no commits; `repro` only reads an
  issue (unless given local JSON). Neither pushes or comments.

## Related work

The fail-to-pass idea has company. These are the closest projects as of December 2026; all are
early and small, and several do parts of this job with more machinery than failtopass has.

- [fail-to-pass](https://pypi.org/project/fail-to-pass/) (PyPI; Apache-2.0) is the closest in
  name and scope: per-test transition classification from repeated structured runs, Go `test
  -json` and Vitest JSON, base/head snapshots, and a composite Action. It goes deeper on per-test
  evidence than failtopass does today; its existence is also why our PyPI distribution is named
  `failtopass-cli`.
- [proofcheck-ai](https://github.com/bhaskargurram-ai/proofcheck) ([PyPI](https://pypi.org/project/proofcheck-ai/))
  is the closest overlap: a claims-first PR evidence system with changed tests on base and head,
  per-test outcomes from JUnit XML, config read from the base commit, issue-reproducer replay,
  diff-hunk ablation, an optional LLM test writer and a proof-card comment from a three-zone
  workflow. It is broader and heavier; failtopass is a zero-dependency CLI plus composite
  Action. One deliberate difference: proofcheck counts a test that only fails to import/collect
  on base as fail-to-pass evidence; failtopass reports that as `inconclusive`.
- [FailGate](https://github.com/san086041-glitch/FailGate) ([PyPI](https://pypi.org/project/failgate/))
  writes and seals its own pre-fix pytest exam at issue time, then grades fix PRs against it
  with tamper and related-regression checks in Docker. That is a stronger oracle than failtopass
  has today; failtopass audits the PR's own tests and wraps your agent locally, with no sealed
  oracle or tamper checks.
- [pr-witness](https://github.com/talhayme/pr-witness) runs the base branch's tests against PR
  code to catch hidden regressions, rewritten expectations and skip inflation. That is the
  inverse direction and complementary; failtopass does not compare old and new test content.
- [failfirst](https://github.com/BenMalaga/failfirst) (npm) is a narrow zero-dependency Node CLI
  asking the same fail-before/pass-after question with per-test verdicts; Node-only, with no
  base-ref config, Action or issue workflow.
- [prproof](https://github.com/pedronav1310/prproof) is a TypeScript agent gate with
  readiness/verdict phases and a full-suite guard; file-level, unpublished and inactive.
- [fairpr](https://github.com/fairpr/fairpr) and
  [slopguard](https://github.com/Blue-B/slopguard) triage contribution policy and AI-slop
  signals; neither checks whether a PR's tests fail without the fix. They are complementary;
  failtopass does not try to detect AI authorship.

failtopass's bet: start from the cheapest strong signal a maintainer can re-run locally (do the
changed tests fail without the fix and pass with it?), state the evidence and its limits
plainly, and wrap the user's own agent for the earlier step (issue to failing test) instead of
shipping a model or a service.

## Validation

- Three real issues were reproduced **by hand** by independent agents before `repro` existed,
  as minimal offline tests that fail on upstream code for the reported reason, with local
  candidate fixes that flip them to green: psf/requests #6102 and #4965, and pallets/jinja #758
  (all still open upstream as of 2026-12-16). Reports and patches are in
  [docs/validation/](https://github.com/LaCampanella1811/failtopass/tree/main/docs/validation).
- `verify` was dogfooded on five real merged commits in more-itertools and loguru plus four
  negative/crafted cases. The original 0.1.0 run found classification and verdict bugs; after
  the base-ref config, pass-evidence and harness hardening, the same nine commit pairs were
  re-run on the final build and all returned the expected verdicts. Details and per-case
  results are in [docs/validation/README.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/validation/README.md).
- The release tree (tag `v0.1.0`, commit `c6f17e3`) has 383 tests (177 verify, 39 CLI, 167
  repro). CI run [49845620733](https://github.com/LaCampanella1811/failtopass/actions/runs/49845620733)
  passed on Ubuntu with Python 3.10 to 3.13 (with `tomli` on 3.10 and `pytest>=9,<10`) and on
  Windows with Python 3.12; per-job results are in
  [docs/validation/README.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/validation/README.md).
  A local serial run on the 379-test pre-TAP-fix tree passed on Windows 10/Python 3.12.10 in
  11m44s (704.07s), exit 0; it is historical.
- The Action ran on GitHub against tag `v0.1.0` in a same-repo smoke pull request (since closed):
  a failing-then-fixed test gave `PROVEN`
  ([run 49846036220](https://github.com/LaCampanella1811/failtopass/actions/runs/49846036220)), a
  vacuous test gave `not_proven` with the step failing and the report uploaded
  ([run 49846624014](https://github.com/LaCampanella1811/failtopass/actions/runs/49846624014)),
  and a reverted fix gave `head_failed`
  ([run 49846289560](https://github.com/LaCampanella1811/failtopass/actions/runs/49846289560)). The
  smoke test also checked the workflow-command env scrub and the report's non-test warning.
- The PyPI distribution is [`failtopass-cli`](https://pypi.org/project/failtopass-cli/) 0.1.0
  (`pip install failtopass-cli==0.1.0`); the name `failtopass` was too similar to the existing
  `fail-to-pass` project. A clean-venv install from PyPI was verified. There are no external
  users yet.

This is early validation, not a benchmark: three issues, nine commit pairs (five real merged
commits plus four negative/crafted cases), two repositories, local end-to-end runs on Windows
10/Python 3.12.10 plus CI on Ubuntu and Windows, and no external users yet.

## Development

```bash
python -m pip install -e . 'pytest>=9,<10'
python -m pytest -q
# run from the tree without installing:
PYTHONPATH=src python -m failtopass --help
```

See [docs/design.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/design.md) for the algorithm, classification rules, state and trust
model, and [docs/validation/](https://github.com/LaCampanella1811/failtopass/tree/main/docs/validation) for the reproduction evidence. A Chinese
translation is in [README.zh-CN.md](https://github.com/LaCampanella1811/failtopass/blob/main/README.zh-CN.md).

## License

MIT