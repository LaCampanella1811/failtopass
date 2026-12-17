# Design

## Problem

A bug-fix pull request makes two claims: the code now behaves correctly, and the added or
changed tests guard against the bug coming back. The second claim is hard to check by reading
the diff. AI-assisted contributors can produce plausible-looking tests that assert too little,
pass on the old code as well, or never run. Maintainers then spend review time reproducing the
issue by hand.

`failtopass` makes the second claim cheap to check and produces evidence a maintainer can look
at:

- **verify** looks at the test files changed between a base and a head commit, runs them on the
  base commit with only the test and harness changes applied, and runs them on the head commit.
  It reports red/green with a verdict, positive pass evidence and output tails. It is
  deterministic, needs no model, and runs in CI.
- **repro** prepares an isolated worktree and a prompt for a coding agent to write a failing
  test for an issue. It can run the agent, refuses to certify if the agent changed non-test
  files, runs the changed tests, and can check the green half against a fix ref.

The name refers to the TDD evidence pattern: no red (failing test without the fix), no green
(passing test with the fix).

## Non-goals (for now)

- Reviewing code style, security or design correctness.
- Running a model itself. `repro` wraps your agent; `verify` uses no model.
- Deciding whether a test is good, whether it matches the issue's intent, or whether the fix is
  correct. It checks execution evidence and states what that does and does not establish.
