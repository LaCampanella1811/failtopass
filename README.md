# failtopass

**No red, no green.** Evidence that a bug-fix PR's tests actually catch the bug: the changed
tests must **fail on the base commit** and **pass with the fix**.

`failtopass` is a small, zero-dependency Python CLI and GitHub Action for maintainers. It
produces a reproducible evidence report (Markdown + JSON) that can be attached to a PR, and it
can hand an issue to a coding agent to write the failing test in the first place.

Python 3.10+ · zero runtime dependencies · MIT

(On Python 3.10, TOML configuration is skipped; pass `--test-cmd` explicitly.)

## Why

- "Tests pass" does not tell a reviewer whether the new test would have caught the bug.
- Polished PR descriptions (human or AI-assisted) can hide tests that assert nothing useful.
- Maintainers still reproduce the same issue by hand, on every review.

`failtopass verify` automates the check: it makes two throwaway worktrees, applies only the
PR's test changes to the base commit (red), then runs the same tests at head (green).

## What it ships

| Piece | Purpose |
|---|---|
| `failtopass verify` | Red/green evidence gate for the test files changed between two refs |
| `failtopass repro` | Prepare a worktree + prompt for a coding agent to reproduce an issue with a failing test, optionally run the agent, then verify the result |
| GitHub Action (`action.yml`) | Run the verifier on `pull_request` and write the report to the step summary |

## Quick start (local CLI)

```bash
git clone https://github.com/LaCampanella1811/failtopass
cd failtopass
python -m pip install -e .
```

Create `.failtopass.toml` in the repository you want to check (or use `[tool.failtopass]` in
`pyproject.toml`):

```toml
test-command = "pytest -q {tests}"
# optional
test-globs = ["tests/**", "**/test_*.py"]
timeout = 900
```

Then run it from that repository:

```bash
failtopass verify --base origin/main
```

`--base` is the commit/ref you want the tests to fail on; `--head` defaults to `HEAD`.
`{tests}` is replaced by the changed test files (quoted). If the command has no `{tests}`
placeholder, the test files are appended. Use `--test-file` or `--test-glob` to control which
changed files count as tests.

Example evidence report (trimmed):

```text
# failtopass evidence report

**Verdict: PROVEN (test fails on base, passes on head)**

- base: e9dc71aec2300f38e667f4de9d13ec4b5ebe464f
- head: fb860bd51f05cc607371e3a22a19b328126ba650
- test files: tests/test_calc.py
- test command: python -m pytest -q tests/test_calc.py

## Red: test changes applied to base
  exit code: 1   failure kind: test_failure
  assert -1 == 5

## Green: full change at head
  exit code: 0   1 passed
```

Write the report to files for CI or review:

```bash
failtopass verify --base origin/main --json failtopass.json --markdown failtopass.md
```

### Verdicts

| Verdict | Exit code | Meaning |
|---|---|---|
| `proven` | 0 | Changed tests fail on base and pass on head |
| `no_tests` | 0 (1 with `--fail-on-no-tests`) | No test files changed |
| `not_proven` | 1 | Changed tests also pass on base — they would not have caught the bug |
| `inconclusive` | 1 | Tests fail on base while loading (import/collection error), so the failure does not show behaviour |
| `head_failed` | 1 | Tests still fail at head (or timed out) |
| `error` | 1 | Could not run the check (bad refs, patch conflict, missing test runner/dependencies, ...) |

## GitHub Action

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
      - uses: LaCampanella1811/failtopass@v0
        with:
          base: ${{ github.event.pull_request.base.sha }}
          test-command: pytest -q {tests}
```

`fetch-depth: 0` is needed so the base commit is available. The action installs itself from
`github.action_path`, runs `verify`, writes the report to the step summary, and exits with the
verdict. Inputs: `base`, `test-command`, `test-file`, `test-glob`, `timeout`, `fail-on-no-tests`;
outputs: `verdict`, `report`.

Pin the action to a release tag or commit once a release exists.

## Reproducing an issue with a coding agent

`repro` creates a clean worktree at the chosen commit, builds a prompt from the GitHub issue,
and can run your agent command inside the worktree. After the agent finishes it refuses to
certify if non-test files were changed, runs the new tests, and reports whether they produce a
real (behavioural) failure.

```bash
failtopass repro https://github.com/psf/requests/issues/6102 \
  --repo . --workdir .failtopass/issue-123 \
  --agent-cmd 'YOUR_AGENT_NONINTERACTIVE_COMMAND "{prompt_file}"' \
  --test-cmd 'pytest -q {tests}'
