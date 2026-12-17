# Validation

These runs were done on 2026-12-16 and 2026-12-17 (Asia/Shanghai): local runs on Windows 10
with Python 3.12.10, plus the release-tree CI run on Ubuntu and Windows. Agents worked
independently: each issue agent was given only an issue URL and a
fresh clone of the upstream repository, asked to write a minimal failing test (not to fix the
bug), to verify a candidate fix if possible, and to avoid any upstream writes. No PR, issue or
comment was created on GitHub. Raw logs and scratch repositories from these runs are not
included in this repository; the tables and records below are the durable summary.

## What has been run, and what has not

- Three real issues were reproduced by hand, before `failtopass repro` existed, as minimal
  offline tests that fail on upstream code, with local candidate fixes that flip them to green
  (see [Issue reproduction](#issue-reproduction-issue-to-failing-test)).
- `failtopass verify` was dogfooded on five real merged commits in more-itertools and loguru and
  on four negative or crafted cases. The first run used the original 0.1.0 build, before the
  base-ref config, pass-evidence and harness-symmetry changes; the verdicts it produced are
  recorded below as history. The same nine commit pairs were re-run on the final build and all
  returned the expected verdicts; see [Re-check on the final build](#re-check-on-the-final-build).
- The release tree (tag `v0.1.0`, commit `c6f17e3`) has 383 tests (177 `tests/test_verify.py`,
  39 `tests/test_cli.py`, 167 `tests/test_repro.py`). CI run
  [49845620733](https://github.com/LaCampanella1811/failtopass/actions/runs/49845620733) passed
  on Ubuntu with Python 3.10–3.13 (with `tomli` installed on 3.10 and `pytest>=9,<10`) and on
  Windows with Python 3.12; details are recorded under
  [Test suite runs](#test-suite-runs). A local serial run on the pre-TAP-fix tree (379 tests)
  passed on Windows 10 / Python 3.12.10 in 704.07s; it is historical. On Python 3.10 the CI
  workflow installs `tomli` so the TOML tests run; without `tomli`, 13 TOML-config CLI tests and
  one TOML test in `tests/test_verify.py` skip and other TOML-dependent tests fail (the no-TOML
  path itself is covered by `test_python310_toml_unavailable_note`). Node-based tests are
  skipped when `node` is absent, and one pytest-subtests test requires pytest 9 or newer.
- The composite Action ran on GitHub against tag `v0.1.0` in a same-repo smoke pull request
  (since closed; the smoke branches were removed). Three runs: a failing-then-fixed test gave
  `PROVEN` ([49846036220](https://github.com/LaCampanella1811/failtopass/actions/runs/49846036220)),
  a vacuous test gave `not_proven` with the Action step failing and the report uploaded
  ([49846624014](https://github.com/LaCampanella1811/failtopass/actions/runs/49846624014)), and a
  reverted fix gave `head_failed`
  ([49846289560](https://github.com/LaCampanella1811/failtopass/actions/runs/49846289560)). The
  smoke test also asserted the workflow-command env scrub and checked the report's non-test
  warning. `examples/workflows/failtopass.yml` uses the same tag and inputs; it was not run
  verbatim as a separate workflow.
- The Action's YAML was parsed, its shell step passed `bash -n`, and the step was also exercised
  locally under Git Bash on Windows against fixture repositories: base-config fallback with
  empty `test-command`/`timeout`, reports written under `RUNNER_TEMP`, `verdict` and `report`
  outputs (including `verdict=error` on rejected inputs), `not_proven`/`no_tests` failure paths,
  `fail-on-no-tests`, pass-evidence modes (`summary`, `summary-allow-skipped`, `exit-code`),
  invalid inputs exiting 2, and an environment-scrub check in which a test tried to write all
  four GitHub command files and dump the scrubbed variables plus fake
  `GITHUB_TOKEN`/`GH_TOKEN`/`ACTIONS_RUNTIME_TOKEN`; it saw none of them and left the files
  untouched. The GitHub smoke runs above are the real-runner check.
- PyPI: the distribution is [`failtopass-cli`](https://pypi.org/project/failtopass-cli/) 0.1.0,
  published from `main` (`a36394d`) through the Trusted Publisher workflow
  ([run 49959573468](https://github.com/LaCampanella1811/failtopass/actions/runs/49959573468)).
  A clean-venv `pip install failtopass-cli==0.1.0` and `failtopass --version` were verified.
  `failtopass` was rejected by PyPI as too similar to the existing `fail-to-pass` project;
  `src/` and `tests/` are unchanged from tag `v0.1.0`. The repository is public and tag
  `v0.1.0` is pushed.
- No external users, no public benchmark, and no real Go/Cargo/Ruby/TypeScript toolchains in
  the end-to-end runs here. Those classifiers are covered by unit tests with standard runner
  output. Local Node cases ran with Node v24.19.0 (spec reporter default), while the CI runner's
  default is the TAP reporter; both reporters are covered. Local end-to-end runs used Windows 10
  and Python 3.12.10; the CI run covers Ubuntu and Windows.

## Issue reproduction: issue to failing test

| Issue | Upstream HEAD | Agent time | Outcome | Evidence |
|---|---|---|---|---|
| [psf/requests#6102](https://github.com/psf/requests/issues/6102): HTTPDigestAuth fails on non-latin credentials | `76dfda3` (requests main, 2026-12-03) | ~15.5 min | **PASS**: reproduced (8/9 new tests fail on HEAD) + candidate fix verified | [requests-6102.md](requests-6102.md) · [test](requests-6102/test_digest_auth_non_latin.py) · [fix](requests-6102/fix.patch) |
| [psf/requests#4965](https://github.com/psf/requests/issues/4965): response read error is forgotten | `76dfda3` (requests main, 2026-12-03) | ~8.5 min | **PASS**: reproduced (real `ChunkedEncodingError` replay failure) + candidate fix verified | [requests-4965.md](requests-4965.md) · [test](requests-4965/test.patch) · [fix](requests-4965/fix.patch) |
| [pallets/jinja#758](https://github.com/pallets/jinja/issues/758): `deepcopy(Template)` raises TypeError | `5ef7011` (jinja main, 2025-06-14) | 10m 26s | **PASS**: reproduced (exact MCVE) + candidate fix verified (full suite 912 passed) | [jinja-758.md](jinja-758.md) · [test](jinja-758/test.patch) · [fix](jinja-758/fix-return-self.patch) |

All three issues were still open upstream as of 2026-12-16. The candidate fixes are local,
unreviewed proposals used to check that each failing test can turn green; they are not claims
that the upstream projects should accept them as-is. For jinja#758, all five recent linked PRs
were closed unmerged (Pallets has an explicit LLM/AI contribution policy), so no merged fix
exists there.

These runs predate `failtopass repro`'s current implementation and were not produced by the
tool; they are the manual work the tool is meant to make repeatable. The test and fix patches
are included so a maintainer can rerun them.

### What these runs show

- Each reported bug could be turned into a minimal, offline, deterministic test that fails on
  current upstream code for the reported reason (not an import/collection error).
- Writing that test from just the issue took 8–15 minutes and 25–45 shell commands per issue,
  including environment setup; the kind of work `failtopass repro` is meant to make repeatable.
- A candidate fix could then flip the test to green, which is the fail-to-pass evidence that
  `failtopass verify` checks for in CI.
- Several practical traps were catalogued (API rate limits, Windows encoding, editable installs
  shadowing worktrees, test runners needing plugins, stale `b'...'` fixes in open PRs). These
  are reflected in the tool's limitations and in [design.md](../design.md).

## Dogfooding: `failtopass verify` on real merged commits (original 0.1.0 build)

An independent agent ran the original 0.1.0 working-tree CLI against real commits in
[more-itertools](https://github.com/more-itertools/more-itertools) and
[loguru](https://github.com/Delgan/loguru) (using separate virtualenvs and clones) on
2026-12-16 19:14–19:27. The table records what that build returned; it is the origin of the
findings below. Rediscovering these cases on the final build is covered in the next section.

| Case | Repo / PR | Base → Head | Verdict | Red → green (summary) |
|---|---|---|---|---|
| POS1 | more-itertools PR #1345 | `08dca284` → `c629214760` | **PROVEN** | 9 failed (OverflowError), 626 passed → 626 passed |
| POS2 | more-itertools PR #1342 | `4aeb4338` → `fbd55137` | **PROVEN** | 2 failed, 620 passed → 622 passed |
| POS3 | more-itertools commit adding `test_seekable_memory.py` | `b5e3886a` → `3eb4053e` | **PROVEN** | 1 failed (AssertionError) → 1 passed |
| POS4 | loguru PR #1576 | `5a371fa0` → `0c9c8141` | **PROVEN** | 1 failed, 171 passed → 172 passed |
| POS5 | loguru commit (`parse_size("1EB")`) | `54a89869` → `58e8b731` | **PROVEN** | 4 failed, 50 passed → 54 passed |
| NEG1 | more-itertools test-only commit | `1f0053e0` → `a3d5d2eb` | **NOT PROVEN** (tests also pass on base) | 147 passed → 147 passed |
| NEG2 | more-itertools source-only commit | `2fcba765` → `c4ce05e3` | **NO TEST CHANGES** (exit 0 by default) | not run |
| NEG3 | crafted head with tests but no fix | `08dca284` → `22369158` | **NOT PROVEN** (still fails on head) | 9 failed → 9 failed |
| NEG4 | crafted head with a new-module test | `08dca284` → `e72a45b5` | **INCONCLUSIVE** (test cannot load on base) | collection error → 1 passed |

Full SHAs: POS1 `08dca284ba5446a026afdc34067b658f9da989eb` → `c629214760c78c0a2235e896d335cccfb3a64466`;
POS2 `4aeb4338ae1407d8da9723e86da99efeb446f719` → `fbd55137fe47b44f55190c3714c75f1b21bf834d`;
POS3 `b5e3886a37209bb880f17d82fbf4ba00ece0e41e` → `3eb4053e1aacac53853f6e0abae556f280726f01`;
POS4 `5a371fa0ee42d884aaa761906bd4b842f6037c61` → `0c9c8141f065cea8be9fa83153b1cb076be778f7`;
POS5 `54a8986954c0d611606e7ce10f22a9c07192daeb` → `58e8b7318efee74eb226b516ac626fcca54cacfe`;
NEG1 `1f0053e0d9663cb5a30061e4cbe9d4bade5b40e2` → `a3d5d2ebf3a0b2ff7f3e0c895e3c775bcc810572`;
NEG2 `2fcba76555fe5dec0ccccc6b30e6dda584b288d2` → `c4ce05e30edd27ce082c6b4a6e8c57a7c8acfa30`;
NEG3 `08dca284ba5446a026afdc34067b658f9da989eb` → `223691587d48420c5855ef67cba6b26b28ace13b`;
NEG4 `08dca284ba5446a026afdc34067b658f9da989eb` → `e72a45b52158cc0fd7f71418ef71db54848747c1`.

The run found real problems in the tool. Fixed before the reviews, in the original 0.1.0 build:

- **Fixed**: a genuine fail-to-pass test whose assertion text contained `No module named` was
  misclassified as `INCONCLUSIVE` (substring-based load-error detection). Classification now
  keys off collection/runner structure and exit codes; an assertion-message regression test was
  added.
- **Fixed**: when the changed tests passed on base but failed on head, the verdict only said
  "tests also pass on base" and ignored the head failure. Now the verdict is `head_failed` with
  an explanatory note.
- **Fixed**: missing runners or broken test invocations (for example pytest exit 4, "no module
  named" without failed tests) are now reported as `environment_error` → verdict `error` instead
  of being treated as test evidence.

Documented sharp edges that remain: `no_tests` exits 0 by default (use `--fail-on-no-tests` or
the Action input); default test-file detection includes every file under test-like directories
(use `test-globs` / `--test-file`); editable installs can make the base run import head code
(use `PYTHONPATH` or a clean environment for the project under test); a test that only fails to
load on base is `inconclusive`, not `proven`.

## Re-check on the final build

During the final documentation pass, the same nine commit pairs were re-run against the final
tree, using the same clones and virtualenvs and the command `--test-cmd 'python -m pytest -q
{tests}'` (base-ref config is absent in these repos, so the explicit command is the trusted
override). The first pass after the pass-evidence rewrite found a real gap: pytest 9.2 prints a
terminal line such as `626 passed, 11327 subtests passed in 13.28s` for `unittest` `subTest`
tests, and the summary parser did not accept the `N subtests passed` token. The green run of
POS1, POS2 and NEG1 was recorded as `summary_missing`, so those cases came out `inconclusive`.

The pytest count grammar was extended for `subtests passed/failed/skipped` (subtests alone
never count as a real pass; `subtests failed` counts as a failure and subtest skips as skips),
with regression tests. The nine pairs were then run three times: on the first post-fix build,
on the stable build before the final review fixes, and on the final release tree. All three
runs produced the same verdicts and counts:

| Case | Original build | Final build | Red → green (final build) |
|---|---|---|---|
| POS1 | proven | **proven** | 9 failed, 626 passed, 11318 subtests passed → 626 passed, 11327 subtests passed |
| POS2 | proven | **proven** | 2 failed, 620 passed, 11318 subtests passed → 622 passed, 11318 subtests passed |
| POS3 | proven | **proven** | 1 failed → 1 passed |
| POS4 | proven | **proven** | 1 failed, 171 passed → 172 passed |
| POS5 | proven | **proven** | 4 failed, 50 passed → 54 passed |
| NEG1 | not_proven | **not_proven** | 147 passed, 9881 subtests passed → 147 passed, 9881 subtests passed (both positive) |
| NEG2 | no_tests | **no_tests** | not run |
| NEG3 | head_failed | **head_failed** | 9 failed, 626 passed, 11318 subtests passed → same |
| NEG4 | inconclusive | **inconclusive** | collection error (`1 error in 0.29s`, `Interrupted: 1 error during collection`) → 1 passed |

All nine cases return the expected verdicts under the final rules: the three positive
more-itertools cases pass only because the subtest summary is parsed, NEG1 is `not_proven` on
positive evidence from both runs, NEG3 is `head_failed`, NEG4 is `inconclusive` from a base
`load_error`, and NEG2 is `no_tests`. POS1/POS2/NEG1 green runs are recorded with
`evidence=passed` (626/622/147 real tests passed), and NEG1 base and green both report the
subtests counts. The raw reports from these runs are not included in this repository; the table
above is the durable summary.

## What changed after the independent reviews

Two independent reviews tried to break the gate and the reproducer. These are the behaviours
those reviews changed before this snapshot:

- **Base-ref config for `verify`.** Test command, selection, timeout and pass-evidence mode are
  read from the `--base` commit (or explicit flags / Action inputs), never from HEAD or the
  working tree. A PR can no longer loosen its own gate. `.failtopass.toml` on base shadows
  `[tool.failtopass]`; a BOM is accepted; a symlinked base config is followed inside the same
  commit; a malformed base config is an error unless `--test-cmd` is given (then it continues
  with explicit arguments and a note), and malformed selection is ignored with a note when an
  explicit command or selection is given.
- **Positive pass evidence, three modes.** Exit 0 no longer counts by itself. `summary` (the
  default) needs a recognised runner summary with at least one real passed test and no
  failed/skipped/xfailed/xpassed tests; `summary-allow-skipped` accepts at least one real passed
  test alongside skips/xfails (all-skipped still fails); `exit-code` accepts exit 0 only when no
  recognised summary exists (recognised skip/fail summaries are still rejected). Recognised
  runners: pytest, unittest, Jest, Mocha, `node --test`, `cargo test`, `go test -v`. pytest 9
  subtest counts (`subtests passed/failed/skipped`) are parsed; pre-progress summary-like lines
  are ignored while a second summary after progress makes evidence ambiguous; unittest needs one
  `Ran N`/`OK` pair; non-verbose Go `ok` is unverified (`-v` required) and Vitest/Ruby/TypeScript
  have no pass-summary parser.
- **Tooling failures are not red evidence.** A non-zero exit whose runner output has no
  failing-test entry (coverage threshold, lint step, `pytest && lint`, a skipped run exiting 1,
  unittest `OK` with one or more runs) is classified `environment_error`, not `test_failure`, so
  it yields `error` instead of a false `proven`. `FAILED`/`ERROR` entries count only inside
  pytest's real short-summary section and in pytest's nodeid/file shape; a wrapper or lint line
  such as `FAILED lint check` is not a failing test. `errors` and `subtests failed` count as
  reported failures.
- **Capture and collection-error hardening.** A capture ends on a terminal summary line only at
  the end of output; `-rN`/`--no-summary` disables the short-summary anchor; output after
  pytest's last terminal summary line is dropped; import classification trusts real
  short-summary entries and only falls back to `E`/block scanning when none exist; a collection
  error needs a claimed `errors` summary after the last failure section or a real short-summary
  `ERROR` entry. Fake block headers (including ones followed by `>`/source/traceback lines),
  terminal lines, error counts and `-rN` fake short summaries in captured or `-s` output no
  longer flip `proven`. A complete fake failure block in summary-suppressed output can still
  cause a conservative `inconclusive`; fake post-summary text that prints its own terminal
  summary line is the other documented residual. `node --test`, `vitest`, `jest`, `mocha`,
  `cargo` and `go` commands are excluded from output-based pytest detection.
- **Node TAP output.** Node's `--test` default reporter differs by version: Node 24 on this
  host uses the spec reporter, while the CI runner uses the TAP reporter. Missing-module
  failures at test-file load or inside a lazy `require`/`import` are recognised as load errors
  in both reporters (TAP-prefixed `# Error:` lines, `requireStack`, `code: MODULE_NOT_FOUND`,
  `Subtest` and stack frames, and wrapper commands), while a TAP assertion failure stays a test
  failure. The first CI runs exposed the gap: local runs had only exercised the spec reporter.
- **Harness symmetry, POSIX-safe.** Changed harness files (`conftest.py`, `pytest.ini`/
  `.pytest.ini`/`pytest.toml`/`.pytest.toml`, `tox.ini`, `setup.cfg`, `pyproject.toml`,
  `.coveragerc`, Jest/Vitest/Vite config and setup, `.mocharc.*`, `package.json`,
  `tsconfig.json`, Babel config, `Makefile`/`makefile`/`GNUmakefile`, `justfile`, `noxfile.py`)
  are applied to the base worktree and listed in `harness_files`. Matching is case-insensitive
  on the basename, so `GNUmakefile` works on Linux as well as Windows. A changed harness file
  that is a symlink at head is refused.
- **Changed files not applied to base are listed.** `non_test_files`, the report line and a note
  cover every changed path not applied to base, including unselected test-path files
  (helpers/fixtures when selection is narrowed), source/data files and docs. Tests can read
  those files, so `proven` still does not mean the fix caused the pass; harness files remain
  trusted PR-controlled code.
- **Test-child environment and Action.** `verify` removes the GitHub command-file variables and
  tokens from test children; the Action removes them from the whole verify process, writes
  reports under `RUNNER_TEMP`, exposes `report` as a path, sets `verdict=error` when it rejects
  an input, supports `pass-evidence` and an empty-by-default `timeout` (base config then
  applies), and the README/example use `persist-credentials: false`. The Action was exercised
  locally as described above.
- **Reports are written before printing and console-safe.** `--json`/`--markdown` files are
  written as UTF-8 before anything is printed; printed output replaces characters the console
  code page cannot encode (for example `?` on a GBK console), so non-ASCII runner output no
  longer crashes the CLI or loses artifacts. Test children still inherit the ambient environment
  and encoding: on a legacy-code-page host a Python test printing non-ASCII under `-s` can raise
  `UnicodeEncodeError` inside the child (reported as `head_failed`); running the CLI with
  `PYTHONIOENCODING=utf-8` (inherited by children) avoids it.
- **`repro` fix-ref red replay.** When the fix ref changes test-side files relative to the
  prepared commit (built-in test paths, harness files, or paths selected by the effective
  `test-globs`), that state is applied to a red-side worktree at the prepared commit together
  with `changes.patch`, and the test must still fail as a test failure. If it passes, the
  verdict is `not_reproduced`; when the base run failed and only the replay passed, the label
  says the test passes on the prepared commit once the fix ref's test-side changes are applied
  (the failure is not from the source fix). If comparable, the fix run must pass with positive
  evidence (`summary` or the opt-in `exit-code`), giving `fix_verified`; a test failure at the
  fix ref is `fix_failed`; a conflict, timeout, load/environment error or unverified exit 0 is
  `fix_unverified`. The red run is recorded as `fix_red_test`. With a narrow test glob, fix-ref
  helpers in the selected test file's own directory that do not match the glob are named in a
  note as trusted fix-side changes (helpers higher up are trusted without that note); a broad
  glob such as `*.py` matches production source and replays the fix on red (conservatively
  `not_reproduced`), with a warning. This closes the blockers where `tests/__init__.py`,
  helpers, fixture data or custom-glob test support changed only at the fix ref could produce
  `REPRODUCED AND FIX-VERIFIED`, and it removes the earlier blanket refusal of fix refs that
  touch harness files or add their own tests.
- **`repro` inputs and safety.** `--cleanup` never removes the worktree when `changes.patch`
  could not be saved or is empty while changes exist; malformed-shape `--issue-json` (arrays,
  scalars, `null`, numeric fields) exits 2 before touching git and leaves no orphan worktree;
  network, HTTP and non-JSON API responses are clean exit-2 errors; config types are validated;
  `changed_files` is the net change (committed-then-reverted work is not a change); resume falls
  back to state `test-command`/`test-globs`/`pass-evidence` (explicit flag > working-tree config
  > state > summary), and the pass-evidence mode resolved at preparation is stored in the state;
  `repro` supports `pass-evidence` (`summary` or `exit-code`, config or `--pass-evidence`), while
  `summary-allow-skipped` is `verify`-only and gives a clear error suggesting
  `--pass-evidence summary`; an unreadable working-tree config is tolerated with `--test-cmd`
  (warning; malformed `test-globs` tolerated with an explicit command/glob); committed non-test
  guidance says restoring files in the worktree is enough (reset is optional); report
  notes/filenames are Markdown-escaped.
- **CLI/report edges.** `--json`/`--markdown` write failures exit 2 cleanly (a failure on the
  first target stops before later targets); `no_tests` wins over a missing test command;
  harness-only changes report `harness_files`; `--pass-evidence` and `--fix-ref` are documented
  in help and docs.

## Test suite runs

The suite is `python -m pytest -q` from the repository root, after `python -m pip install -e .
'pytest>=9,<10'` (plus `tomli` on Python 3.10, and Node.js for the Node-based tests). On the
release tree, `python -m pytest --collect-only -q` collects 383 tests (177
`tests/test_verify.py`, 39 `tests/test_cli.py`, 167 `tests/test_repro.py`).

- **Release tree (383 tests): CI run
  [49845620733](https://github.com/LaCampanella1811/failtopass/actions/runs/49845620733), on
  commit `c6f17e3` / tag `v0.1.0`:** all jobs passed — Ubuntu for Python 3.10, 3.11, 3.12 and
  3.13 (with `tomli` installed on 3.10) and Windows for Python 3.12 (which ran the Node TAP
  fix). This is the release gate for the suite; see the run for per-job timing.
- **Local serial run on the pre-TAP-fix tree (379 tests):** 379 passed in 704.07s (11:44), exit
  0, Windows 10, Python 3.12.10, pytest 9.1.1, Node v24.19.0, 2026-12-16
  23:50:30–2026-12-17 00:02:14. Historical: it predates the Node TAP-reporter handling added
  before the release, and the CI run above is the release-tree record.
- **Pre-encoding-tests tree (373 tests):** before the six CLI console-encoding tests were added,
  a local serial run passed 373 in 641.52s (10:41), exit 0 (Windows 10, Python 3.12.10, pytest
  9.1.1, 2026-12-16 23:32:47–23:43:29). Historical.
- **Earlier tree (325 tests):** 325 passed in 514.92s; two further independent serial runs on
  that tree passed in 511.70s and 511.53s. Historical.
- **Earlier tree (259 tests):** four serial runs passed in 394.33s, 453.41s, 371.72s and
  364.35s. Historical.
- An earlier CI run on the initial commit passed; it predates the release-tree code and the Node
  TAP handling. The release-tree CI run above supersedes it. Without `tomli`, 13 TOML-config
  CLI tests and one verify TOML test skip, and other TOML-dependent tests fail; the no-TOML
  path itself is covered by `test_python310_toml_unavailable_note`.

## Reproducing these checks

See the per-issue folders for the exact test and fix patches. The upstream repositories and
commit SHAs are listed above; running `failtopass verify` on a commit pair requires the
project's test dependencies in the environment (per-issue notes describe what was needed).

For the dogfood pair POS1, for example:

```bash
failtopass verify --repo /path/to/more-itertools \
  --base 08dca284ba5446a026afdc34067b658f9da989eb \
  --head c629214760c78c0a2235e896d335cccfb3a64466 \
  --test-cmd 'python -m pytest -q {tests}'
```

POS1/POS2/NEG1 need pytest 9 on the test runner for `subTest` tests (pytest 9.1.1 and 9.2.0
were used); older pytest versions print a plain `N passed` line and are simpler. The re-check
used separate virtualenvs with the projects' test dependencies, so the red/green counts above
come from those environments. The issue-reproduction and dogfooding reports in this directory
are the durable record; raw logs are not included in the repository. To reproduce the release
suite locally, run `python -m pytest -q` from the repository root; the CI workflow uses the same
command on Ubuntu and Windows.

## Limits of this validation

- It covers three issues, nine commit pairs (including two crafted negative heads), two
  repositories, local end-to-end runs on one Windows 10/Python 3.12.10 machine, and CI on
  Ubuntu (Python 3.10–3.13) and Windows (Python 3.12). It is not a benchmark and has no external
  users yet.
- The Action has run on GitHub only in the same-repo smoke pull request recorded above;
  `examples/workflows/failtopass.yml` was not run verbatim as a separate workflow. The Action
  has not been exercised from a fork or another repository.
- Go, Cargo, Ruby and TypeScript classification is exercised with unit tests and standard
  runner output fixtures; those toolchains were not installed for the end-to-end runs. Go pass
  evidence requires `-v`; Vitest, Ruby and TypeScript pass evidence requires `exit-code`.
- The pass-evidence parser is still young. The re-check caught the pytest `subtests passed`
  gap, which was fixed with regression tests; `summary-allow-skipped` and `exit-code` are
  explicit trade-offs, not guarantees. An unrecognised summary is reported as unverified, not as
  proof that tests passed or failed. Known conservative residuals: a complete fake failure block
  inside captured output under `-rN`/`--no-summary` can make a real failure `inconclusive`; fake
  post-summary text that prints its own terminal summary line is treated as post-summary input;
  Go `--- PASS:` lines printed by tests are trusted under `summary-allow-skipped`.
- `verify` is file-level, has no tamper comparison, and trusts changed harness files and the
  tests themselves; `repro` without `--fix-ref` accepts any failing test. See
  [design.md](../design.md#evidence-semantics-and-limits) for the complete list.
- The PyPI distribution is `failtopass-cli` 0.1.0; a clean-venv install from PyPI was verified.
  No external user adoption has been measured.