- Posting PR comments, labels, or interacting with the GitHub API beyond reading an issue.
- Detecting AI authorship. The gate cares about evidence, not who wrote the patch.
- A sealed oracle, a baseline hash of previous test content, per-test result mapping, or a
  full-suite regression check. See [Related work](#related-work) for tools that do those.

## verify: configuration and precedence

`verify` resolves its configuration from the resolved `--base` commit, or from explicit
arguments, and never from `HEAD` or the working tree. A pull request controls head, so it must
not be able to choose the command or selection that grades it.

| Setting | Precedence (first match wins) |
|---|---|
| Test command | `--test-cmd`; base config `test-command`; otherwise an `error` verdict when test files changed |
| Test selection | `--test-file` (repeatable); `--test-glob` (repeatable); base config `test-files`; base config `test-globs`; built-in naming rules |
| Timeout | `--timeout`; base config `timeout`; 900 seconds |
| Pass evidence | `--pass-evidence`; base config `pass-evidence`; `summary` |

The base config is read with `git show <base-sha>:<path>` by `config.load_config_from_ref`:
`.failtopass.toml` at that commit, or `[tool.failtopass]` in that commit's `pyproject.toml`.
A leading UTF-8 BOM is stripped. If the config file is a symlink at that commit, the link is
followed inside the same commit; a loop or a target outside the repository is an error. A base
ref that cannot be resolved, or a config that cannot be read or parsed, is an `error` verdict.

Relaxations when explicit arguments make a config problem less fatal:

- A malformed base config with `--test-cmd` continues with the explicit arguments only and a
  note saying that config test selection, timeout and pass-evidence were not applied.
- Malformed `test-files`/`test-globs` in the base config are ignored with a note when an
  explicit `--test-file` or `--test-glob` is given (that selection is used), or when only
  `--test-cmd` is given (built-in test selection is used and noted).

Config values are validated: `test-command` must be a string (empty is a distinct error),
`timeout` a positive integer, `test-files`/`test-globs` lists of strings, and `pass-evidence` one
of `summary`, `summary-allow-skipped` or `exit-code`. On Python 3.10 without `tomli`, config
parsing is unavailable and is skipped; the missing-command note says so and asks for explicit
arguments.

## verify: steps

1. Resolve `--base` and `--head` (default `HEAD`) to commit SHAs with `git rev-parse`.
2. Read the base config as above and resolve the test command, selection, timeout and
   pass-evidence mode.
3. Compute changes with `git diff --name-status -z base...head` (from the merge-base to head).
   Both sides of renames/copies are collected; deletions and rename-aways are remembered. A
   test renamed to a new test-like path is selected under its new path; the old path is
   recorded as deleted (and reported when nothing else is selected).
4. Select test files from the head-side paths: explicit files, globs (matched against the
   repo-relative path with `fnmatch`), or built-in rules. Only changed explicit paths are
   selected; unchanged or missing ones are skipped and reported in the notes. Selection is trusted: a
   path picked explicitly or by a pattern is treated as a test and applied to base even when it
   does not match the built-in test patterns (harness files are the exception above).
5. Separate harness files. A changed file whose basename matches the harness list is not passed
   to the runner as a test; it travels in the base-side patch. If an explicit or configured
   selection points only at harness files, the verdict is `no_tests` with a note.
6. If no test file was added or modified, return `no_tests` before resolving the test command.
   Deleted/renamed-away test files are listed in a note; when only harness files changed,
   `harness_files` is reported with a note. A warning is still attached if other changed files
   were not applied. This ordering lets `--fail-on-no-tests` work in repositories with no base
   config yet.
7. Collect `harness_files` (all changed paths matching the harness list) and `non_test_files`
   (all changed paths that are not applied to the base worktree; selected tests, deleted or
   renamed-away test paths and harness files are applied, and everything else is listed). The
   JSON key keeps its historical name; the note and report wording says "Changed files NOT
   applied to the base worktree".
8. Check config and selection types; check symlinked harness files; build the command; create
   two detached worktrees in a temporary directory (`base` at `--base`, `head` at `--head`).
9. Build a patch from `merge-base(base, head)` to head for the selected tests, deleted/renamed
   test paths and harness files, and apply it to the base worktree with `git apply`. If the
   patch does not apply, return `error` with the git error in a note.
10. Run the same formatted command on base (red) and head (green), with GitHub workflow
    command files and tokens removed from the child environment. Each run has its own timeout.
11. Classify the runs and decide the verdict (below). Always remove both worktrees.

## Verdict decision

Each run has `status` in `passed` (exit 0), `failed` (non-zero) or `timeout`; a failed run has
`failure_kind` in `load_error`, `environment_error` or `test_failure`; an exit-0 run has pass
evidence (see below). `red_pass` / `green_pass` mean "exit 0 with positive pass evidence".

| Red (base) | Green (head) | Verdict |
|---|---|---|
| any | environment error | `error` |
| timeout | any | `error` |
| any | timeout | `error` |
| failed `test_failure` | failed `load_error` | `head_failed` (note says head could not load) |
| failed `test_failure` | failed `test_failure` | `head_failed` |
| failed `load_error` | failed `test_failure` | `head_failed` |
| failed `load_error` | failed `load_error` | `inconclusive` (both sides could not load) |
| passed with positive evidence | failed | `head_failed` |
| passed without positive evidence | failed | `head_failed` (note: base unverified) |
| any | passed without positive evidence | `inconclusive` (note names the evidence) |
| passed with positive evidence | passed with positive evidence | `not_proven` |
| failed `load_error` | passed with positive evidence | `inconclusive` |
| failed `test_failure` | passed with positive evidence | `proven` |
| passed without positive evidence | passed with positive evidence | `inconclusive` |

Equivalently: an environment error or timeout wins; otherwise a failed head gives
`head_failed` unless both sides failed to load; otherwise a head run without positive pass
evidence gives `inconclusive`; otherwise a positive red run gives `not_proven`; otherwise a base
load error gives `inconclusive`; otherwise a base test failure gives `proven`.

`no_tests` and `error` can also be returned before the runs (no changed tests, bad refs,
config/selection problems, patch failure, symlinked harness, unquotable Windows path). The CLI
exits 0 for `proven` and for `no_tests` (unless `--fail-on-no-tests`), 1 for every other verdict,
and 2 for CLI usage errors or a failed report write.

## Pass evidence

An exit-0 run is not automatically a passing run. `verify.run_tests` records structured
evidence for every exit-0 run: `evidence`, `passed`, `skipped`, `failed`, `xfailed`, `xpassed`
and `note` on the `RunResult` (additive fields; older callers can ignore them). `pass-evidence`
selects how strict that evidence must be:

| Mode | Accepted as passed |
|---|---|
| `summary` (default) | A recognised runner summary with at least one real passed test and no failed/errored tests, skips, pending/todo/ignored/cancelled tests, or xfail/xpass results. |
| `summary-allow-skipped` | A recognised summary with at least one real passed test and no failed/errored tests; skipped, pending, todo, ignored, cancelled and xfail/xpass results are allowed and noted. An all-skipped or zero-passed run is still rejected. |
| `exit-code` | No recognised summary (`exit_code_only` or `summary_missing`): exit code 0 alone. A recognised `failed`, `skipped`, `xfailed`, `xpassed` or `no_tests` summary is still rejected. |

The default (`summary`) returns one of these evidence values: `passed`, `failed`, `skipped`,
`xfailed`, `xpassed`, `no_tests`, `summary_missing` or `exit_code_only`, with a note for
everything except plain `passed`. `summary-allow-skipped` turns a mixed passed+skipped summary
into `passed` with a note saying the mode allowed it. `exit-code` changes which evidence counts
as passed, not what the parsers report.

Recognised summaries:

| Runner | Recognised output |
|---|---|
| pytest | A terminal summary line such as `1 passed`, `2 failed, 3 passed, 1 skipped in 0.4s`, or a subtest form such as `626 passed, 11327 subtests passed in 13.28s`; `no tests ran in ...` and `N tests collected in ...` count as no tests |
| unittest | `Ran N tests in ...s` plus `OK` or `FAILED (...)`; `OK (skipped=N)`, `expected failures=N`, `unexpected successes=N` are parsed |
| Jest | `Tests: ... passed/failed/skipped/pending/todo` |
| Mocha | `N passing`, `N failing`, `N pending` lines |
| `node --test` | `# tests/pass/fail/cancelled/skipped/todo` or the `ℹ` variants |
| cargo test | `test result: ok. N passed; N failed; N ignored; ...` lines (summed across binaries) |
| go test | `ok <pkg>` plus per-test `--- PASS:`/`--- SKIP:`/`--- FAIL:` lines from `-v`; `[no test files]` counts as no tests |

pytest subtest details: the `subtests passed|failed|skipped|xfailed|xpassed` tokens are parsed.
`subtests failed` counts as a failure; `subtests skipped`, `subtests xfailed` and `subtests
xpassed` count as skips; `subtests passed` never counts as a top-level passed test, so a run
still needs at least one real passed test. Failing subTests are aggregated into the parent
test's `failed` count, and the short summary may contain `SUBFAILED(...)` lines.

pytest output with more than one terminal summary line after its progress output (an `atexit`
hook, a wrapper running pytest twice, or a test printing one) is treated as ambiguous
(`summary_missing`) and not accepted; a summary-like line printed by `-s` test output before the
progress line is ignored. unittest requires exactly one `Ran N tests` and one `OK`/`FAILED`
line for pass evidence; a non-zero exit with one or more `OK` results and no `FAILED` result or
import error is an environment error rather than a test failure.

Go non-verbose output (`ok <pkg>` without `--- PASS:` lines) cannot distinguish a `t.Skip` test
from a passing one, so it is `summary_missing`; use `go test -v`, or `exit-code` if you trust
the exit status. Under `summary-allow-skipped`, a test that prints fake `--- PASS:` lines
alongside real skips is a residual of the opt-in: the parser trusts the runner output. Vitest is recognised as a known runner for the missing-summary note, and Ruby
and TypeScript have load-error markers, but none of the three has a pass-summary parser: they
produce `summary_missing` or `exit_code_only` and need `exit-code` (or a wrapper that emits one
of the summaries above).

Pass evidence is required on both sides, not only for the green run: a base run that exits 0
without positive evidence cannot establish that the tests fail without the fix, so it yields
`inconclusive` when head passes (or a `head_failed` note when head fails). Every note from an
exit-0 run is attached to the report as `Base run: ...` or `Head run: ...`; under `exit-code`,
accepted runs get the note saying they were accepted from the exit code alone.

## Failure classification

Classification is structural, based on the runner's own banners, summary lines, exception forms
and exit codes. It does not search the whole log for words such as `ImportError` or `command not
found`, because a failing test can assert on exactly those words. It also does not trust
everything a test prints.

pytest captured blocks (`--- Captured stdout ---`) are stripped before markers are read. A
capture ends only at:

- a pytest terminal summary line that is the last non-empty line of output;
- the last `short test summary info` section, and only when the command does not suppress it
  (`-rN` / `--no-summary`); or
- a next-test block header followed by failure context (a source `>` line, a traceback, or
  indented source).

Fake section headers, block headers, banners, terminal lines and `Interrupted` lines inside
captured output stay captured, and output after pytest's last terminal summary line (atexit
handlers, wrapper postambles) is ignored. Under `-s`, raw output before the real post-failure
sections is ignored. A collection error is accepted only when pytest's own summary claims one
after the last failure section (an `errors` count or a real short-summary `ERROR` entry). unittest
failure blocks and ANSI colour codes are stripped. `--tb=native` tracebacks are handled by
reading the first exception of the final traceback.