```

`{prompt_file}` and `{worktree}` are substituted; the prompt and agent log are saved in the
work directory. Without `--agent-cmd` you get the worktree and prompt (verdict `prepared`) so
you can run the agent by hand. The tool does not ship a model; bring Codex CLI, Claude Code,
DSH, or any agent that can run a prompt non-interactively (check your agent's own flags).

The agent is instructed not to fix the bug and not to touch non-test source files, and
`failtopass` enforces the latter before certifying. For the green half, run `verify` against a
fix commit or PR.

## When it is not proof

- If the new test also passes on base, the PR does not prove the bug — that is exactly what
  `not_proven` flags.
- If the test cannot even import on base (new modules, new fixtures in non-test files), the
  result is `inconclusive` rather than `proven`. Keep regression tests self-contained.
- The verifier applies only the changed **test files** to base. Tests that depend on new
  production code or build files fail early; that is reported honestly.
- Passing the gate is evidence about the specific changed tests, not a review of everything
  else in the PR.
- If the changed tests pass on base but fail on head, the verdict is `head_failed` (with a note),
  not `not_proven`.
- If the test command itself cannot run (missing test runner or dependencies, bad invocation),
  the verdict is `error`, not evidence either way.
- Only the changed test files are applied to the base worktree. Root-level test infrastructure
  changes (conftest.py, pyproject test settings, new fixtures outside test paths) are not part of
  the base-side patch; tests that need them will be reported as `inconclusive` or fail.
- Default test-file detection treats every file under a test-like directory as a test file,
  including non-Python files. Use `test-globs` / `--test-file` to narrow the selection.
- If the project under test is installed editable in the environment, the base worktree may
  import code from the head checkout and silently hide failures. Use `PYTHONPATH` (e.g. the
  worktree's src directory) or a clean environment when verifying. This is documented, not
  automatic, in 0.1.0.
- `no_tests` exits 0 by default. Use `--fail-on-no-tests` or the Action input
  `fail-on-no-tests: true` to fail the check when no test files changed.

## Security

- Running PR test code is running untrusted code. Use a hosted runner on `pull_request` (not
  `pull_request_target`), request `contents: read`, and never expose secrets to the job.
- The repository's test command comes from the checked-out commit. A PR can change it; that is
  already equivalent to running the PR's tests, but keep permissions minimal.
- `repro` reads issue text from GitHub; treat it as untrusted input. Agent runs inherit your
  local environment, so use a sandbox/VM for untrusted repositories. GitHub tokens
  (`GITHUB_TOKEN`/`GH_TOKEN`) are cleared from the agent's environment by the tool.
- `failtopass` never posts comments, labels, or pushes to GitHub.

## Related work

Other early projects probing the same space: `pr-witness`, `proofcheck-ai`, `failfirst`,
`fairpr` and `slopguard`. They approach it from different angles (base-branch test runs,
PR-claim checks, AI-slop triage). `failtopass` focuses on a zero-dependency local CLI +
composite Action, explicit evidence verdicts, and issue-to-failing-test agent orchestration.

## Validation

- Three real upstream issues (psf/requests #6102 and #4965, pallets/jinja #758) were turned into
  minimal offline failing tests and candidate-fix checks. Each issue reproduces on current
  upstream code at the recorded commits, and each candidate fix flips the test to green. Reports
  and patches are in [docs/validation/](docs/validation/).
- An independent dogfooding run of `failtopass verify` on five real merged commits in
  more-itertools and loguru returned `proven`; negative and crafted cases returned `not_proven`,
  `head_failed`, `inconclusive`, and `no_tests`. That run also found classification and
  verdict bugs which were fixed before finalizing 0.1.0 — see
  [docs/validation/](docs/validation/) for the details.

## Development

```bash
python -m pip install -e . pytest
python -m pytest -q
```

See [docs/design.md](docs/design.md) for the algorithm, trust model, and roadmap, and
[docs/validation/](docs/validation/) for reproduction evidence collected from real issues.

## License

MIT