When pytest produced a real `short test summary info` section, its structured `FAILED`/`ERROR`
entries are authoritative: a non-import `FAILED` entry means the run is a test failure even if
captured output or a wrapper prints an `E ModuleNotFoundError` line. `E`-line and block scanning
is the fallback when the summary is suppressed or has no structured entries. A `FAILED ...`
line counts only inside the real short-summary section and in pytest's entry shape
(`FAILED path::test ...` or `FAILED path.py ...`), so a wrapper or lint line such as
`FAILED lint check` is not a failing test. A complete fake failure block printed inside captured
output under `-rN`/`--no-summary` can still be read as a load error, which is conservative
(`inconclusive`).

Decision order for a non-zero exit:

1. **Collection and startup load failures.** For pytest: `ImportError: Error importing plugin`,
   `ERROR: Error importing plugin`, `ImportError while loading conftest`, `ImportError while
   importing test module`, an `ERROR collecting` banner in the ERRORS section when pytest's own
   summary after the last failure section claims a collection error (`errors` count or a real
   short-summary `ERROR` entry), or a `Interrupted: ... during collection` line after the last
   section and before the terminal summary. For Jest/Mocha/JS/Go/Cargo/Ruby/TypeScript: `Test suite
   failed to run`, an indented `Cannot find module/package`, `FAIL ... [build failed]`,
   `error[E...]:`, `error: could not compile`, `cannot load such file -- ...`, `error TS...`,
   `Build failed` / `Compilation failed`, and a Node test file (under `node --test` or via a
   test-like Require stack, in Node's spec or TAP reporter output, including a lazy
   `require`/`import` inside a test) that cannot resolve a module; a TAP assertion failure stays a
   test failure. Plain Python scripts get a best-effort top-level import-traceback check.
2. **Runner-level environment failures, only if the runner never ran tests.** Shell `command not
   found` / `is not recognized`, missing `python -m` module or script, Node/Mocha entry point
   missing at column 0, npm missing script/ENOENT, Go/Cargo module-resolution errors, `make: No
   rule to make target`, usage errors (`ERROR: file or directory not found`, unrecognized
   arguments), and similar. Once tests ran, text printed by a test cannot be mistaken for a
   runner diagnostic.
3. **Import errors raised while tests ran.** pytest: when a real short-summary section exists,
   only its `FAILED`/`ERROR` entries decide (an entry with ` - ImportError`/`ModuleNotFoundError`
   is a load error; any non-import entry means a test failure). Without structured entries
   (`-rN`/`--no-summary`, `--tb=no`/`--tb=line`, native traces), fall back to the first `E` line
   of the real failure region being `ModuleNotFoundError`/`ImportError` or the first exception of
   a `--tb=native` traceback being one. unittest: an `ERROR` block whose exceptions include
   `ImportError`/`ModuleNotFoundError`. Plain scripts: top-level traceback. This catches a lazy
   import of a module that exists only at head.
4. **Pytest's non-test exit codes.** Exit 2/3/4/5 map to `environment_error` only when the
   output has no failing-test summary. A wrapper such as `make` that exits 2 while pytest
   reported failing tests is a `test_failure`.
5. **Pytest command that never ran tests** and showed no failure summary is an
   `environment_error` (startup problem), not a behavioural test failure. A plugin or wrapper
   that hides the runner's output (for example `-p no:terminal`) lands here too.
6. **Suppressed failure detail.** If pytest reported failing tests but printed no detail at all
   (no `E` line, `FAILED` line, traceback or exception line; e.g. `--no-summary` or `--tb=no
   -rN`), classify as `load_error`: an assertion failure and a lazy import cannot be told apart,
   so a red run becomes `inconclusive` instead of `proven`.
7. **Non-zero exit with a clean runner summary.** If pytest's output has no failing-test entry
   (a single summary with no failed/errors/subtests failed, and no pytest-shaped `FAILED` entry
   in the real short summary) but the process exited non-zero (a coverage threshold such as
   `--cov-fail-under`, a lint step, `pytest && lint`, a skipped run exiting 1, or ambiguous
   multiple summaries), that is an `environment_error`: the tests did not fail, so the run
   cannot be red evidence. unittest `OK` (one or more runs) with a non-zero exit and no
   `FAILED`/import error is treated the same way. `errors` and `subtests failed` count as
   reported failures, so they do not fall into this tooling-error path; collection errors are
   handled in step 1 and a failure with no detail in step 6.
8. Shell 126/127 are `environment_error`; everything else is `test_failure`.

`_looks_like_pytest` does not treat a known non-pytest runner command (`go`, `cargo`, `jest`,
`vitest`, `mocha`, `node --test`) as pytest just because test output contains a pytest-looking
section. pytest and unittest have the most structural handling. Jest, Mocha, `node --test`,
Cargo, Go, Ruby and TypeScript support is built from their standard output markers and is
heuristic. An unknown custom runner is classified by exit code and the environment patterns; it
usually needs `pass-evidence = "exit-code"` for a green run to count.
`classify_failure(output, exit_code, command)` is the public helper.

Output is parsed as text. A wrapper that rewrites or hides output can defeat classification;
pass evidence rejects ambiguous multiple summaries, and output after pytest's last terminal
summary line is dropped. Two residuals remain: a complete fake failure block inside captured
output under `-rN`/`--no-summary` can still change classification (conservative `inconclusive`),
and fake post-summary text that prints its own terminal summary line after pytest's is treated
as post-summary input. A test or harness that controls all output is trusted code. Structured
runner output (JUnit XML) would be the next hardening step.

## Harness symmetry and residual trust

`HARNESS_PATTERNS` covers files that change how tests execute without being test cases. Matching
is case-insensitive on the file's basename (patterns are stored lowercase, so `GNUmakefile`
matches on POSIX as well as Windows): `conftest.py`, `pytest.ini`, `.pytest.ini`, `pytest.toml`,
`.pytest.toml`, `tox.ini`, `setup.cfg`, `pyproject.toml`, `.coveragerc`, `jest.config.*`,
`jest.setup.*`, `vitest.config.*`, `vite.config.*`, `.mocharc.*`, `package.json`, `tsconfig.json`,
`babel.config.*`, `.babelrc*`, `makefile`, `gnumakefile`, `justfile`, `noxfile.py`.

Changed harness files are applied to the base worktree together with the tests, so both runs
execute under the same harness. Without this, a PR could add a root `conftest.py` or
`pytest.ini` that exists only on the head side and use it to fake a green run. Harness files are
listed in `harness_files` (report and JSON), never passed to the runner as test arguments, and
a changed harness path that is a symlink at head (git mode 120000) is refused with an `error`
verdict rather than applied, because a link can resolve differently or dangle on base.

Residual risks. Every report that has files not applied to base lists them and adds a note;
harness trust is a documented assumption (below and in the README), not repeated in each report:

- **Changed files not applied to base are listed and trusted.** The base worktree receives the
  selected changed tests, deleted/renamed-away test paths, and changed harness files. Every
  other changed path keeps its base state on the red side and its head state on the green side,
  and is listed in `non_test_files` (the historical JSON key), on the
  `- non-test files (not applied to base):` report line, and in a note: source and data files,
  docs, and test-path files that were not selected (helpers, fixtures, unselected tests). A
  test that reads changed source text, a changed or unselected data file, or git state can fail
  on base and pass at head for reasons unrelated to the fix. Review that part of the diff.
  Renamed source paths can appear under both the old and new names. Normal fix PRs always have
  at least the source file on this list.
- **Harness files are trusted code.** Applying them to both sides removes the base/head
  asymmetry, but a harness can read the checkout, git HEAD/SHA or source and behave differently
  on base and head. A malicious harness can still fake a result. Run untrusted PRs in a sandbox.

Changed tests can move expected values together with non-test files; the gate cannot distinguish
that from a real fix. `proven` therefore means "the changed tests fail under base + changed
tests + harness, and pass at head", not "the fix caused the pass" and not "the new test catches
the bug".

## Evidence semantics and limits

- The check covers only the selected changed test files; the rest of the suite is not run.
- It is file-level, not per-test. The verdict compares the two runs; it does not identify a
  per-test fail-to-pass pair. A pre-existing failing test in the same changed file can carry a
  weak new test to `proven`; a new test alongside a real red test in that file is not checked
  separately.
- There is no tamper comparison. The changed test file is not compared with its previous
  version, so rewriting or weakening an existing test in the same modified file is not flagged.
  Deletion-only changes are `no_tests`; deletions inside a modified test file are not flagged.
- A red-to-green result demonstrates that the changed tests distinguish base from head. It does
  not prove the tests are good, exhaustive, or that the fix is correct.
- `no_tests` exits 0 by default; `--fail-on-no-tests` (and the Action input) makes it exit 1.
- If the project under test is installed editable in the environment, the base worktree may
  import head code and hide failures. Use `PYTHONPATH` or a clean environment; this is not
  automated in 0.1.0.
- Default test-file selection treats every file under test-like directories as a test, including
  non-Python files; use `test-globs` / `--test-file` to narrow it.
- Flakiness is not retried in 0.1.0. A timeout is reported as `error`, not swallowed; killing
  the shell does not necessarily kill every child process it started, so a timed-out run can
  take longer than the timeout to return.
- Test output tails are the last 8000 characters per run (the middle of long output is lost).
  They are untrusted text; see Reports and JSON.
- The `--fix-ref` red replay trusts the fix ref's test-side files as git materialises them; it
  does not add verify's symlinked-harness refusal on the replay path. Both the fix ref and its
  test-side files are trusted for the check.

## Reports and JSON

`render_markdown` writes a trusted header (title, verdict label, base/head SHAs), trusted
section headings, selected metadata (test files, harness files, the not-applied list, test
command, runs and notes) and output tails. Test output, filenames, commands and notes are
pull-request-controlled: they are rendered in inline code spans or fenced code blocks whose
delimiter is computed from the content, and notes are Markdown-escaped. The report is printed to
stdout and can be written with `--markdown`; `--json` writes the machine-readable form.

Report writing: `--json`/`--markdown` files are written as UTF-8 before anything is printed to
stdout. If a target cannot be written, the CLI echoes an error and exits 2 without attempting
later targets (a bad `--json` path followed by a valid `--markdown` path writes no Markdown).

`VerifyResult.to_dict()` fields: `tool`, `tool_version`, `verdict`, `proven`, `base_sha`,
`head_sha`, `test_files`, `harness_files`, `non_test_files`, `test_command`, `red`, `green`,
`notes`. `red` and `green` are `RunResult` objects: `command`, `exit_code`, `status`,
`failure_kind`, `duration_s`, `output_tail`, `evidence`, `passed`, `skipped`, `failed`,
`xfailed`, `xpassed`, `note`. Fields added after the first 0.1.0 draft are additive. The JSON
key `non_test_files` lists all changed paths not applied to base (the report line keeps the
label `- non-test files (not applied to base):`; the note reads "Changed files NOT applied to
the base worktree").

Exit-0 runs show `- pass evidence: <evidence>`. Output tails are untrusted and can contain ANSI
colour codes if the runner emitted them (for example `--color=yes`).

## repro: workflow

### Inputs and configuration

`repro` reads its config from the working tree of `--repo` (`.failtopass.toml`, else
`[tool.failtopass]` in `pyproject.toml`): `test-command`, `test-globs`, `timeout` (default 1800
seconds, used for the agent and each test run) and `pass-evidence` (`summary` or `exit-code`).
`--test-cmd`, `--test-glob`, `--timeout` and `--pass-evidence` override it. `test-files` is not
used by `repro`; test selection is `test-globs` (which replace built-in rules) or built-in
naming. `summary-allow-skipped` is a `verify` mode only: `repro`'s `pass-evidence` accepts
`summary` and `exit-code`; a working-tree config setting `summary-allow-skipped` raises a
`ReproError` that says to override it with `--pass-evidence summary` (or `exit-code`). The mode
resolved at preparation is recorded in the state; on resume the order is explicit argument,
working-tree config, recorded state, then `summary`. A per-run override is not written back to
the state, so a later resume without flags returns to the recorded value.

Config values are validated before a worktree or the agent is touched: `test-command` must be a
string (a wrong type exits 2; an empty or missing command is a missing test command), `timeout`
a positive finite number, and `test-globs` a list of non-empty strings. Type errors raise
`ReproError`, which the CLI prints as `failtopass: ...` and exits 2. A missing test command in a
fresh preparation returns an `error` verdict (exit 1) without creating a worktree, a directory
or running the agent. A malformed working-tree config is fatal unless `--test-cmd` is given;
with an explicit command the CLI warns and continues with the explicit arguments (malformed
`test-globs` is ignored when `--test-cmd` or `--test-glob` is given). `pass-evidence` from an
unreadable config falls back to the state/default with a report note; invalid values in a
readable config still error.

Issue input is a GitHub URL (`https://github.com/<owner>/<repo>/issues/<n>`, with `/pull/<n>`
also accepted), a local JSON object (`--issue-json`), or both. Local JSON is read as UTF-8 with
an accepted BOM and normalized before any git work: the payload must be an object; `title`,
`body`, `html_url` are strings or null; `labels` is a list of strings or objects with a string
`name`; `user` is an object with a string `login`. Wrong shapes and types raise `ReproError`
(CLI exit 2) before a workdir or worktree is created. When both a URL and JSON are given, a
conflicting GitHub identity is rejected; the URL fills in a missing `html_url`. GitHub API
timeouts, transport errors and non-JSON or non-UTF-8 responses are wrapped as `ReproError` (exit
2), not tracebacks.

### Prepare, state and resume

Work artifacts live in `--workdir` (default: a `failtopass-repro-*` temp directory): `repo/`
(detached worktree at the prepared commit), `prompt.md`, `.failtopass-repro.json` (state),
`agent.log`, `changes.patch`. Relative to the workdir, the state records repo, ref, prepared
commit, worktree, issue URL and normalized issue, `test_command`, `test_globs` and
`pass_evidence`.

Fresh preparation: validate config and issue, resolve `--ref` (default `HEAD`), create the
workdir if needed, `git worktree add --detach`, write `prompt.md` and the state. If any of those
fail, the just-added worktree, the prompt/state files and a newly created workdir are removed
before returning an `error` verdict. `prompt.md` is built from the issue title, body, labels,
author and URL plus the test command and the effective test selection; it tells the agent to
write a failing test only, not to fix the bug, and that only paths matching the selection count
(root-level helpers/fixtures outside selected test paths are rejected).

Resuming (`--workdir` with existing state): the state must be a failtopass repro state for the
same repository and worktree, the worktree must exist and be a registered git worktree of the
repo, the prepared commit must still resolve, and the requested issue must match the recorded
one. A non-empty directory without state, corrupt state, another repo, missing or unregistered
worktree, a conflicting issue identity, or a different explicit `--ref` is refused without
touching files. If `HEAD` moved and `--ref` was not given, the prepared commit is reused with a
note. Omitted `--test-cmd`, `--test-glob` and `--pass-evidence` come from the state; flags or
working-tree config override them for the run, and notes say when state values are used.
`prompt.md` is never overwritten; it is regenerated only if missing,
and notes say when the prompt was generated for different instructions. A JSON-prepared workdir
with no `html_url` can adopt an issue URL on resume (matched by title when both sides have one);
the state is updated and a later different URL is refused.

If no `--agent-cmd` is given and the worktree has no net changes, `repro` returns `prepared`
(exit 0) and prints the worktree and prompt paths. Re-running with the same `--workdir` and
without `--agent-cmd` certifies existing changes. If changes already exist and `--agent-cmd` is
given, the agent is not run (to avoid overwriting or building on prior work): `error`, patch
written, worktree kept even with `--cleanup`, and guidance to re-run without `--agent-cmd` or
use a new workdir. A prepared worktree is always kept even if `--cleanup` is passed; a note says
cleanup was skipped.

### Agent run

`--agent-cmd` is run through the platform shell with the worktree as cwd, with `{prompt_file}`
and `{worktree}` substituted and `FAILTOPASS_PROMPT_FILE`, `FAILTOPASS_WORKTREE`,
`FAILTOPASS_ISSUE_URL` in the environment. `GITHUB_TOKEN` and `GH_TOKEN` are cleared (set to
empty); model API keys and the rest of the environment are inherited. stdout and stderr are
captured and written to `agent.log`; a tail of up to 8000 characters appears in the report. A
non-zero agent exit is recorded and noted, but the test evidence decides the verdict: a failing
test the agent left still yields `reproduced`. A timeout yields `agent_timeout`; an execution
error yields `error`. In both cases partial changes are collected, and `agent.log` and
`changes.patch` are saved where possible. The worktree is kept by default; with `--cleanup` it
is removed only after the patch has been saved (and kept if it could not be). `repro` does not
offer repeat runs or flake checks.

### Changes, generated artifacts and patches

After a run, `changed_files` is the net change between the prepared commit and the final
worktree: tracked differences (`git diff --name-only -z --no-renames <prepared>`) plus untracked
non-ignored files (`git ls-files --others --exclude-standard -z`). Committed agent work is
included; work that was committed and then reverted is not, so it cannot be certified.
`committed_files` (the raw prepared..HEAD range) and `working_tree_files` (status vs HEAD) are
reported for transparency. If HEAD diverged from the prepared commit, all tree differences are
treated as changes and a note says so.

Generated test/tool artifacts are not changes: directories `__pycache__`, `.pytest_cache`,
`.mypy_cache`, `.ruff_cache`, `.hypothesis`, `.tox`, `.nox`, `.eggs`, `.cache`, `htmlcov`,
`.egg-info`; files `.coverage`, `.coverage.*`, `coverage.xml`, `junit*.xml`; suffixes `.pyc`,
`.pyo`. They are reported in `ignored_files` and excluded from `changes.patch`.

`changes.patch` is built with a temporary index seeded from the prepared commit, staging only
the changed paths with literal pathspecs (`GIT_LITERAL_PATHSPECS=1`), and diffed against the
prepared commit with `--binary`. It therefore includes committed, uncommitted and untracked
changes, deletions, renames (both sides) and binary content, and applies to a clean worktree at
the prepared commit. If it cannot be built or written, the note says so and `patch_path` is
empty; cleanup is then refused if there are changes (see below).

### Certification and verdicts

Changed paths are split by the test selection (`test-globs` or built-in rules). Any non-test
path rejects the run as `non_test_changes` before any test runs; notes name the files and give
recovery steps. Changes are measured against the prepared commit's worktree, so restoring the
non-test files there (`git checkout <prepared> -- <paths>`) is enough; `git reset --mixed
<prepared>` is optional if you also want to drop the agent's commits. Test paths that no longer
exist are skipped and noted; if none exist, the verdict is `error`. The test command is built
from the selected existing test files and run once in the worktree.

`repro` uses `run_tests`' structured pass evidence on the base run and supports the working-tree
`pass-evidence` setting or `--pass-evidence`: `summary` (default) accepts only a run whose
evidence is `passed`; `exit-code` also accepts `exit_code_only`/`summary_missing` for custom
runners, but still rejects a recognised summary that reports skips, xfails or failures.

| Base test run | Verdict |
|---|---|
| exit 0, positive pass evidence | `not_reproduced` |
| exit 0, other evidence | `inconclusive` |
| failed `load_error` | `inconclusive` |
| failed `environment_error` | `error` |
| timeout | `error` |
| failed `test_failure` | `reproduced` (or a fix-check verdict with `--fix-ref`) |

### Fix check (`--fix-ref`)

The fix check runs only after a `reproduced` red run; otherwise `_finish` adds a note saying
the fix ref was requested but not checked and why. `_run_fix_check`:

1. Requires a non-empty saved `changes.patch`; otherwise `fix_unverified`.
2. Resolves the fix ref; resolution failure is `fix_unverified`. A fix commit equal to the
   prepared commit is `fix_failed` (the test fails there too).
3. Diffs the prepared commit against the fix commit (`git diff --name-only -z --no-renames`).
   A changed path is test-side if it is a harness path (`is_harness_path`), a built-in test
   path (`is_test_path`, so helpers/fixtures/`tests/__init__.py` under test directories and the
   harness files count), or matches the effective `test-globs` selection (`matches_test_selection`).
   The green run sees those files at the fix commit, so the red comparison must too. The fix
   ref's test-side state is checked out into a temporary worktree at the prepared commit
   (deleted ones removed), `changes.patch` is applied, and the same command runs. If that red
   run is still a `test_failure`, the runs are comparable and the check continues. If it passes
   with positive evidence, the failure was caused by test-side files that exist only at the fix
   ref, so the verdict becomes `not_reproduced` (exit 1); when the base run failed and only the
   replay passed, the report uses the label `NOT REPRODUCED (test passes on the prepared commit
   once the fix ref's test-side changes are applied; the failure is not from the source fix)`.
   If the replay exits 0 without positive evidence or cannot run/load/times out, the verdict is
   `fix_unverified`. The red run is recorded as `fix_red_test` and shown in the report. Narrow
   globs: fix-ref paths in a selected test file's own directory that do not match the glob are
   not replayed and are named in a note as trusted fix-side changes; helpers higher in the tree
   (for example a glob root above a nested selected test directory) are not detected by that
   note and remain trusted fix-side changes. Broad globs: glob-selected fix-ref paths that are
   not builtin test/harness files get a warning, because a pattern like `*.py` matches
   production source and replays the fix itself on red.
4. A temporary worktree at the fix commit gets `changes.patch` applied (a conflict is
   `fix_unverified`), the same command runs, and the result decides: exit 0 with positive pass
   evidence (per the resolved `pass-evidence` mode) gives `reproduced` with `fix_verified: true`
   (label `REPRODUCED AND FIX-VERIFIED`); a `test_failure` gives `fix_failed`; a timeout,
   load/environment error or exit 0 without positive evidence gives `fix_unverified`. The fix
   worktree is always removed.

`fix_verified` is `null` when no check ran, `true` on confirmation and `false` otherwise. A
confirmed run labels the report `REPRODUCED AND FIX-VERIFIED` and adds notes that the result
still does not prove the failure was caused by the reported bug. Because test-side changes are
replayed on the red side, fix refs that add their own tests or touch harness files are accepted
when the reproduced test still fails with those changes applied to base, instead of being
refused by basename. A fix ref's test-side changes cannot make the green half pass without the
source fix and still be certified: the red replay catches that. A test-side change that removes
a file the test needs, or conflicts with the agent's patch, ends as `fix_unverified`. The fix
ref's non-test changes are trusted as the fix, with the same residual trust as any changed
non-test file; root fixture data outside test paths, and helpers in a selected test file's own
directory that do not match a narrow test-glob, are not replayed on red (the latter are named in
a note; helpers higher in the tree stay trusted without that note).

### Keeping and removing the worktree

The worktree is kept by default (`--keep` is a deprecated no-op). `--cleanup` removes it only
after artifacts are saved. `_finish` keeps the worktree and adds a note when: cleanup was
requested but there are changes and `changes.patch` is missing or zero-length (never lose the
only copy of the work); removal fails; a prepared worktree has not been run; or changes existed
when `--agent-cmd` was requested. Otherwise the worktree is removed and the note gives the `git
worktree add` + `git apply` recipe when a patch exists, or says the prompt and logs remain.

### Report and JSON

The Markdown report has the verdict label (including the red-replay-specific
`not_reproduced` label), issue (URL or `(local JSON)`), title, ref/commit,
worktree HEAD, artifact paths, agent exit, test selection, changed/committed/working-tree/
ignored/test files, test command, agent log tail, the test run, and the fix check (fix ref,
result, optional red replay under `### Red run with the fix ref's test-side changes applied to
this commit`, and the fix run). Untrusted text (issue title/URL, filenames, agent log, test
output, notes) uses the same code-span/fenced-block/Markdown-escape helpers as `verify`; the
verdict and SHAs stay outside.

`ReproResult.to_dict()` fields: `tool`, `tool_version`, `verdict`, `issue_url`, `issue_title`,
`ref`, `commit`, `end_commit`, `prompt_path`, `worktree`, `worktree_kept`, `reused`, `agent`
(`command`, `exit_code`, `status`, `duration_s`, `log_tail` or null), `agent_log_path`,
`patch_path`, `changed_files`, `committed_files`, `working_tree_files`, `ignored_files`,
`test_files`, `test_globs`, `test_selection`, `test_command`, `test`, `fix_ref`, `fix_commit`,
`fix_test`, `fix_red_test`, `fix_verified`, `notes`. `test`, `fix_test` and `fix_red_test` are
`RunResult` objects with the same fields as in `verify`, including pass evidence.

## Trust and security model

- **verify** executes the repository's test command and test code. A PR workflow runs untrusted
  code: use `pull_request` (not `pull_request_target`), minimal permissions, no secrets, a
  hosted runner, and `persist-credentials: false` on checkout.
- **Base-ref config.** The test command, selection, timeout and pass-evidence mode come from the
  `--base` commit or trusted workflow inputs, never from the head or working tree. The base ref
  itself is trusted; an attacker who controls it controls the gate. `repro` reads config from
  the working tree because it is a local authoring tool.
- **Harness and changed files.** Harness files are PR-controlled code applied to both sides;
  other changed files keep their base state on red and head state on green and are listed in
  `non_test_files` / the report. The fix check replays the fix ref's test-side changes (builtin
  test paths, harness files, and paths matching the effective `test-globs`) on the red side, so
  test-side files changed only at the fix ref are exercised on both sides; non-test fix-ref
  changes and narrow-glob helpers outside the glob remain trusted fix-side changes.
  `proven` and `FIX-VERIFIED` are evidence about these test-side files and the source diff, not
  a review of either.
- **Action boundary.** The Action runs `verify` with `--head` left at its default, `HEAD`. On
  `pull_request`, `actions/checkout` checks out the merge ref by default, so `HEAD` is the PR
  merged into the base branch; to grade the raw PR head, the workflow sets checkout `ref` to
  `github.event.pull_request.head.sha`. The composite Action runs the verify process with
  `GITHUB_STEP_SUMMARY`,
  `GITHUB_ENV`, `GITHUB_OUTPUT`, `GITHUB_PATH`, `GITHUB_TOKEN`, `GH_TOKEN` and the `ACTIONS_*`
  runtime/token variables removed; `verify` also removes them from each test child (git commands
  keep the normal environment). Reports and the JSON file are written under
  `$RUNNER_TEMP/failtopass-verify`, outside the checkouts, recreated before the run; the step
  summary is appended from there and the `report` output is that path. The log stream is wrapped
  in `::stop-commands::` while failtopass prints. The Action smoke runs on GitHub against tag
  `v0.1.0` (positive `PROVEN`, negative `not_proven` and `head_failed`) are recorded in the
  validation notes; the example workflow was not run verbatim. Residual: the runner's command files still
  live under `$RUNNER_TEMP`, and PR test code runs with the rest of the runner's ambient
  environment, network access and filesystem write access, and can print arbitrary log lines.
  The env scrub is defense in depth, not a sandbox.
- **`repro`** reads untrusted issue text and passes it to an agent; prompt injection is possible.
  The tool enforces a test-files-only outcome before certifying (and reports committed non-test
  changes), clears `GITHUB_TOKEN`/`GH_TOKEN` for the agent, and never pushes or comments. It
  cannot prevent an agent from exfiltrating data or damaging the machine; run untrusted
  repositories in a sandbox or VM and use a least-privilege token for the issue read.
- **Reports** are local. They embed output tails (up to 8000 characters) and agent log tails;
  treat them as untrusted data. Untrusted fields are rendered in code spans/fences with
  content-derived delimiters and notes are escaped, so a plain Markdown renderer does not turn
  PR output into headings, links or fake verdicts. The Action appends the report to the step
  summary; a PR cannot write to the step summary through the test child because the command-file
  variable is removed from its environment.
- **No GitHub writes.** `verify` creates no commits and makes no GitHub API calls. `repro` reads
  an issue via the REST API (unless given a local JSON); neither pushes or comments.

## Portability

- Python 3.10+; git required. `tomllib` exists from Python 3.11; on 3.10, `tomli` (optional)
  enables TOML config. Without either, `verify` skips config and needs explicit arguments;
  `repro` treats config as empty and asks for `--test-cmd`.
- Windows and POSIX. The test command runs through the platform shell (`cmd.exe` or bash). On
  POSIX, test paths are quoted with `shlex.quote`. On Windows every test path is wrapped in
  double quotes, which makes ``& | < > ^ ( ) ; , = $ ` ~`` and spaces literal; `%`, `!`, `"` and
  control characters cannot be quoted safely and raise `TestPathError` (in `verify` this is
  checked before any worktree is created and becomes an `error` verdict; in `repro` the worktree
  already exists and the run ends with an `error` or `fix_unverified` note). Explicit test paths
  containing `[]` are passed literally but pytest itself rejects them. Non-ASCII paths work;
  `git status --porcelain=v1 -z -uall` avoids path quoting.
- `git apply --recount` is used for the base-side patch, so CRLF working trees work.
- Console encoding: `--json`/`--markdown` files are written as UTF-8 before anything is printed.
  Printed output is made encoding-safe (unrepresentable characters are replaced, typically with
  `?`; UTF-8 consoles are unchanged) so a legacy Windows code page (for example GBK) cannot
  crash a report containing non-ASCII runner output or lose the artifacts. Test children inherit
  the ambient environment and encoding: on a legacy-code-page host a Python test printing
  non-ASCII under `-s` can raise `UnicodeEncodeError` inside the child (reported as
  `head_failed`); setting `PYTHONIOENCODING=utf-8` for the CLI (inherited by children) avoids
  it. Child output is decoded as UTF-8, while a cp936 console pipe may deliver GBK bytes; the
  failure is conservative, not a false `proven`.
- Coverage in CI: `.github/workflows/ci.yml` runs the suite on `ubuntu-latest` for Python 3.10 to
  3.13 (with `tomli` on 3.10 and `pytest>=9,<10`) and on `windows-latest` for Python 3.12; the
  release-tree run [49845620733](https://github.com/LaCampanella1811/failtopass/actions/runs/49845620733)
  passed all jobs. See the validation notes for results. Go, Cargo, Ruby and TypeScript classification is tested
  with standard-output fixtures, not by installing those toolchains; Node cases require `node`
  on the runner, and both the local spec reporter and the CI runner's TAP reporter are covered.

## Related work

The closest projects as of December 2026; all are early and small. The README has links and a
longer comparison.

- **fail-to-pass** (PyPI; Apache-2.0) is the closest in name and scope: per-test transition
  classification from repeated structured runs, Go test JSON/Vitest JSON, base/head snapshots and
  a composite Action. It has the per-test evidence failtopass lacks today; its existence is also
  why the PyPI distribution is named `failtopass-cli`.
- **proofcheck-ai** is the closest overlap: changed tests on base/head with per-test JUnit
  outcomes, base-ref config, issue-reproducer replay, hunk ablation, a proof-card comment and a
  three-zone workflow. Broader and heavier; it counts a base import/collection failure as
  fail-to-pass evidence, where failtopass says `inconclusive`.
- **FailGate** writes and seals its own pre-fix pytest exam and grades fix PRs against it with
  tamper and related-regression checks in Docker. A stronger oracle than failtopass has;
  Python/pytest only and a heavier service.
- **pr-witness** runs the base branch's tests on PR code to find regressions, rewritten
  expectations and skip inflation. Inverse direction; complementary.
- **failfirst** is a narrow zero-dependency Node CLI for the same fail-before/pass-after
  question with per-test verdicts; no base-ref config, Action or issue workflow.
- **prproof** is a TypeScript readiness/verdict agent gate with a full-suite guard; file-level,
  unpublished and inactive.
- **fairpr** and **slopguard** triage contribution policy and AI-slop signals; neither checks
  whether a PR's tests fail without the fix.

failtopass's bet is to start from the cheapest strong signal a maintainer can re-run locally,
keep it zero-dependency and language-agnostic through the test command, state the limits
plainly, and wrap the user's own agent for the issue-to-test step instead of shipping a model or
a service.

## Roadmap

Shipped in 0.1.0 (including the post-review hardening): base-ref config for `verify`, positive
pass evidence with `summary-allow-skipped` and `exit-code` opt-ins, pytest subtest and Go `-v`
handling, all-passed/tooling non-zero exits classified as environment errors, capture and
collection-error hardening, harness symmetry with POSIX-safe basename matching, changed-file
reporting for everything not applied to base, test-child environment scrubbing, `repro` with
fix-ref red replay, pass-evidence opt-in, safe cleanup, issue JSON validation, state-based resume
and report escaping, and the Action hardening described above.

Next candidates, in no fixed order:

- Per-test fail-to-pass classification (JUnit/structured output) so a pre-existing red test
  cannot carry a weak new test, and touched-test detection.
- A tamper comparison against the previous test content and a sealed-oracle bridge between
  `repro` and `verify` (a maintainer-approved test checked on PRs).
- Flaky-run policy (repeat/bounded retries) and full-suite regression checks.
- An opt-in PR comment workflow and artifact upload for the report; an advisory gate mode.
- Richer issue input (comments, tracebacks) and failure-relevance checks for `repro`; commit
  discovery for linked fix PRs.
- Language presets, container-backed runs, and `repro` on issue labels.

## Validation

See [validation/](validation/) for the issue-reproduction reports, the dogfooding runs of
`verify` on real commits, and the release-tree CI and Action smoke runs. Validation status,
including what has not been exercised (the example workflow verbatim, the Action from a fork or
another repository, and external users), is summarized at the top of
[validation/README.md](validation/README.md) and in the README.
