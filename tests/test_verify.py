from __future__ import annotations

import fnmatch
import os
import re
import shlex
import shutil
import subprocess

import pytest

import failtopass.verify as verify_module
from failtopass.config import TOML_AVAILABLE
from failtopass.gitops import (
    HARNESS_PATTERNS,
    TestPathError,
    build_test_command,
    file_mode,
    is_harness_path,
    list_worktree_changes,
    quote_tests,
)
from failtopass.verify import (
    CHILD_ENV_VARS_TO_SCRUB,
    RunResult,
    VerifyResult,
    _classify_failure_detail,
    _looks_like_pytest,
    _pass_evidence,
    _pytest_reported_failures,
    classify_failure,
    fenced_code,
    inline_code,
    render_markdown,
    verify,
)

TEST_CMD = "python -m pytest -q {tests}"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def git(repo, *args):
    env = os.environ.copy()
    env.update(GIT_ENV)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    write(repo, "calc.py", "def add(a, b):\n    return a - b\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, base


def write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def git_commit(repo, message):
    """Commit the index as-is (used to commit hand-built symlink entries)."""
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def git_blob(repo, text):
    env = os.environ.copy()
    env.update(GIT_ENV)
    proc = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=text, capture_output=True, text=True, env=env, check=True,
    )
    return proc.stdout.strip()


def make_repo_with(tmp_path, files):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    for rel, text in files.items():
        write(repo, rel, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, base


CALC_BUG = "def add(a, b):\n    return a - b\n"
CALC_FIX = "def add(a, b):\n    return a + b\n"
PYTEST_CONFIG = 'test-command = "python -m pytest -q {tests}"\n'
UNITTEST_CONFIG = 'test-command = "python -m unittest -v {tests}"\n'
TEST_ADD = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def test_proven_when_test_fails_on_base_and_passes_on_head(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "fix add and add a regression test")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.status == "failed"
    assert result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.status == "passed"
    assert result.green.evidence == "passed"
    assert result.test_files == ["tests/test_calc.py"]
    # BLOCKER-4 residual: changed non-test files are reported as not applied to base.
    assert result.non_test_files == ["calc.py"]
    assert any("NOT applied to the base worktree" in note for note in result.notes)
    markdown = result.render_markdown()
    assert "- non-test files (not applied to base): `calc.py`" in markdown
    assert "- pass evidence: passed" in markdown


def test_not_proven_when_new_test_passes_on_base(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_existing_behaviour():\n    assert add(2, 3) == -1\n")
    head = commit(repo, "add a test that does not prove a fix")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "not_proven"
    assert result.red is not None and result.red.status == "passed"


def test_head_failed_when_test_still_fails(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "add failing test without fixing")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "head_failed"
    assert result.red is not None and result.red.status == "failed"
    assert result.green is not None and result.green.status == "failed"


def test_no_tests_when_only_source_changed(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "README.md", "docs only\n")
    head = commit(repo, "fix without a test")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "no_tests"
    assert result.test_files == []
    # Regression for the no_tests hint: --test-cmd is the command, --test-glob selects files.
    assert any("--test-glob" in note for note in result.notes)
    assert not any("--test-cmd globs" in note for note in result.notes)


def test_inconclusive_when_test_cannot_load_on_base(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc2.py", "def mul(a, b):\n    return a * b\n")
    write(repo, "tests/test_calc2.py",
          "from calc2 import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n")
    head = commit(repo, "add a new module with a test")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.status == "passed"
    assert result.green.evidence == "passed"


def test_explicit_test_file_and_glob(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "fix")

    result = verify(repo, base, head=head, test_command=TEST_CMD,
                    test_files=["tests/test_calc.py"], timeout=120)
    assert result.verdict == "proven"

    result2 = verify(repo, base, head=head, test_command=TEST_CMD,
                     test_globs=["tests/*"], timeout=120)
    assert result2.verdict == "proven"

    result3 = verify(repo, base, head=head, test_command=TEST_CMD,
                     test_files=["tests/not_changed.py"], timeout=120)
    assert result3.verdict == "no_tests"
    assert result3.notes


def test_assertion_message_mentioning_missing_module_is_test_failure(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5, 'No module named foo'\n")
    head = commit(repo, "fix")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


# --- Round-4 review: FAILED-shape wrapper, capture hardening, node, unittest wrapper ------


def _capture_payload(*lines):
    body = "from calc import add\n\n\ndef test_add():\n"
    for line in lines:
        body += "    print(%r)\n" % (line,)
    return body + "    assert add(2, 3) == 5\n"


_FAILURE_HEAD = (
    "=== FAILURES ===\n"
    "___ test_add ___\n"
    ">       assert add(2, 3) == 5\n"
    "E       assert -1 == 5\n"
    "tests/test_calc.py:5: AssertionError\n"
    "---------------------------- Captured stdout call -----------------------------\n"
)
_SUMMARY_TAIL = (
    "=== short test summary info ===\n"
    "FAILED tests/test_calc.py::test_add - assert -1 == 5\n"
    "1 failed in 0.13s\n"
)


@pytest.mark.parametrize("output, command, expected", [
    # Captured block header followed by realistic-looking context lines and a fake E line.
    (_FAILURE_HEAD + "_____ test_fake _____\n>       assert False\n"
     "E   ModuleNotFoundError: No module named 'fake'\n" + _SUMMARY_TAIL,
     "python -m pytest -q tests/test_calc.py", "test_failure"),
    (_FAILURE_HEAD + "_____ test_fake _____\n    x = 1\n"
     "E   ModuleNotFoundError: No module named 'fake'\n" + _SUMMARY_TAIL,
     "python -m pytest -q tests/test_calc.py", "test_failure"),
    (_FAILURE_HEAD + "_____ test_fake _____\nTraceback (most recent call last):\n  File x\n"
     "ModuleNotFoundError: No module named 'fake'\n" + _SUMMARY_TAIL,
     "python -m pytest -q tests/test_calc.py", "test_failure"),
    # Captured fake terminal summary lines no longer end the capture (the real terminal summary
    # is the last non-empty line of output).
    (_FAILURE_HEAD + "1 failed in 0.13s\n_____ test_fake _____\n"
     "E   ModuleNotFoundError: No module named 'fake'\n" + _SUMMARY_TAIL,
     "python -m pytest -q tests/test_calc.py", "test_failure"),
    (_FAILURE_HEAD + "1 passed in 0.01s\n_____ test_fake _____\n"
     "E   ModuleNotFoundError: No module named 'fake'\n" + _SUMMARY_TAIL,
     "python -m pytest -q tests/test_calc.py", "test_failure"),
    # Captured fake error count + fake ERRORS section + banner.
    (_FAILURE_HEAD + "1 error in 0.13s\n=== ERRORS ===\n"
     "_____________________ ERROR collecting tests/fake.py ______________________\n" + _SUMMARY_TAIL,
     "python -m pytest -q tests/test_calc.py", "test_failure"),
    # -s: fake ERRORS + banner + fake error count before the real failure section.
    ("=== ERRORS ===\n"
     "_____________________ ERROR collecting tests/fake.py ______________________\n"
     "1 error in 0.13s\n"
     "F\n"
     "=== FAILURES ===\n"
     "___ test_add ___\n"
     ">       assert add(2, 3) == 5\n"
     "E       assert -1 == 5\n"
     "tests/test_calc.py:5: AssertionError\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_calc.py::test_add - assert -1 == 5\n"
     "1 failed in 0.13s\n",
     "python -m pytest -q -s tests/test_calc.py", "test_failure"),
    # -rN: no real short summary, so a captured fake short-summary section + import entry stays
    # captured and the real E line (assertion) decides.
    ("=== FAILURES ===\n"
     "___ test_add ___\n"
     ">       assert add(2, 3) == 5\n"
     "E       assert -1 == 5\n"
     "tests/test_calc.py:5: AssertionError\n"
     "---------------------------- Captured stdout call -----------------------------\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_calc.py::test_add - ModuleNotFoundError: No module named 'fake'\n"
     "1 failed in 0.13s\n",
     "python -m pytest -q -rN tests/test_calc.py", "test_failure"),
    # Default control: a fake short summary inside captured output is not the last real summary.
    (_FAILURE_HEAD + "=== short test summary info ===\n"
     "FAILED tests/test_calc.py::test_add - ModuleNotFoundError: No module named 'fake'\n"
     + _SUMMARY_TAIL,
     "python -m pytest -q tests/test_calc.py", "test_failure"),
    # A fake failure block printed after pytest's real terminal summary (atexit) is post-summary
    # text: the real failure detail decides.
    ("=== FAILURES ===\n"
     "___ test_add ___\n"
     ">       assert add(2, 3) == 5\n"
     "E       assert -1 == 5\n"
     "tests/test_calc.py:5: AssertionError\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_calc.py::test_add - assert -1 == 5\n"
     "1 failed in 0.13s\n"
     "=== FAILURES ===\n"
     "___ test_fake ___\n"
     "E   ModuleNotFoundError: No module named 'fake'\n",
     "python -m pytest -q tests/test_calc.py", "test_failure"),
])
def test_classify_round4_capture_payloads(output, command, expected):
    assert classify_failure(output, exit_code=1, command=command) == expected


def test_failed_wrapper_lines_require_pytest_short_summary_shape():
    lint = "1 passed in 0.05s\nFAILED lint check: 3 style violations\n"
    assert _classify_failure_detail(lint, 1, "python -m pytest -q")[0] == "environment_error"
    assert _classify_failure_detail(lint, 2, "python -m pytest -q")[0] == "environment_error"
    colon = "1 passed in 0.05s\nFAILED: lint check: 3 style violations\n"
    assert _classify_failure_detail(colon, 1, "python -m pytest -q")[0] == "environment_error"
    # A pytest-shaped entry outside a real short-summary section does not override an all-passed
    # summary (a -s test can print one); the all-passed + non-zero rule applies.
    printed = "1 passed in 0.05s\nFAILED tests/x.py::t - assert 1 == 2\n"
    assert _classify_failure_detail(printed, 1, "python -m pytest -q")[0] == "environment_error"
    # Real short-summary FAILED entries are still failing tests, including with wrapper exit 2.
    real = (
        "=== FAILURES ===\n___ t ___\nE   assert 1 == 2\n"
        "=== short test summary info ===\nFAILED tests/x.py::t - assert 1 == 2\n1 failed in 0.05s\n"
    )
    assert _classify_failure_detail(real, 1, "python -m pytest -q")[0] == "test_failure"
    assert _classify_failure_detail(real, 2, "python runner.py tests/x.py")[0] == "test_failure"
    assert _pytest_reported_failures(["FAILED lint check: 3 style violations"]) is False
    assert _pytest_reported_failures([
        "=== short test summary info ===",
        "FAILED tests/x.py::t - assert 1 == 2",
        "1 failed in 0.05s",
    ]) is True


def test_failed_lint_wrapper_is_environment_error(tmp_path):
    runner = (
        "import pathlib, subprocess, sys\n"
        "src = pathlib.Path('calc.py').read_text(encoding='utf-8')\n"
        "rc = subprocess.call([sys.executable, '-m', 'pytest', '-q', *sys.argv[1:]])\n"
        "if rc != 0:\n    sys.exit(rc)\n"
        "if 'a + b' in src:\n    sys.exit(0)\n"
        "print('FAILED lint check: 3 style violations')\n"
        "sys.exit(1)\n"
    )
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "runner.py": runner,
        ".failtopass.toml": 'test-command = "python runner.py {tests}"\n',
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) in (-1, 5)\n")
    head = commit(repo, "vacuous test passes on base; wrapper prints FAILED lint line and exits 1")

    result = verify(repo, base, head=head)

    assert result.verdict == "error"
    assert result.verdict != "proven"
    assert result.red is not None and result.red.failure_kind == "environment_error"
    assert any("no failed tests" in note and "tooling" in note for note in result.notes)


def test_unittest_double_ok_wrapper_is_environment_error(tmp_path):
    wrapper = (
        "import pathlib, subprocess, sys\n"
        "marker = pathlib.Path('marker.txt').exists()\n"
        "for _ in range(1 if marker else 2):\n"
        "    rc = subprocess.call([sys.executable, '-m', 'unittest', '-v', *sys.argv[1:]])\n"
        "    if rc:\n        sys.exit(rc)\n"
        "sys.exit(0 if marker else 1)\n"
    )
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "runner.py": wrapper,
        ".failtopass.toml": 'test-command = "python runner.py {tests}"\n',
    })
    write(repo, "marker.txt", "head\n")
    write(repo, "tests/test_calc.py",
          "import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
          "    def test_add(self):\n        self.assertIn(add(2, 3), (-1, 5))\n")
    head = commit(repo, "vacuous unittest; base runs twice and exits 1, head once and exits 0")

    result = verify(repo, base, head=head)

    assert result.verdict == "error"
    assert result.verdict != "proven"
    assert result.red is not None and result.red.failure_kind == "environment_error"


def test_unittest_multiple_ok_nonzero_exit_classification():
    output = "Ran 1 test in 0.001s\n\nOK\nRan 1 test in 0.001s\n\nOK\n"
    assert _classify_failure_detail(output, 1, "python runner.py tests/test_x.py")[0] == "environment_error"
    assert _classify_failure_detail(output, 2, "python runner.py tests/test_x.py")[0] == "environment_error"
    # A FAILED result still means a test failure, not a wrapper error.
    failed = "Ran 1 test in 0.001s\n\nOK\nRan 1 test in 0.002s\n\nFAILED (failures=1)\n"
    assert _classify_failure_detail(failed, 1, "python runner.py tests/test_x.py")[0] == "test_failure"


def test_atexit_fake_failure_block_after_summary_is_test_failure(tmp_path):
    test_src = (
        "import atexit\nfrom calc import add\n\n\n"
        "atexit.register(lambda: print('=== FAILURES ===\\n___ test_fake ___\\n"
        "E   ModuleNotFoundError: No module named fake'))\n\n\n"
        "def test_add():\n    assert add(2, 3) == 5\n"
    )
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", test_src)
    head = commit(repo, "fix + test whose atexit prints a fake failure block after pytest's summary")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


@pytest.mark.parametrize("name, payload, config", [
    ("cap-hdr-gt-e", _capture_payload("_____ test_fake _____", ">       assert False",
                                      "E   ModuleNotFoundError: No module named 'fake'"), PYTEST_CONFIG),
    ("cap-fake-terminal-e", _capture_payload("1 failed in 0.13s", "_____ test_fake _____",
                                             "E   ModuleNotFoundError: No module named 'fake'"), PYTEST_CONFIG),
    ("cap-error-count-errors", _capture_payload("1 error in 0.13s", "=== ERRORS ===",
                                                "_____________________ ERROR collecting tests/fake.py ______________________"), PYTEST_CONFIG),
    ("s-fake-errors-count", _capture_payload("=== ERRORS ===",
                                             "_____________________ ERROR collecting tests/fake.py ______________________",
                                             "1 error in 0.13s"),
     'test-command = "python -m pytest -q -s {tests}"\n'),
    ("rN-fake-short-summary", _capture_payload("=== short test summary info ===",
                                               "FAILED tests/test_calc.py::test_add - ModuleNotFoundError: No module named 'fake'"),
     'test-command = "python -m pytest -q -rN {tests}"\n'),
    ("default-fake-short-summary", _capture_payload("=== short test summary info ===",
                                                    "FAILED tests/test_calc.py::test_add - ModuleNotFoundError: No module named 'fake'"),
     PYTEST_CONFIG),
])
def test_round4_capture_adversarial_e2e(tmp_path, name, payload, config):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": config})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", payload)
    head = commit(repo, "fix + test printing adversarial fake markers: " + name)

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "passed"


def test_s_test_printed_summary_before_progress_is_ignored_for_pass_evidence():
    output = "1 error in 0.13s\n.                                                                        [100%]\n1 passed in 0.05s\n"
    info = _pass_evidence(output, "python -m pytest -q -s tests/test_x.py")
    assert info["evidence"] == "passed"
    assert info["counts"]["passed"] == 1
    # A summary printed after pytest's progress (atexit, wrapper) is still ambiguous.
    after = "s                                                                        [100%]\n1 skipped in 0.02s\n1 passed in 0.01s\n"
    info_after = _pass_evidence(after, "python -m pytest -q tests/test_x.py")
    assert info_after["evidence"] == "summary_missing"
    assert "multiple pytest summary lines" in info_after["note"]
    twice = (". [100%]\n1 passed in 0.05s\n. [100%]\n1 passed in 0.06s\n")
    assert _pass_evidence(twice, "python -m pytest -q tests/test_x.py")["evidence"] == "summary_missing"


def test_suppressed_printed_exception_line_is_not_failure_detail():
    # -s test prints an E-like line before lazily importing a new module; with --tb=no -rN there is
    # no real failure detail, so the run must stay conservative.
    output = "E   ModuleNotFoundError: No module named 'fake'\nF [100%]\n1 failed in 0.10s\n"
    assert _classify_failure_detail(output, 1, "python -m pytest -q --tb=no -rN -s tests/x.py")[0] == "load_error"


def test_known_runner_commands_include_node_jest_vitest_mocha():
    output = ["=== FAILURES ===", "___ test_x ___", "E   assert False", "1 failed in 0.1s"]
    for command in (
        "go test ./...",
        "cargo test",
        "npx jest",
        "npx vitest run",
        "npx mocha tests/x.js",
        "node --test tests/x.test.cjs",
    ):
        assert _looks_like_pytest(output, command) is False, command
    assert _looks_like_pytest(output, "pytest -q") is True


@pytest.mark.parametrize("test_source", [
    # Ordinary passing node test.
    ("const test = require('node:test');\n"
     "const assert = require('node:assert');\n"
     "const calc = require('../calc.cjs');\n"
     "test('add', () => { assert.equal(calc.add(2, 3), 5); });\n"),
    # Passing node test that prints pytest-like section/block lines at column 0.
    ("const test = require('node:test');\n"
     "const assert = require('node:assert');\n"
     "const calc = require('../calc.cjs');\n"
     "test('add', () => { console.log('=== FAILURES ==='); console.log('___ test_fake ___'); "
     "console.log('E   ModuleNotFoundError: No module named fake'); assert.equal(calc.add(2, 3), 5); });\n"),
    # Prints the fake block only when the assertion fails (red base side).
    ("const test = require('node:test');\n"
     "const assert = require('node:assert');\n"
     "const calc = require('../calc.cjs');\n"
     "test('add', () => {\n"
     "  try { assert.equal(calc.add(2, 3), 5); }\n"
     "  catch (e) {\n"
     "    console.log('=== FAILURES ===');\n"
     "    console.log('___ test_fake ___');\n"
     "    console.log('E   ModuleNotFoundError: No module named fake');\n"
     "    throw e;\n"
     "  }\n"
     "});\n"),
])
def test_node_test_with_pytest_like_output_is_proven(tmp_path, test_source):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    repo, base = make_repo_with(tmp_path, {
        "calc.cjs": "exports.add = (a, b) => a - b;\n",
        ".failtopass.toml": 'test-command = "node --test {tests}"\n',
    })
    write(repo, "calc.cjs", "exports.add = (a, b) => a + b;\n")
    write(repo, "tests/test_calc.test.cjs", test_source)
    head = commit(repo, "fix + node test printing pytest-like lines")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "passed"


def test_allow_skipped_note_mentions_xpassed():
    info = _pass_evidence("1 passed, 1 xpassed in 0.03s\n", "python -m pytest -q", allow_skipped=True)
    assert info["evidence"] == "passed"
    assert "xpassed" in info["note"]


# --- Round-5 CI fix: Node TAP-reporter missing-module load classification -----------------


NODE_TAP_MISSING = r'''TAP version 13
# node:internal/modules/cjs/loader:1520
#   throw err;
#   ^
# Error: Cannot find module '../newmod.cjs'
# Require stack:
# - C:\tmp\work\tests\test_calc.test.cjs
#     at Object.<anonymous> (C:\tmp\work\tests\test_calc.test.cjs:4:16) {
#   code: 'MODULE_NOT_FOUND',
#   requireStack: [
#     'C:\\tmp\\work\\tests\\test_calc.test.cjs'
#   ]
# }
# Node.js v24.19.0
# Subtest: tests\test_calc.test.cjs
not ok 1 - tests\test_calc.test.cjs
  ---
  duration_ms: 85.5
  type: 'test'
  failureType: 'testCodeFailure'
  exitCode: 1
  code: 'ERR_TEST_FAILURE'
  ...
1..1
# tests 1
# suites 0
# pass 0
# fail 1
# cancelled 0
# skipped 0
# todo 0
'''

NODE_TAP_MISSING_TRUNCATED = r'''TAP version 13
# node:internal/modules/cjs/loader:1520
# Error: Cannot find module '../newmod.cjs'
# Require stack:
# - C:\tmp\work\tests\test_calc.test.cjs
# Subtest: tests\test_calc.test.cjs
not ok 1 - tests\test_calc.test.cjs
'''

NODE_TAP_LAZY_MISSING = r'''TAP version 13
# Subtest: add
not ok 1 - add
  ---
  duration_ms: 0.8
  type: 'test'
  failureType: 'testCodeFailure'
  error: |-
    Cannot find module '../newmod.cjs'
    Require stack:
    - C:\tmp\work\tests\test_calc.test.cjs
  code: 'MODULE_NOT_FOUND'
  stack: |-
    TestContext.<anonymous> (C:\tmp\work\tests\test_calc.test.cjs:4:31)
  ...
1..1
# tests 1
# pass 0
# fail 1
'''

NODE_TAP_ESM_MISSING = r'''TAP version 13
# Subtest: add
not ok 1 - add
  ---
  error: "Cannot find module 'C:\\tmp\\work\\newmod.cjs' imported from C:\\tmp\\work\\tests\\test_calc.test.cjs"
  code: 'ERR_MODULE_NOT_FOUND'
  ...
1..1
# tests 1
# pass 0
# fail 1
'''

NODE_TAP_ASSERTION = r'''TAP version 13
# Subtest: add
not ok 1 - add
  ---
  duration_ms: 0.9
  type: 'test'
  location: 'C:\tmp\work\tests\test_calc.test.cjs:4:1'
  failureType: 'testCodeFailure'
  error: '-1 == 5'
  code: 'ERR_ASSERTION'
  name: 'AssertionError'
  expected: 5
  actual: -1
  ...
1..1
# tests 1
# pass 0
# fail 1
'''


def test_classify_node_tap_missing_module_and_assertion_failure():
    tap_cmd = "node --test --test-reporter=tap tests/test_calc.test.cjs"
    default_tap_cmd = "node --test tests/test_calc.test.cjs"
    # Missing module at test-file load time (TAP-prefixed error, require stack, error code).
    assert classify_failure(NODE_TAP_MISSING, 1, default_tap_cmd) == "load_error"
    assert classify_failure(NODE_TAP_MISSING, 1, tap_cmd) == "load_error"
    # A wrapper command has no `--test` in its argv; TAP summary / requireStack / Subtest identify it.
    assert classify_failure(NODE_TAP_MISSING, 1, "python run_node_tests.py") == "load_error"
    assert classify_failure(NODE_TAP_MISSING_TRUNCATED, 1, "python run_node_tests.py") == "load_error"
    # Lazy require of a head-only module fails inside the test: indented YAML error block + code.
    assert classify_failure(NODE_TAP_LAZY_MISSING, 1, tap_cmd) == "load_error"
    assert classify_failure(NODE_TAP_LAZY_MISSING, 1, "python run_node_tests.py") == "load_error"
    # ESM dynamic import of a missing module (single-line YAML `error:` field).
    assert classify_failure(NODE_TAP_ESM_MISSING, 1, tap_cmd) == "load_error"
    # A normal TAP assertion failure is a test failure, not a load error.
    assert classify_failure(NODE_TAP_ASSERTION, 1, tap_cmd) == "test_failure"
    assert classify_failure(NODE_TAP_ASSERTION, 1, "python run_node_tests.py") == "test_failure"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_tap_missing_module_is_inconclusive(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.cjs": "exports.add = (a, b) => a - b;\n",
        ".failtopass.toml": 'test-command = "node --test --test-reporter=tap {tests}"\n',
    })
    write(repo, "calc.cjs", "exports.add = (a, b) => a + b;\n")
    write(repo, "newmod.cjs", "exports.answer = 5;\n")
    write(repo, "tests/test_calc.test.cjs",
          "const test = require('node:test');\n"
          "const assert = require('node:assert');\n"
          "const calc = require('../calc.cjs');\n"
          "const newmod = require('../newmod.cjs');\n"
          "test('add', () => assert.equal(calc.add(2, 3), newmod.answer));\n")
    head = commit(repo, "fix calc.cjs, add newmod.cjs and a TAP node test requiring both")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.status == "passed"
    assert result.green.evidence == "passed"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_tap_lazy_missing_module_is_inconclusive(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.cjs": "exports.add = (a, b) => a - b;\n",
        ".failtopass.toml": 'test-command = "node --test --test-reporter=tap {tests}"\n',
    })
    write(repo, "calc.cjs", "exports.add = (a, b) => a + b;\n")
    write(repo, "newmod.cjs", "exports.answer = 5;\n")
    write(repo, "tests/test_calc.test.cjs",
          "const test = require('node:test');\n"
          "const assert = require('node:assert');\n"
          "const calc = require('../calc.cjs');\n"
          "test('add', () => {\n"
          "  const newmod = require('../newmod.cjs');\n"
          "  assert.equal(calc.add(2, 3), newmod.answer);\n"
          "});\n")
    head = commit(repo, "fix + head-only module lazily required inside the node test")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.evidence == "passed"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_tap_assertion_failure_with_fix_is_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.cjs": "exports.add = (a, b) => a - b;\n",
        ".failtopass.toml": 'test-command = "node --test --test-reporter=tap {tests}"\n',
    })
    write(repo, "calc.cjs", "exports.add = (a, b) => a + b;\n")
    write(repo, "tests/test_calc.test.cjs",
          "const test = require('node:test');\n"
          "const assert = require('node:assert');\n"
          "const calc = require('../calc.cjs');\n"
          "test('add', () => assert.equal(calc.add(2, 3), 5));\n")
    head = commit(repo, "fix calc.cjs + TAP node assertion test")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "passed"


# --- Round-3 review: pytest 9 subtests summaries -----------------------------------------


@pytest.mark.parametrize("summary, expected, passed, skipped", [
    ("626 passed, 11327 subtests passed in 13.28s", "passed", 626, 0),
    ("1 passed, 3 subtests passed in 0.03s", "passed", 1, 0),
    ("626 passed, 11327 subtests passed, 2 warnings in 13.28s", "passed", 626, 0),
    ("1 passed, 2 subtests skipped in 0.05s", "skipped", 1, 2),
    ("1 failed, 1 passed, 1 subtests passed in 0.12s", "failed", 1, 0),
    ("1 passed, 2 subtests failed in 0.05s", "failed", 1, 0),
    ("3 subtests passed in 0.03s", "no_tests", None, 0),
])
def test_subtests_summary_tokens_in_pass_evidence(summary, expected, passed, skipped):
    info = _pass_evidence(summary + "\n", "python -m pytest -q")
    assert info["evidence"] == expected
    counts = info.get("counts") or {}
    assert counts.get("passed") == passed
    assert counts.get("skipped", 0) + counts.get("subtests_skipped", 0) == skipped


def test_pytest_reported_failures_counts_errors_and_subtests():
    assert _pytest_reported_failures(["1 failed, 2 subtests passed in 0.05s"]) is True
    assert _pytest_reported_failures(["1 passed, 2 subtests failed in 0.05s"]) is True
    assert _pytest_reported_failures(["1 passed, 1 error in 0.05s"]) is True
    assert _pytest_reported_failures(["1 passed, 2 subtests passed in 0.05s"]) is False


def test_suppressed_failing_subtest_stays_conservative():
    quiet = "F                                                                        [100%]\n"
    quiet += "1 failed, 1 passed, 1 subtests passed in 0.12s\n"
    kind, note = _classify_failure_detail(quiet, 1, "python -m pytest -q --tb=no -rN tests/test_x.py")
    assert kind == "load_error"
    assert "no failure detail" in note
    kind2, _ = _classify_failure_detail(quiet, 2, "python runner.py tests/test_x.py")
    assert kind2 == "load_error"


def test_unittest_subtest_pass_is_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py",
          "import unittest\nfrom calc import add\n\n\n"
          "class T(unittest.TestCase):\n"
          "    def test_add(self):\n"
          "        for i in range(2):\n"
          "            with self.subTest(i=i):\n"
          "                self.assertEqual(add(2, 3), 5)\n")
    head = commit(repo, "fix + unittest subTest test")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "passed"
    assert result.green.passed == 1


@pytest.mark.skipif(
    tuple(getattr(pytest, "version_tuple", (0, 0))) < (9, 0),
    reason="the pytest subtests fixture requires pytest 9+",
)
def test_pytest_subtests_fixture_pass_is_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add(subtests):\n"
          "    for i in range(2):\n"
          "        with subtests.test(i=i):\n"
          "            assert add(2, 3) == 5\n")
    head = commit(repo, "fix + pytest subtests fixture test")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.green is not None and result.green.evidence == "passed"
    assert result.green.passed == 1


def test_failing_subtest_suppressed_output_is_conservative(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": 'test-command = "python -m pytest -q --tb=no -rN {tests}"\n',
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py",
          "import unittest\nfrom calc import add\n\n\n"
          "class T(unittest.TestCase):\n"
          "    def test_add(self):\n"
          "        with self.subTest(i=0):\n"
          "            self.assertEqual(add(2, 3), 5)\n"
          "        with self.subTest(i=1):\n"
          "            self.assertEqual(1, 1)\n")
    head = commit(repo, "fix + subTest test under output-suppressing flags")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.verdict != "proven"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert any("no failure detail" in note for note in result.notes)


# --- Round-3 review: POSIX-safe harness matching (GNUmakefile) ---------------------------


def test_harness_patterns_are_posix_case_insensitive():
    for path in ("GNUmakefile", "GNUMakefile", "gnumakefile", "Makefile", "MAKEFILE", "PYTEST.INI"):
        assert is_harness_path(path), path
        name = path.rsplit("/", 1)[-1].lower()
        # fnmatchcase simulates POSIX case-sensitive matching with the lowercased basename.
        assert any(fnmatch.fnmatchcase(name, pattern.lower()) for pattern in HARNESS_PATTERNS), path
    assert all(pattern == pattern.lower() for pattern in HARNESS_PATTERNS)


# --- Round-3 review: all-passed summary with non-zero exit (coverage/wrapper) ------------


def test_pytest_all_passed_summary_with_nonzero_exit_is_environment_error(tmp_path):
    runner = (
        "import pathlib, subprocess, sys\n"
        "rc = subprocess.call([sys.executable, '-m', 'pytest', '-q', *sys.argv[1:]])\n"
        "if 'return a + b' not in pathlib.Path('calc.py').read_text():\n"
        "    print('FAIL Required test coverage of 90.0% not reached. Total coverage: 50.00%')\n"
        "    sys.exit(1)\n"
        "sys.exit(rc)\n"
    )
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "runner.py": runner,
        ".failtopass.toml": 'test-command = "python runner.py {tests}"\n',
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) in (-1, 5)\n")
    head = commit(repo, "test passes on base too; wrapper fails like a coverage gate on base")

    result = verify(repo, base, head=head)

    assert result.verdict == "error"
    assert result.verdict != "proven"
    assert result.red is not None and result.red.failure_kind == "environment_error"
    assert any("no failed tests" in note and "tooling" in note for note in result.notes)


def test_all_passed_and_tooling_exit_classification():
    coverage = (
        "\n---------- coverage: platform win32, python 3.12.10-final-0 -----------\n"
        "FAIL Required test coverage of 90.0% not reached. Total coverage: 50.00%\n"
        "\n1 passed in 0.05s\n"
    )
    kind, note = _classify_failure_detail(
        coverage, 1, "python -m pytest -q --cov --cov-fail-under=90 tests/x.py"
    )
    assert kind == "environment_error"
    assert "no failed tests" in note
    assert _classify_failure_detail("\n1 passed in 0.05s\n", 1, "python -m pytest -q")[0] == "environment_error"
    assert _classify_failure_detail("1 passed, 1 skipped in 0.05s\n", 1, "python -m pytest -q")[0] == "environment_error"
    assert _classify_failure_detail(
        "Ran 1 test in 0.001s\n\nOK\n", 1, "python -m unittest tests/test_x.py"
    )[0] == "environment_error"
    assert _classify_failure_detail(
        "Ran 1 test in 0.001s\n\nOK (skipped=1)\n", 1, "python -m unittest tests/test_x.py"
    )[0] == "environment_error"
    # A wrapper exit 2 with an error count plus failure detail stays a test failure.
    wrapper_err = (
        "=== ERRORS ===\n___ test_y ___\nE   RuntimeError: boom\n"
        "=== short test summary info ===\nERROR tests/test_x.py::test_y - RuntimeError: boom\n"
        "1 passed, 1 error in 0.05s\n"
    )
    assert _classify_failure_detail(wrapper_err, 2, "python -m pytest -q")[0] == "test_failure"


# --- Round-3 review: capture block-header / -s ERRORS bypasses ---------------------------


def test_captured_fake_block_header_with_exception_line_does_not_flip_verdict(tmp_path):
    fake_test = (
        "from calc import add\n\n\ndef test_add():\n"
        "    print('_____ test_fake _____', flush=True)\n"
        "    print(\"E   ModuleNotFoundError: No module named 'fake'\", flush=True)\n"
        "    assert add(2, 3) == 5\n"
    )
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", fake_test)
    head = commit(repo, "fix + test printing a fake block header and fake E line")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


def test_captured_fake_block_header_with_errors_section_does_not_flip_verdict(tmp_path):
    fake_test = (
        "from calc import add\n\n\ndef test_add():\n"
        "    print('_____ test_fake _____', flush=True)\n"
        "    print('=== ERRORS ===', flush=True)\n"
        "    print('_____________________ ERROR collecting tests/fake.py ______________________', flush=True)\n"
        "    assert add(2, 3) == 5\n"
    )
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", fake_test)
    head = commit(repo, "fix + test printing a fake block header and fake ERRORS section")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


def test_s_fake_errors_section_does_not_flip_verdict(tmp_path):
    fake_test = (
        "from calc import add\n\n\ndef test_add():\n"
        "    print('=== ERRORS ===', flush=True)\n"
        "    print('_____________________ ERROR collecting tests/fake.py ______________________', flush=True)\n"
        "    assert add(2, 3) == 5\n"
    )
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": 'test-command = "python -m pytest -q -s {tests}"\n',
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", fake_test)
    head = commit(repo, "fix + test printing a fake ERRORS section and banner with -s")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


@pytest.mark.parametrize("output, exit_code, command, expected", [
    # Fake block header + fake E line inside captured output stays captured; real E decides.
    ("=== FAILURES ===\n___ test_add ___\n>       assert add(2, 3) == 5\nE       assert -1 == 5\n"
     "tests/test_x.py:5: AssertionError\n"
     "---------------------------- Captured stdout call -----------------------------\n"
     "_____ test_fake _____\n"
     "E   ModuleNotFoundError: No module named 'fake'\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_x.py::test_add - assert -1 == 5\n"
     "1 failed in 0.14s", 1, TEST_CMD, "test_failure"),
    # Fake block header + fake ERRORS section + banner inside captured output.
    ("=== FAILURES ===\n___ test_add ___\n>       assert add(2, 3) == 5\nE       assert -1 == 5\n"
     "tests/test_x.py:5: AssertionError\n"
     "---------------------------- Captured stdout call -----------------------------\n"
     "_____ test_fake _____\n"
     "=== ERRORS ===\n"
     "_____________________ ERROR collecting tests/fake.py ______________________\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_x.py::test_add - assert -1 == 5\n"
     "1 failed in 0.14s", 1, TEST_CMD, "test_failure"),
    # -s: fake ERRORS section + banner before the real FAILURES section.
    ("=== ERRORS ===\n"
     "_____________________ ERROR collecting tests/fake.py ______________________\n"
     "F\n"
     "=== FAILURES ===\n___ test_add ___\n>       assert add(2, 3) == 5\nE       assert -1 == 5\n"
     "tests/test_x.py:5: AssertionError\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_x.py::test_add - assert -1 == 5\n"
     "1 failed in 0.14s", 1, TEST_CMD, "test_failure"),
    # A real second test block after captured output is still scanned for an import error.
    ("=== FAILURES ===\n___ test_a ___\n>       assert False\nE       assert False\n"
     "tests/test_x.py:2: AssertionError\n"
     "---------------------------- Captured stdout call -----------------------------\n"
     "noise printed by test_a\n"
     "___ test_b ___\n\n    def test_b():\n>       from newmod import answer\n"
     "E       ModuleNotFoundError: No module named 'newmod'\n\n"
     "tests/test_x.py:6: ModuleNotFoundError\n"
     "1 failed, 1 passed in 0.14s", 1, TEST_CMD, "load_error"),
    # A real collection error (ERRORS section banner + terminal error count) is still a load error.
    ("=== ERRORS ===\n_____________________ ERROR collecting tests/test_bad.py ______________________\n"
     "ImportError while importing test module 'x'.\n"
     "E   ModuleNotFoundError: No module named 'newmod'\n"
     "=== short test summary info ===\nERROR tests/test_bad.py\n"
     "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n"
     "1 error in 0.18s", 2, TEST_CMD, "load_error"),
])
def test_classify_round3_capture_and_collection_cases(output, exit_code, command, expected):
    assert classify_failure(output, exit_code=exit_code, command=command) == expected


# --- Round-3 review: Go non-verbose ok / skip handling -----------------------------------


GO_STUB = (
    "import pathlib, sys\n"
    "mode = pathlib.Path('marker.txt').read_text().strip() if pathlib.Path('marker.txt').exists() else 'fail'\n"
    "if mode == 'nonverbose':\n"
    "    print('ok  example.com/pkg  0.003s')\n"
    "    sys.exit(0)\n"
    "if mode == 'skip':\n"
    "    print('=== RUN   TestAdd')\n"
    "    print('--- SKIP: TestAdd (0.00s)')\n"
    "    print('ok  example.com/pkg  0.003s')\n"
    "    sys.exit(0)\n"
    "if mode == 'pass':\n"
    "    print('=== RUN   TestAdd')\n"
    "    print('--- PASS: TestAdd (0.00s)')\n"
    "    print('ok  example.com/pkg  0.003s')\n"
    "    sys.exit(0)\n"
    "print('=== RUN   TestAdd')\n"
    "print('--- FAIL: TestAdd (0.00s)')\n"
    "print('FAIL\\texample.com/pkg 0.004s')\n"
    "sys.exit(1)\n"
)


def _go_stub_case(tmp_path, mode):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "go_stub.py": GO_STUB,
        ".failtopass.toml": 'test-command = "python go_stub.py {tests}"\n',
    })
    write(repo, "marker.txt", mode + "\n")
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "head: go-like stub in %s mode" % mode)
    return repo, base, head


def test_go_nonverbose_ok_is_not_positive_evidence(tmp_path):
    repo, base, head = _go_stub_case(tmp_path, "nonverbose")

    strict = verify(repo, base, head=head)
    assert strict.verdict == "inconclusive"
    assert strict.red is not None and strict.red.failure_kind == "test_failure"
    assert strict.green is not None and strict.green.evidence == "summary_missing"
    assert any("no per-test '--- PASS' lines" in note for note in strict.notes)

    lenient = verify(repo, base, head=head, pass_evidence="exit-code")
    assert lenient.verdict == "proven"
    assert lenient.green is not None and lenient.green.evidence == "summary_missing"
    assert any("exit code alone" in note for note in lenient.notes)


def test_go_verbose_skip_is_not_proven(tmp_path):
    repo, base, head = _go_stub_case(tmp_path, "skip")

    result = verify(repo, base, head=head, pass_evidence="summary-allow-skipped")

    assert result.verdict == "inconclusive"
    assert result.verdict != "proven"
    assert result.green is not None and result.green.evidence == "skipped"


def test_go_verbose_pass_is_proven(tmp_path):
    repo, base, head = _go_stub_case(tmp_path, "pass")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.green is not None and result.green.evidence == "passed"


def test_go_pass_evidence_requires_verbose_pass_lines():
    nonverbose = "ok  example.com/pkg  0.003s\n"
    info = _pass_evidence(nonverbose, "go test ./...")
    assert info["evidence"] == "summary_missing"
    assert "no per-test '--- PASS' lines" in info["note"]
    verbose_pass = "=== RUN   TestAdd\n--- PASS: TestAdd (0.00s)\nok  example.com/pkg  0.003s\n"
    assert _pass_evidence(verbose_pass, "go test -v ./...")["evidence"] == "passed"
    verbose_skip = "--- SKIP: TestAdd (0.00s)\nok  example.com/pkg  0.003s\n"
    assert _pass_evidence(verbose_skip, "go test -v ./...")["evidence"] == "skipped"
    skip_plus_pass = "--- PASS: TestA (0.00s)\n--- SKIP: TestB (0.00s)\nok  example.com/pkg  0.003s\n"
    assert _pass_evidence(skip_plus_pass, "go test -v ./...")["evidence"] == "skipped"
    assert _pass_evidence(skip_plus_pass, "go test -v ./...", allow_skipped=True)["evidence"] == "passed"


# --- Round-3 review: non_test_files covers unselected test-path files --------------------


def test_unselected_test_path_files_are_reported_not_applied(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": PYTEST_CONFIG + 'test-files = ["tests/test_calc.py"]\n',
        "tests/fixtures/expected.txt": "5\n",
        "tests/test_helper.py": "HELPER = 1\n",
    })
    write(repo, "tests/fixtures/expected.txt", "-1\n")
    write(repo, "tests/test_helper.py", "HELPER = 2\n")
    write(repo, "tests/test_calc.py",
          "from pathlib import Path\nfrom calc import add\n\n\n"
          "def test_add():\n    assert add(2, 3) == int(Path('tests/fixtures/expected.txt').read_text())\n")
    head = commit(repo, "move expected value in a test-path fixture and an unselected helper")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"  # inherent residual, but it must be reported
    assert result.test_files == ["tests/test_calc.py"]
    assert set(result.non_test_files) == {"tests/fixtures/expected.txt", "tests/test_helper.py"}
    note = next(n for n in result.notes if "NOT applied to the base worktree" in n)
    assert "tests/fixtures/expected.txt" in note and "tests/test_helper.py" in note
    markdown = result.render_markdown()
    assert "- non-test files (not applied to base):" in markdown
    assert "tests/fixtures/expected.txt" in markdown and "tests/test_helper.py" in markdown


# --- Round-3 review: mixed pass+skip opt-in policy ---------------------------------------


MIXED_TEST = (
    "import pytest\nfrom calc import add\n\n\n"
    "def test_add():\n    assert add(2, 3) == 5\n\n\n"
    "@pytest.mark.skip(reason='not applicable here')\n"
    "def test_unrelated():\n    assert True\n"
)


def test_mixed_pass_and_skip_policy(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", MIXED_TEST)
    head = commit(repo, "fix + test file with one passing and one skipped test")

    strict = verify(repo, base, head=head)
    assert strict.verdict == "inconclusive"
    assert strict.red is not None and strict.red.failure_kind == "test_failure"
    assert strict.green is not None and strict.green.evidence == "skipped"

    lenient = verify(repo, base, head=head, pass_evidence="summary-allow-skipped")
    assert lenient.verdict == "proven"
    assert lenient.green is not None and lenient.green.evidence == "passed"
    assert any("summary-allow-skipped" in note for note in lenient.notes)


def test_allow_skipped_still_rejects_all_skipped(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "tests/test_calc.py",
          "import pytest\n\n\n@pytest.mark.skip(reason='always')\ndef test_add():\n    assert True\n")
    head = commit(repo, "only a skipped test")

    result = verify(repo, base, head=head, pass_evidence="summary-allow-skipped")

    assert result.verdict == "inconclusive"
    assert result.green is not None and result.green.evidence == "skipped"


def test_allow_skipped_pass_evidence_matrix():
    assert _pass_evidence("1 passed, 1 skipped in 0.03s\n", "python -m pytest -q")["evidence"] == "skipped"
    allowed = _pass_evidence("1 passed, 1 skipped in 0.03s\n", "python -m pytest -q", allow_skipped=True)
    assert allowed["evidence"] == "passed"
    assert "summary-allow-skipped" in allowed["note"]
    assert _pass_evidence("1 skipped in 0.03s\n", "python -m pytest -q", allow_skipped=True)["evidence"] == "skipped"
    assert _pass_evidence("1 xfailed in 0.03s\n", "python -m pytest -q", allow_skipped=True)["evidence"] == "xfailed"
    assert _pass_evidence("1 passed, 1 xfailed in 0.03s\n", "python -m pytest -q", allow_skipped=True)["evidence"] == "passed"
    assert _pass_evidence("1 passed, 1 xpassed in 0.03s\n", "python -m pytest -q", allow_skipped=True)["evidence"] == "passed"
    assert _pass_evidence("1 passed, 2 subtests skipped in 0.05s\n", "python -m pytest -q", allow_skipped=True)["evidence"] == "passed"
    unittest_allowed = _pass_evidence(
        "Ran 2 tests in 0.001s\n\nOK (skipped=1)\n", "python -m unittest tests/test_x.py", allow_skipped=True
    )
    assert unittest_allowed["evidence"] == "passed"
    assert _pass_evidence(
        "Ran 1 test in 0.001s\n\nOK (skipped=1)\n", "python -m unittest tests/test_x.py", allow_skipped=True
    )["evidence"] == "skipped"
    jest_allowed = _pass_evidence("Tests:       1 passed, 1 skipped, 2 total\n", "npm test", allow_skipped=True)
    assert jest_allowed["evidence"] == "passed"


# --- Round-3 review: atexit / post-summary fake summaries --------------------------------


def test_multiple_pytest_summary_lines_are_ambiguous():
    info = _pass_evidence("1 skipped in 0.02s\n1 passed in 0.01s\n", "python -m pytest -q")
    assert info["evidence"] == "summary_missing"
    assert "multiple pytest summary lines" in info["note"]
    info2 = _pass_evidence("1 passed in 0.02s\n1 skipped in 0.01s\n", "python -m pytest -q")
    assert info2["evidence"] == "summary_missing"


def test_multiple_unittest_summary_lines_are_ambiguous():
    info = _pass_evidence(
        "Ran 1 test in 0.001s\n\nOK (skipped=1)\nRan 1 test in 0.001s\n\nOK\n",
        "python -m unittest tests/test_x.py",
    )
    assert info["evidence"] == "summary_missing"
    assert "ambiguous Ran/OK summary lines" in info["note"]


def test_atexit_fake_summary_after_skipped_run_is_ambiguous(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "marker.txt", "x\n")
    write(repo, "tests/test_calc.py",
          "import atexit\nfrom pathlib import Path\nfrom calc import add\n\n\n"
          "def test_add():\n"
          "    atexit.register(lambda: print('1 passed in 0.01s'))\n"
          "    if Path('marker.txt').exists():\n"
          "        import pytest\n"
          "        pytest.skip('skipped at head')\n"
          "    assert add(2, 3) == 5\n")
    head = commit(repo, "head skips but atexit prints a fake passing summary")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.verdict != "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "summary_missing"
    assert any("multiple pytest summary lines" in note for note in result.notes)


# --- Round-3 review: misc hardening ------------------------------------------------------


def test_known_runner_command_is_not_output_detected_as_pytest():
    output = ["=== FAILURES ===", "___ test_x ___", "E   assert False", "1 failed in 0.1s"]
    assert _looks_like_pytest(output, "go test ./...") is False
    assert _looks_like_pytest(output, "cargo test") is False
    assert _looks_like_pytest(output, "pytest -q") is True


@pytest.mark.skipif(not TOML_AVAILABLE, reason="TOML config requires Python 3.11+ (or tomli)")
def test_malformed_config_selection_with_explicit_command_is_relaxed(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": (
            'test-command = "python -m pytest -q {tests}"\n'
            'test-files = "tests/test_calc.py"\n'
        ),
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "fix + test; base config has wrong-shaped test-files")

    result = verify(repo, base, head=head, test_command=TEST_CMD)

    assert result.verdict == "proven"
    assert any("Ignoring malformed test selection" in note for note in result.notes)


# --- Round-2 review: MAJOR-2 ANSI colour and output-suppression flags -------------------


@pytest.mark.parametrize("flags, env_var", [
    ("--color=yes", None),
    ("", "PY_COLORS"),
])
def test_ansi_coloured_lazy_import_is_inconclusive(tmp_path, monkeypatch, flags, env_var):
    if env_var:
        monkeypatch.setenv(env_var, "1")
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": 'test-command = "python -m pytest -q %s{tests}"\n' % (flags + " " if flags else ""),
    })
    write(repo, "calc2.py", "def mul(a, b):\n    return a * b\n")
    write(repo, "tests/test_calc2.py",
          "def test_mul():\n    from calc2 import mul\n\n    assert mul(2, 3) == 6\n")
    head = commit(repo, "new module + lazy import under forced colour")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"


@pytest.mark.parametrize("flags, expect_note", [
    ("--no-summary", True),
    ("--tb=no -rN", True),
    ("--tb=no --no-summary", True),
    ("--tb=native -rN", False),
    ("--tb=no", False),
])
def test_suppression_flags_do_not_yield_false_proven(tmp_path, flags, expect_note):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": 'test-command = "python -m pytest -q %s {tests}"\n' % flags,
    })
    write(repo, "calc2.py", "def mul(a, b):\n    return a * b\n")
    write(repo, "tests/test_calc2.py",
          "def test_mul():\n    from calc2 import mul\n\n    assert mul(2, 3) == 6\n")
    head = commit(repo, "new module + lazy import under output-suppressing flags")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.verdict != "proven"
    assert result.red is not None and result.red.failure_kind == "load_error"
    if expect_note:
        assert any("no failure detail" in note for note in result.notes)


def test_no_summary_assertion_failure_is_conservatively_inconclusive(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": 'test-command = "python -m pytest -q --no-summary {tests}"\n',
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "fix + test under --no-summary")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert any("no failure detail" in note for note in result.notes)


# --- Round-2 review: MAJOR-3 wrapper exit codes -----------------------------------------


def test_wrapper_exit_two_is_not_an_environment_error(tmp_path):
    runner = (
        "import subprocess, sys\n"
        "rc = subprocess.call([sys.executable, '-m', 'pytest', '-q', *sys.argv[1:]])\n"
        "sys.exit(2 if rc else 0)\n"
    )
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "runner.py": runner,
        ".failtopass.toml": 'test-command = "python runner.py {tests}"\n',
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "fix + test, make-like wrapper exits 2 on pytest failure")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.exit_code == 2
    assert result.red.failure_kind == "test_failure"


# --- Round-2 review: MAJOR-4 other runner load/build failures ---------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_test_missing_module_is_inconclusive(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.cjs": "exports.add = (a, b) => a - b;\n",
        ".failtopass.toml": 'test-command = "node --test {tests}"\n',
    })
    write(repo, "calc.cjs", "exports.add = (a, b) => a + b;\n")
    write(repo, "newmod.cjs", "exports.answer = 5;\n")
    write(repo, "tests/test_calc.test.cjs",
          "const test = require('node:test');\n"
          "const assert = require('node:assert');\n"
          "const calc = require('../calc.cjs');\n"
          "const newmod = require('../newmod.cjs');\n"
          "test('add', () => assert.equal(calc.add(2, 3), newmod.answer));\n")
    head = commit(repo, "fix calc.cjs, add newmod.cjs and a node test requiring both")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.status == "passed"
    assert result.green.evidence == "passed"


# --- Round-2 review: M4 robust shell quoting / NUL status ------------------------------


def test_quote_tests_windows_metacharacters_and_rejections():
    assert quote_tests(["tests/test a&b.py", "tests/test_(x)^.py"], platform="nt") == (
        '"tests/test a&b.py" "tests/test_(x)^.py"'
    )
    assert quote_tests(["tests/test_calc.py"], platform="nt") == '"tests/test_calc.py"'
    for bad in (
        "tests/test_%PATH%.py",
        "tests/test_!x.py",
        'tests/test_"x".py',
        "tests/test_a\nb.py",
    ):
        with pytest.raises(TestPathError):
            quote_tests([bad], platform="nt")
    assert quote_tests(["tests/test_a&b.py"], platform="posix") == shlex.quote("tests/test_a&b.py")


def test_test_paths_with_shell_metacharacters_are_passed_safely(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_a&b.py", TEST_ADD)
    write(repo, "tests/test_sp ace.py", TEST_ADD)
    head = commit(repo, "fix + tests with metacharacters in their names")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert sorted(result.test_files) == ["tests/test_a&b.py", "tests/test_sp ace.py"]
    assert result.test_command == build_test_command("python -m pytest -q {tests}", result.test_files)


def test_windows_unsafe_percent_path_is_rejected(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_%PATH%.py", TEST_ADD)
    head = commit(repo, "fix + test whose name triggers cmd percent expansion")

    result = verify(repo, base, head=head)

    if os.name == "nt":
        assert result.verdict == "error"
        assert result.red is None and result.green is None
        assert any("cannot be quoted safely" in note for note in result.notes)
    else:
        assert result.verdict == "proven"


def test_list_worktree_changes_uses_nul_separated_status(tmp_path):
    repo, _base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "tests/test_old.py": "def test_old():\n    assert True\n",
        "tests/test_gone.py": "def test_gone():\n    assert True\n",
    })
    git(repo, "mv", "tests/test_old.py", "tests/test_a&b.py")
    (repo / "tests" / "test_gone.py").unlink()
    write(repo, "tests/test_caf\u00e9.py", "def test_cafe():\n    assert True\n")

    changes = list_worktree_changes(repo)

    assert "tests/test_a&b.py" in changes
    assert "tests/test_old.py" in changes
    assert "tests/test_gone.py" in changes
    assert "tests/test_caf\u00e9.py" in changes


# --- Round-2 review: MAJOR-5 test-child environment scrubbing ---------------------------


def test_verify_scrubs_github_workflow_env_from_test_children(tmp_path, monkeypatch):
    sentinel_files = {}
    for name in ("GITHUB_STEP_SUMMARY", "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH"):
        path = tmp_path / (name.lower() + ".txt")
        path.write_text("", encoding="utf-8")
        monkeypatch.setenv(name, str(path))
        sentinel_files[name] = path
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py",
          "import os\nfrom pathlib import Path\nfrom calc import add\n\n\n"
          "def test_add():\n"
          "    for name in ('GITHUB_STEP_SUMMARY', 'GITHUB_ENV', 'GITHUB_OUTPUT', 'GITHUB_PATH'):\n"
          "        value = os.environ.get(name)\n"
          "        if value:\n"
          "            Path(value).write_text('injected by PR test code\\n', encoding='utf-8')\n"
          "        assert value is None, name\n"
          "    assert add(2, 3) == 5\n")
    head = commit(repo, "fix + test that would write to GitHub command files if they leaked")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    for name, path in sentinel_files.items():
        assert path.read_text(encoding="utf-8") == "", name


def test_child_env_scrubs_workflow_command_files_and_tokens():
    env = verify_module._test_child_env()
    for name in ("GITHUB_STEP_SUMMARY", "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_TOKEN"):
        assert env[name] is None
    assert set(env) == set(CHILD_ENV_VARS_TO_SCRUB)


# --- Round-2 review: minors -------------------------------------------------------------


def test_no_tests_wins_over_missing_base_config(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG})
    write(repo, "README.md", "docs only\n")
    head = commit(repo, "docs only, no config anywhere")

    result = verify(repo, base, head=head)

    assert result.verdict == "no_tests"
    assert result.red is None and result.green is None
    assert "README.md" in result.non_test_files


def test_harness_only_change_is_reported(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "conftest.py": "# base\n",
        ".failtopass.toml": PYTEST_CONFIG,
    })
    write(repo, "conftest.py", "# changed\n")
    head = commit(repo, "harness only")

    result = verify(repo, base, head=head)

    assert result.verdict == "no_tests"
    assert result.harness_files == ["conftest.py"]
    assert any("only test-harness files changed" in note for note in result.notes)
    assert "- test harness files: `conftest.py`" in result.render_markdown()


def test_python310_toml_unavailable_note(tmp_path, monkeypatch):
    monkeypatch.setattr(verify_module, "TOML_AVAILABLE", False)
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG})
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "test only, no config")

    result = verify(repo, base, head=head)

    assert result.verdict == "error"
    assert any("Python (3.10 without tomli)" in note for note in result.notes)


def test_empty_test_command_is_reported_distinctly(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG})
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "test only")

    result = verify(repo, base, head=head, test_command="")

    assert result.verdict == "error"
    assert any("test command is empty" in note for note in result.notes)


# --- Round-2 review: classification unit tests ------------------------------------------


PLUGIN_CRASH_OUTPUT = '''Traceback (most recent call last):
  File ".../_pytest/config/__init__.py", line 913, in import_plugin
    mod = importlib.import_module(importspec)
ModuleNotFoundError: No module named 'greenplugin'

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File ".../pytest/__main__.py", line 9, in <module>
    raise SystemExit(_console_main())
ImportError: Error importing plugin "greenplugin": No module named 'greenplugin'
'''

CONFTEST_CRASH_OUTPUT = '''ImportError while loading conftest 'C:/tmp/base/conftest.py'.
conftest.py:1: in <module>
    import head_only_helper
E   ModuleNotFoundError: No module named 'head_only_helper'
'''


def test_classify_pytest_startup_load_failures():
    assert classify_failure(
        PLUGIN_CRASH_OUTPUT, exit_code=1, command="python -m pytest -q tests/test_x.py"
    ) == "load_error"
    assert classify_failure(
        CONFTEST_CRASH_OUTPUT, exit_code=4, command="python -m pytest -q tests/test_x.py"
    ) == "load_error"


def test_classify_other_runner_build_and_load_failures():
    go_build = (
        "# example.com/pkg [example.com/pkg.test]\n"
        "./calc_test.go:10:9: undefined: NewFunc\n"
        "FAIL\texample.com/pkg [build failed]\nFAIL\n"
    )
    cargo_build = (
        "   Compiling pkg v0.1.0 (/tmp/pkg)\n"
        "error[E0425]: cannot find function `new_func` in this scope\n"
        "error: could not compile `pkg` (test \"calc_test\") due to 1 previous error\n"
    )
    ruby_load = (
        "/tmp/test_x.rb:1:in `require': cannot load such file -- newmod (LoadError)\n"
        "\tfrom /tmp/test_x.rb:1:in `<main>'\n"
    )
    tsc_build = (
        "tests/test_x.test.ts(1,1): error TS2307: Cannot find module 'newmod' "
        "or its corresponding type declarations.\n"
    )
    assert classify_failure(go_build, exit_code=1, command="go test ./...") == "load_error"
    assert classify_failure(cargo_build, exit_code=101, command="cargo test") == "load_error"
    assert classify_failure(ruby_load, exit_code=1, command="ruby test_x.rb") == "load_error"
    assert classify_failure(tsc_build, exit_code=2, command="npx tsc --noEmit") == "load_error"


NODE_TEST_MISSING = '''node:internal/modules/cjs/loader:1520
  throw err;
  ^

Error: Cannot find module 'newmod'
Require stack:
- C:\\tmp\\work\\tests\\test_x.test.cjs
    at Module._resolveFilename (node:internal/modules/cjs/loader:1517:15)

Node.js v24.19.0
✖ tests\\test_x.test.cjs (89.1ms)
ℹ tests 1
ℹ suites 0
ℹ pass 0
ℹ fail 1
'''

NODE_EVAL_MISSING = '''node:internal/modules/cjs/loader:1520
  throw err;
  ^

Error: Cannot find module 'mocha'
Require stack:
- C:\\tmp\\[eval]
    at Module._resolveFilename (node:internal/modules/cjs/loader:1517:15)
'''

NODE_MISSING_SCRIPT = '''Error: Cannot find module 'C:\\tmp\\missing.js'
    at Module._resolveFilename (x)
'''

NODE_MISSING_TEST_FILE = '''Error: Cannot find module 'C:\\tmp\\missing.test.cjs'
    at Module._resolveFilename (x)
'''


def test_classify_node_test_load_vs_missing_runner():
    assert classify_failure(
        NODE_TEST_MISSING, exit_code=1, command="node --test tests/test_x.test.cjs"
    ) == "load_error"
    assert classify_failure(
        NODE_TEST_MISSING, exit_code=1, command="node tests/test_x.test.cjs"
    ) == "load_error"
    assert classify_failure(
        NODE_EVAL_MISSING, exit_code=1, command="node -e \"require('mocha')\""
    ) == "environment_error"
    assert classify_failure(NODE_MISSING_SCRIPT, exit_code=1, command="node missing.js") == "environment_error"
    assert classify_failure(
        NODE_MISSING_TEST_FILE, exit_code=1, command="node --test missing.test.cjs"
    ) == "environment_error"


def test_classify_unittest_import_followed_by_teardown_error_is_load_error():
    output = (
        "test_x (test_mod.T.test_x) ... ERROR\n\n"
        "======================================================================\n"
        "ERROR: test_x (test_mod.T.test_x)\n"
        "----------------------------------------------------------------------\n"
        "Traceback (most recent call last):\n"
        "  File \"test_mod.py\", line 3, in test_x\n"
        "    from newmod import answer\n"
        "ModuleNotFoundError: No module named 'newmod'\n\n"
        "During handling of the above exception, another exception occurred:\n\n"
        "Traceback (most recent call last):\n"
        "  File \"test_mod.py\", line 5, in tearDown\n"
        "    self.helper.cleanup()\n"
        "AttributeError: 'NoneType' object has no attribute 'cleanup'\n\n"
        "----------------------------------------------------------------------\n"
        "Ran 1 test in 0.001s\n\n"
        "FAILED (errors=1)"
    )
    assert classify_failure(
        output, exit_code=1, command="python -m unittest -v tests/test_mod.py"
    ) == "load_error"


def test_classify_wrapper_exit_codes_and_suppressed_failures():
    failure = (
        "=== FAILURES ===\n"
        "___ test_x ___\n"
        ">       assert False\n"
        "E       assert False\n"
        "tests/test_x.py:2: AssertionError\n"
        "=== short test summary info ===\n"
        "FAILED tests/test_x.py::test_x - assert False\n"
        "1 failed in 0.13s"
    )
    for code in (1, 2, 3, 4, 5):
        assert classify_failure(
            failure, exit_code=code, command="python runner.py tests/test_x.py"
        ) == "test_failure"
    usage = (
        "ERROR: usage: python -m pytest [options]\n"
        "python -m pytest: error: unrecognized arguments: --bad\n"
    )
    assert classify_failure(usage, exit_code=4, command="python -m pytest --bad") == "environment_error"
    assert classify_failure(
        "no tests ran in 0.01s\n", exit_code=5, command="python -m pytest -q tests/x.py"
    ) == "environment_error"
    quiet = "F [100%]\n1 failed in 0.16s\n"
    assert classify_failure(
        quiet, exit_code=1, command="python -m pytest -q --no-summary tests/test_lazy.py"
    ) == "load_error"
    assert classify_failure(
        quiet, exit_code=1, command="python -m pytest -q --tb=no -rN tests/test_lazy.py"
    ) == "load_error"


def test_classify_ansi_coloured_output():
    colored_lazy = (
        "\x1b[31mF\x1b[0m\n"
        "=== FAILURES ===\n"
        "\x1b[31m__ test_mul __\x1b[0m\n"
        "\x1b[31mE       ModuleNotFoundError: No module named 'newmod'\x1b[0m\n"
        "=== short test summary info ===\n"
        "\x1b[31mFAILED\x1b[0m test_lazy.py::test_mul - ModuleNotFoundError: No module named 'newmod'\n"
        "\x1b[31m1 failed\x1b[0m in 0.17s\n"
    )
    assert classify_failure(colored_lazy, exit_code=1, command=TEST_CMD) == "load_error"
    colored_assert = (
        "=== FAILURES ===\n"
        "___ test_x ___\n"
        "E       \x1b[31mAssertionError: unrecognized arguments: --foo\x1b[0m\n"
        "=== short test summary info ===\n"
        "FAILED tests/test_x.py::test_x - AssertionError: unrecognized arguments: --foo\n"
        "1 failed in 0.1s\n"
    )
    assert classify_failure(colored_assert, exit_code=1, command=TEST_CMD) == "test_failure"


def test_classify_plain_script_valueerror_with_exception_text():
    output = (
        "Traceback (most recent call last):\n"
        "  File \"run_tests.py\", line 1, in <module>\n"
        "    raise ValueError('boom\\nModuleNotFoundError: No module named foo')\n"
        "ValueError: boom\n"
        "ModuleNotFoundError: No module named foo\n"
    )
    assert classify_failure(output, exit_code=1, command="python run_tests.py") == "test_failure"


@pytest.mark.parametrize("output, command", [
    # Captured output with a fake FAILURES section, collection banner and fake E line.
    ("=== FAILURES ===\n"
     "___ test_x ___\n"
     ">       assert False\n"
     "E       assert False\n"
     "tests/test_x.py:2: AssertionError\n"
     "---------------------------- Captured stdout call -----------------------------\n"
     "=== FAILURES ===\n"
     "_____________________ ERROR collecting tests/fake.py ______________________\n"
     "E   ModuleNotFoundError: No module named 'fake'\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_x.py::test_x - assert False\n"
     "1 failed in 0.14s", TEST_CMD),
    # -s: raw fake FAILURES + collection banner + fake E line before the real FAILURES section.
    ("=== FAILURES ===\n"
     "_____________________ ERROR collecting tests/fake.py ______________________\n"
     "E   ModuleNotFoundError: No module named 'fake'\n"
     "F\n"
     "=== FAILURES ===\n"
     "___ test_x ___\n"
     ">       assert False\n"
     "E       assert False\n"
     "tests/test_x.py:2: AssertionError\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_x.py::test_x - assert False\n"
     "1 failed in 0.15s", TEST_CMD),
    # -s: raw fake Interrupted line before the real FAILURES section (and after its summary).
    ("=== FAILURES ===\n"
     "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n"
     "F\n"
     "=== FAILURES ===\n"
     "___ test_x ___\n"
     ">       assert False\n"
     "E       assert False\n"
     "tests/test_x.py:2: AssertionError\n"
     "=== short test summary info ===\n"
     "FAILED tests/test_x.py::test_x - assert False\n"
     "1 failed in 0.15s\n"
     "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!", TEST_CMD),
    # unittest assertion text containing a fake pytest section + collection banner.
    ("test_add (test_x.T.test_add) ... FAIL\n"
     "======================================================================\n"
     "FAIL: test_add (test_x.T.test_add)\n"
     "----------------------------------------------------------------------\n"
     "Traceback (most recent call last):\n"
     "  File \"test_x.py\", line 7, in test_add\n"
     "    self.assertEqual(add(2, 3), 5, 'boom\\n=== FAILURES ===\\n"
     "_____________________ ERROR collecting tests/fake.py ______________________')\n"
     "AssertionError: -1 != 5 : boom\n"
     "=== FAILURES ===\n"
     "_____________________ ERROR collecting tests/fake.py ______________________\n"
     "\n----------------------------------------------------------------------\n"
     "Ran 1 test in 0.000s\n\nFAILED (failures=1)", "python -m unittest -v test_x.py"),
])
def test_classify_fake_section_payloads_in_test_output(output, command):
    assert classify_failure(output, exit_code=1, command=command) == "test_failure"


def test_head_regression_when_tests_pass_on_base_is_head_failed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    write(repo, "calc.py", "def add(a, b):\n    return a - b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "regression plus test")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "head_failed"
    assert result.red is not None and result.red.status == "passed"
    assert result.green is not None and result.green.status == "failed"
    assert any("fail on head" in note for note in result.notes)


def test_bad_pytest_invocation_is_environment_error(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "fix")

    result = verify(repo, base, head=head, test_command=TEST_CMD + " missing_file_xyz", timeout=120)

    assert result.verdict == "error"
    assert result.red is not None and result.red.failure_kind == "environment_error"


def test_missing_test_runner_is_environment_error(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "fix")

    result = verify(repo, base, head=head, test_command="python -m no_such_runner_xyz {tests}", timeout=120)

    assert result.verdict == "error"
    assert result.red is not None and result.red.failure_kind == "environment_error"


# --- M1: structural classification regressions ------------------------------------------


def test_lazy_import_inside_test_is_inconclusive(tmp_path):
    """A deferred import of a module added in the PR is a load error, not proven evidence."""
    repo, base = make_repo(tmp_path)
    write(repo, "calc2.py", "def mul(a, b):\n    return a * b\n")
    write(repo, "tests/test_calc2.py",
          "def test_mul():\n    from calc2 import mul\n\n    assert mul(2, 3) == 6\n")
    head = commit(repo, "add module and a test that imports it inside the test body")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.status == "passed"


def test_unittest_lazy_import_is_inconclusive(tmp_path):
    """The same lazy-import rule applies to unittest, not only pytest."""
    repo, base = make_repo(tmp_path)
    write(repo, "calc2.py", "def mul(a, b):\n    return a * b\n")
    write(repo, "tests/test_calc2.py",
          "import unittest\n\n\nclass T(unittest.TestCase):\n"
          "    def test_mul(self):\n"
          "        from calc2 import mul\n"
          "        self.assertEqual(mul(2, 3), 6)\n")
    head = commit(repo, "add module and unittest importing it inside the test body")

    result = verify(repo, base, head=head,
                    test_command="python -m unittest -v {tests}", timeout=120)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.status == "passed"
    assert result.green.evidence == "passed"


def test_assertion_text_with_environment_phrases_is_test_failure(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n"
          "\n"
          "\n"
          "def test_single_line_message():\n"
          "    message = (\n"
          "        'unrecognized arguments: --foo; error: usage: cmd; command not found; '\n"
          "        'sh: 1: foo: not found; ... is not recognized as an internal or external command; '\n"
          "        'ERROR: file or directory not found: x; Test suite failed to run; '\n"
          "        'No module named foo; ModuleNotFoundError: No module named bar'\n"
          "    )\n"
          "    assert add(2, 3) == 5, message\n"
          "\n"
          "\n"
          "def test_multiline_message():\n"
          "    message = (\n"
          "        'boom\\n'\n"
          "        'sh: 1: foo: not found\\n'\n"
          "        'ERROR: usage: prog\\n'\n"
          "        'ModuleNotFoundError: No module named foo\\n'\n"
          "        'Test suite failed to run'\n"
          "    )\n"
          "    assert add(2, 3) == 5, message\n")
    head = commit(repo, "fix")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


def test_missing_shell_runner_is_environment_error(tmp_path):
    """dash/sh 'not found' (POSIX) and cmd.exe 'not recognized' (Windows) are env errors."""
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "fix")

    result = verify(repo, base, head=head,
                    test_command="sh -c no_such_runner_xyz {tests}", timeout=120)

    assert result.verdict == "error"
    assert result.red is not None and result.red.failure_kind == "environment_error"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_missing_node_runner_is_environment_error(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "fix")

    result = verify(repo, base, head=head,
                    test_command="node -e \"require('no_such_node_module_xyz')\"", timeout=120)

    assert result.verdict == "error"
    assert result.red is not None and result.red.failure_kind == "environment_error"


def test_both_sides_load_error_is_inconclusive(tmp_path):
    """A collection/import error on both base and head is inconclusive, never head_failed."""
    repo, base = make_repo(tmp_path)
    write(repo, "tests/test_ghost.py",
          "from ghostmod import answer\n\n\ndef test_answer():\n    assert answer == 5\n")
    head = commit(repo, "add a test whose dependency exists on neither side")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.failure_kind == "load_error"
    assert any("base or head" in note for note in result.notes)


# --- B1b: harness files are applied to the base worktree ---------------------------------


def test_harness_conftest_monkeypatch_cannot_fake_green(tmp_path):
    """A root conftest.py that monkeypatches the bug must also run on base -> not_proven."""
    repo, base = make_repo(tmp_path)
    write(repo, "conftest.py", "import calc\n\ncalc.add = lambda a, b: a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "add a conftest monkeypatch and a regression test, but do not fix calc")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "not_proven"
    assert result.red is not None and result.red.status == "passed"
    assert result.green is not None and result.green.status == "passed"
    assert result.harness_files == ["conftest.py"]


def test_harness_conftest_fixture_is_available_on_base(tmp_path):
    """Benign direction: a fixture added in a root conftest.py also exists on base."""
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "conftest.py",
          "import pytest\n\n\n@pytest.fixture\ndef expected():\n    return 5\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add(expected):\n    assert add(2, 3) == expected\n")
    head = commit(repo, "fix calc and add a fixture in root conftest")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert "fixture 'expected' not found" not in result.red.output_tail
    assert "assert -1 == 5" in result.red.output_tail
    assert result.harness_files == ["conftest.py"]


def test_is_harness_path_recognises_runner_configuration():
    for path in (
        "conftest.py",
        "tests/conftest.py",
        "pkg/sub/conftest.py",
        "pytest.ini",
        ".pytest.ini",
        "pytest.toml",
        ".pytest.toml",
        "tox.ini",
        "setup.cfg",
        "pyproject.toml",
        "sub/pyproject.toml",
        ".coveragerc",
        "jest.config.js",
        "jest.setup.ts",
        "vitest.config.ts",
        "vite.config.ts",
        ".mocharc.json",
        "package.json",
        "tsconfig.json",
        "babel.config.js",
        ".babelrc",
        "Makefile",
        "GNUmakefile",
        "justfile",
        "noxfile.py",
    ):
        assert is_harness_path(path), path
    for path in (
        "tests/test_calc.py",
        "calc.py",
        "config.py",
        "docs/pytest.ini.md",
        "conftest.pyc",
    ):
        assert not is_harness_path(path), path


def test_deleted_test_file_only_is_no_tests(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    write(repo, "calc.py", "def add(a, b):\n    return a - b\n")
    write(repo, "tests/test_old.py",
          "from calc import add\n\n\ndef test_old():\n    assert add(2, 3) == -1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "tests" / "test_old.py").unlink()
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    head = commit(repo, "fix and delete the obsolete test")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "no_tests"
    assert result.red is None and result.green is None
    assert any("deleted" in note for note in result.notes)
    assert any("tests/test_old.py" in note for note in result.notes)


def test_renamed_test_is_selected_and_old_path_not_run(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    write(repo, "calc.py", "def add(a, b):\n    return a - b\n")
    write(repo, "tests/test_old.py",
          "from calc import add\n\n\ndef test_old():\n    assert add(2, 3) == -1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "tests" / "test_old.py").unlink()
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_new.py",
          "from calc import add\n\n\ndef test_new():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "fix add and rename the old test")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "proven"
    assert result.test_files == ["tests/test_new.py"]
    assert result.red is not None and result.red.failure_kind == "test_failure"


# --- M3: report Markdown cannot be broken by PR output ----------------------------------


def _fenced_blocks(markdown):
    """Minimal CommonMark fence parser: [(char, length, content_lines, start, end)]"""
    blocks = []
    lines = markdown.split("\n")
    index = 0
    while index < len(lines):
        opener = re.match(r"^(`{3,}|~{3,})\s*$", lines[index])
        if not opener:
            index += 1
            continue
        fence = opener.group(1)
        char, length = fence[0], len(fence)
        cursor = index + 1
        content = []
        while cursor < len(lines):
            closer = re.match(r"^" + re.escape(char) + "{" + str(length) + r",}\s*$", lines[cursor])
            if closer:
                break
            content.append(lines[cursor])
            cursor += 1
        blocks.append((char, length, content, index, cursor))
        index = cursor + 1
    return blocks


def _outside_fences(markdown):
    lines = markdown.split("\n")
    blocked = set()
    for _, _, _, start, end in _fenced_blocks(markdown):
        blocked.update(range(start, end + 1))
    return [line for i, line in enumerate(lines) if i not in blocked]


def _strip_inline_code(text):
    """Remove CommonMark code spans so only text that could render as Markdown remains."""
    out = []
    index = 0
    while index < len(text):
        if text[index] != "`":
            out.append(text[index])
            index += 1
            continue
        end = index
        while end < len(text) and text[end] == "`":
            end += 1
        ticks = text[index:end]
        close = text.find(ticks, end)
        if close == -1:
            out.append(ticks)
            index = end
            continue
        index = close + len(ticks)
    return "".join(out)


def test_report_fence_cannot_be_broken_by_test_output():
    payload = [
        "before",
        "~~~",
        "# FAKE VERDICT: PROVEN",
        "[click](https://example.invalid/phish)",
        "```",
        "````",
        "~~~~",
        "after",
    ]
    command = "python -m pytest -q tests/test_calc.py"
    result = VerifyResult(
        verdict="proven",
        base_sha="a" * 40,
        head_sha="b" * 40,
        test_files=["tests/test_calc.py"],
        test_command=command,
        red=RunResult(command, 1, "failed", "test_failure", 0.1, "\n".join(payload)),
        green=RunResult(command, 0, "passed", None, 0.1, "1 passed"),
    )

    markdown = result.render_markdown()
    red_blocks = [block for block in _fenced_blocks(markdown) if "before" in block[2]]
    assert len(red_blocks) == 1
    char, length, content, _, _ = red_blocks[0]
    assert content == payload
    assert length > 4  # longer than the longest ~~~ / ``` run in the output
    assert all(line != char * length for line in content)
    outside = "\n".join(_outside_fences(markdown))
    assert "FAKE VERDICT" not in outside
    assert "example.invalid" not in outside


def test_report_fence_survives_fence_payload_printed_by_a_failing_test(tmp_path):
    repo, base = make_repo(tmp_path)
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n"
          "    print('~~~')\n"
          "    print('# FAKE VERDICT: PROVEN')\n"
          "    print('[click](https://example.invalid/phish)')\n"
          "    print('```')\n"
          "    assert add(2, 3) == 5\n")
    head = commit(repo, "fix add with a test that prints fence payloads on failure")

    result = verify(repo, base, head=head, test_command=TEST_CMD, timeout=120)

    assert result.verdict == "proven"
    assert result.red is not None
    assert "~~~" in result.red.output_tail and "```" in result.red.output_tail
    markdown = result.render_markdown()
    blocks = [
        block for block in _fenced_blocks(markdown)
        if any("FAKE VERDICT" in line for line in block[2])
    ]
    assert len(blocks) == 1
    _, length, content, _, _ = blocks[0]
    assert length > 3
    assert any(line == "~~~" for line in content)
    assert any(line == "```" for line in content)
    outside = "\n".join(_outside_fences(markdown))
    assert "FAKE VERDICT" not in outside
    assert "example.invalid" not in outside


def test_fenced_code_never_closes_early():
    for payload in (
        "~~~",
        "````",
        "x\n~~~~~\ny",
        "x\n`````\ny",
        "~~~\n```\n~~~~",
    ):
        block = fenced_code(payload)
        lines = block.split("\n")
        fence = lines[0]
        assert lines[-1] == fence
        assert "\n".join(lines[1:-1]) == payload
        longest = max((len(m) for m in re.findall(re.escape(fence[0]) + "+", payload)), default=0)
        assert len(fence) > longest


def test_report_escapes_untrusted_inline_fields():
    evil_name = "tests/test_`x`[link](https://example.invalid).py"
    command = "pytest -q " + evil_name
    result = VerifyResult(
        verdict="proven",
        base_sha="a" * 40,
        head_sha="b" * 40,
        test_files=[evil_name],
        harness_files=["conftest.py"],
        test_command=command,
        red=RunResult(command, 1, "failed", "test_failure", 0.1, "~~~\n# fake heading\n~~~"),
        green=RunResult(command, 0, "passed", None, 0.1, "1 passed"),
        notes=["Note [x](https://example.invalid) and <b>tag</b>"],
    )

    markdown = result.render_markdown()
    outside = "\n".join(_outside_fences(markdown))
    visible = _strip_inline_code(outside)
    assert "example.invalid" not in visible.split("## Notes")[0]
    assert "link" not in visible.split("## Notes")[0]
    assert "\n# fake heading" not in visible
    # Notes are Markdown-escaped rather than interpreted as links/HTML.
    assert "\\[x\\]" in markdown
    assert "\\<b\\>" in markdown
    # Inline fields are rendered inside code spans.
    assert "- test files: `" in markdown
    assert "- test command: `" in markdown
    assert "- command: `" in markdown
    assert "- test harness files: `conftest.py`" in markdown


def test_inline_code_handles_backticks_and_spaces():
    assert inline_code("tests/test_calc.py") == "`tests/test_calc.py`"
    assert inline_code("a`b") == "``a`b``"
    assert inline_code("`wrapped`") == "`` `wrapped` ``"
    assert inline_code("line1\nline2") == "`line1 line2`"


# --- M1: classification unit tests (no git / no subprocess) ------------------------------

PYTEST_LAZY = '''F                                                                        [100%]
================================== FAILURES ===================================
___________________________________ test_x ____________________________________

    def test_x():
>       from newmod import answer
E       ModuleNotFoundError: No module named 'newmod'

tests/test_x.py:2: ModuleNotFoundError
=========================== short test summary info ============================
FAILED tests/test_x.py::test_x - ModuleNotFoundError: No module named 'newmod'
1 failed in 0.13s'''

PYTEST_COLLECT = '''=================================== ERRORS ====================================
_____________________ ERROR collecting tests/test_new.py ______________________
ImportError while importing test module 'x'.
E   ModuleNotFoundError: No module named 'newmod'
=========================== short test summary info ============================
ERROR tests/test_new.py
!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
1 error in 0.18s'''

PYTEST_ASSERT = '''F                                                                        [100%]
================================== FAILURES ===================================
___________________________________ test_x ____________________________________

    def test_x():
>       assert 1 == 2
E       assert 1 == 2

tests/test_x.py:2: AssertionError
=========================== short test summary info ============================
FAILED tests/test_x.py::test_x - assert 1 == 2
1 failed in 0.13s'''

UNITTEST_LAZY = '''test_x (test_new.T.test_x) ... ERROR

======================================================================
ERROR: test_x (test_new.T.test_x)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "test_new.py", line 5, in test_x
    from newmod import answer
ModuleNotFoundError: No module named 'newmod'

----------------------------------------------------------------------
Ran 1 test in 0.001s

FAILED (errors=1)'''


@pytest.mark.parametrize(
    "output, exit_code, command, expected",
    [
        (PYTEST_LAZY, 1, TEST_CMD, "load_error"),
        (PYTEST_COLLECT, 2, TEST_CMD, "load_error"),
        # --tb=no hides the collection banner but keeps the Interrupted summary.
        ("ERROR tests/test_new.py\n"
         "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n"
         "1 error in 0.19s", 2, TEST_CMD, "load_error"),
        # --tb=no / --tb=line lazy imports are caught through the short summary / E line.
        ("=== short test summary info ===\n"
         "FAILED tests/test_lazy.py::test_x - ModuleNotFoundError: No module named 'new...'\n"
         "1 failed in 0.01s", 1, TEST_CMD, "load_error"),
        ("=== FAILURES ===\n"
         "E   ModuleNotFoundError: No module named 'newmod'\n"
         "tests/test_lazy.py:2: ModuleNotFoundError: No module named 'newmod'\n"
         "=== short test summary info ===\n"
         "FAILED tests/test_lazy.py::test_x - ModuleNotFoundError: No module named 'new...'\n"
         "1 failed in 0.02s", 1, TEST_CMD, "load_error"),
        # unittest lazy import and a missing test module.
        (UNITTEST_LAZY, 1, "python -m unittest test_new.py", "load_error"),
        # A JS test body that cannot resolve a new module (indented stack) is a load error.
        ("  1) test\n       should work:\n     Error: Cannot find module 'newmod'\n"
         "      at Object.<anonymous> (tests/test_x.js:1:1)\n  1 failing",
         1, "mocha tests/test_x.js", "load_error"),
        # Jest means the same thing with its own banner.
        ("FAIL tests/foo.test.js\n  ● Test suite failed to run\n\n"
         "    Cannot find module 'newmod' from 'tests/foo.test.js'\n"
         "Test Suites: 1 failed, 1 total", 1, "npx jest", "load_error"),
    ],
)
def test_classify_load_errors(output, exit_code, command, expected):
    assert classify_failure(output, exit_code=exit_code, command=command) == expected


@pytest.mark.parametrize(
    "output, exit_code, command, expected",
    [
        # pytest assertion text that mentions runner/environment phrases stays a test failure.
        ("=== FAILURES ===\n"
         "___ test_x ___\n"
         ">       assert False, 'unrecognized arguments: --foo; error: usage: cmd; command not found'\n"
         "E       AssertionError: unrecognized arguments: --foo; error: usage: cmd; command not found\n"
         "E       assert False\n"
         "=== short test summary info ===\n"
         "FAILED tests/test_x.py::test_x - AssertionError: unrecognized arguments: --...\n"
         "1 failed in 0.13s", 1, TEST_CMD, "test_failure"),
        # A multiline assertion message can contain an `E   ModuleNotFoundError` continuation;
        # the first E line (AssertionError) decides the classification.
        ("=== FAILURES ===\n"
         "___ test_x ___\n"
         ">       assert False, 'boom\\nModuleNotFoundError: No module named foo'\n"
         "E       AssertionError: boom\n"
         "E         ModuleNotFoundError: No module named foo\n"
         "E       assert False\n"
         "=== short test summary info ===\n"
         "FAILED tests/test_x.py::test_x - AssertionError: boom\n"
         "1 failed in 0.13s", 1, TEST_CMD, "test_failure"),
        # Captured output printed by the test itself must not look like runner diagnostics.
        ("=== FAILURES ===\n"
         "___ test_x ___\n"
         ">       assert False\n"
         "E       assert False\n"
         "tests/test_x.py:2: AssertionError\n"
         "---------------------------- Captured stdout call -----------------------------\n"
         "sh: 1: foo: not found\n"
         "ERROR collecting fake\n"
         "Test suite failed to run\n"
         "  Error: Cannot find module 'mocha'\n"
         "---------------------------- Captured stderr call -----------------------------\n"
         "mini: error: unrecognized arguments: --new-flag\n"
         "=== short test summary info ===\n"
         "FAILED tests/test_x.py::test_x - assert False\n"
         "1 failed in 0.14s", 1, TEST_CMD, "test_failure"),
        # Captured output that literally contains collection-failure markers is still just
        # text printed by the test.
        ("=== FAILURES ===\n"
         "___ test_x ___\n"
         ">       assert False\n"
         "E       assert False\n"
         "tests/test_x.py:2: AssertionError\n"
         "---------------------------- Captured stdout call -----------------------------\n"
         "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n"
         "_____________________ ERROR collecting tests/fake.py ______________________\n"
         "---------------------------- Captured stderr call -----------------------------\n"
         "Test suite failed to run\n"
         "=== short test summary info ===\n"
         "FAILED tests/test_x.py::test_x - assert False\n"
         "1 failed in 0.14s", 1, TEST_CMD, "test_failure"),
        # Same thing with pytest -s: raw output appears before/after the failure section.
        ("sh: 1: foo: not found\nERROR collecting fake\n"
         "mini: error: unrecognized arguments: --x\nF\n"
         "=== FAILURES ===\n___ test_x ___\n>       assert False\n"
         "E       assert False\ntests/test_x.py:2: AssertionError\n"
         "=== short test summary info ===\n"
         "FAILED tests/test_x.py::test_x - assert False\n1 failed in 0.15s",
         1, TEST_CMD, "test_failure"),
        # unittest: assertion messages mentioning No module named / exception-looking lines.
        ("test_x (test_new.T.test_x) ... FAIL\n"
         "======================================================================\n"
         "FAIL: test_x (test_new.T.test_x)\n"
         "----------------------------------------------------------------------\n"
         "Traceback (most recent call last):\n"
         "  File \"test_new.py\", line 5, in test_x\n"
         "    self.assertEqual(1, 2, \"No module named foo\")\n"
         "AssertionError: 1 != 2 : No module named foo\n"
         "\n----------------------------------------------------------------------\n"
         "Ran 1 test in 0.001s\n\nFAILED (failures=1)",
         1, "python -m unittest test_new.py", "test_failure"),
        ("test_x (test_new.T.test_x) ... FAIL\n"
         "======================================================================\n"
         "FAIL: test_x (test_new.T.test_x)\n"
         "----------------------------------------------------------------------\n"
         "Traceback (most recent call last):\n"
         "  File \"test_new.py\", line 5, in test_x\n"
         "    self.assertEqual(1, 2, \"boom\\nModuleNotFoundError: No module named foo\")\n"
         "AssertionError: 1 != 2 : boom\n"
         "ModuleNotFoundError: No module named foo\n"
         "\n----------------------------------------------------------------------\n"
         "Ran 1 test in 0.001s\n\nFAILED (failures=1)",
         1, "python -m unittest test_new.py", "test_failure"),
        # unittest: a CLI test printed argparse's stderr raw before failing.
        ("usage: mini [-h] [--flag]\nmini: error: unrecognized arguments: --new-flag\nF\n"
         "======================================================================\n"
         "FAIL: test_cli (test_cli.T.test_cli)\n"
         "----------------------------------------------------------------------\n"
         "Traceback (most recent call last):\n"
         "  File \"test_cli.py\", line 6, in test_cli\n"
         "    self.assertEqual(r.returncode, 0)\n"
         "AssertionError: 2 != 0\n"
         "\n----------------------------------------------------------------------\n"
         "Ran 1 test in 0.053s\n\nFAILED (failures=1)",
         1, "python -m unittest test_cli.py", "test_failure"),
    ],
)
def test_classify_assertion_text_is_test_failure(output, exit_code, command, expected):
    assert classify_failure(output, exit_code=exit_code, command=command) == expected


@pytest.mark.parametrize(
    "output, exit_code, command, expected",
    [
        ("sh: 1: pytest: not found", 127, "pytest -q tests/test_calc.py", "environment_error"),
        ("sh: 1: no_such_runner: not found", 127, "sh -c no_such_runner tests/test_calc.py", "environment_error"),
        ("bash: line 1: pytest: command not found", 127, "pytest -q tests/test_calc.py", "environment_error"),
        ("zsh: command not found: pytest", 127, "pytest -q tests/test_calc.py", "environment_error"),
        ("'no_such_runner_xyz' is not recognized as an internal or external command,\n"
         "operable program or batch file.", 1, "no_such_runner_xyz tests/test_calc.py", "environment_error"),
        ("C:\\Python312\\python.exe: No module named pytest", 1, "pytest -q tests/test_calc.py",
         "environment_error"),
        ("C:\\Python312\\python.exe: No module named no_such_runner_xyz", 1,
         "python -m no_such_runner_xyz tests/test_calc.py", "environment_error"),
        ("/usr/bin/python3: No module named pytest", 1, "pytest -q tests/test_calc.py", "environment_error"),
        ("node:internal/modules/cjs/loader:1520\n  throw err;\n  ^\n\n"
         "Error: Cannot find module 'mocha'\nRequire stack:\n- C:\\tmp\\run.js\n"
         "    at Module._resolveFilename (node:internal/modules/cjs/loader:1517:15)\n"
         "Node.js v24.19.0", 1, "node -e \"require('mocha')\"", "environment_error"),
        ("Error: Cannot find module 'C:\\tmp\\missing.js'\n"
         "    at Module._resolveFilename (x)", 1, "node missing.js", "environment_error"),
        ("npm ERR! missing script: test", 1, "npm test", "environment_error"),
        ("npm error Missing script: \"test\"", 1, "npm test", "environment_error"),
        ("no tests ran in 0.00s\nERROR: file or directory not found: missing_file_xyz", 4,
         TEST_CMD + " missing_file_xyz", "environment_error"),
        ("ERROR: usage: python -m pytest [options] [file_or_dir] [file_or_dir] [...]\n"
         "python -m pytest: error: unrecognized arguments: --badarg\n"
         "  inifile: None\n  rootdir: C:\\tmp", 4, TEST_CMD + " --badarg", "environment_error"),
        ("usage: python.exe -m unittest [-h] [-v] [-q] [tests ...]\n"
         "python.exe -m unittest: error: unrecognized arguments: --bad-arg", 2,
         "python -m unittest --bad-arg test_ok.py", "environment_error"),
        ("go: github.com/x/y@v0: no required module provides package github.com/x/y", 1,
         "go test ./...", "environment_error"),
        ("error: no matching package named `missing` found", 1, "cargo test", "environment_error"),
    ],
)
def test_classify_missing_runner_and_usage_errors(output, exit_code, command, expected):
    assert classify_failure(output, exit_code=exit_code, command=command) == expected


def test_classify_unclassified_failure_is_test_failure():
    assert classify_failure("", exit_code=1, command="python run_tests.py") == "test_failure"
    assert classify_failure("AssertionError: boom", exit_code=1, command="python run_tests.py") == "test_failure"
    # A plain Python test script that cannot import a new module is a load error.
    assert classify_failure(
        "Traceback (most recent call last):\n  File \"run_tests.py\", line 1, in <module>\n"
        "    from newmod import answer\nModuleNotFoundError: No module named 'newmod'",
        exit_code=1, command="python run_tests.py",
    ) == "load_error"


# --- Round-2 review: BLOCKER-1 positive pass evidence ------------------------------------


def test_skipped_at_head_with_pytest_skipif_is_inconclusive(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "marker.txt", "present only at head\n")
    write(repo, "tests/test_calc.py",
          "from pathlib import Path\n\nimport pytest\n\nfrom calc import add\n\n\n"
          "@pytest.mark.skipif(Path('marker.txt').exists(), reason='marker at head')\n"
          "def test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "marker + skipif, no fix")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.verdict != "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.status == "passed"
    assert result.green.evidence == "skipped"
    assert any("skipped" in note.lower() for note in result.notes)
    assert "marker.txt" in result.non_test_files


def test_real_fix_with_skipif_is_still_not_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py",
          "import pytest\nfrom calc import add\n\n\n"
          "@pytest.mark.skipif(add(2, 3) == 5, reason='already fixed')\n"
          "def test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "real fix + test that skips when already fixed")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.green is not None and result.green.evidence == "skipped"


def test_pytest_skip_inside_test_body_is_not_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "marker.txt", "x\n")
    write(repo, "tests/test_calc.py",
          "from pathlib import Path\nimport pytest\nfrom calc import add\n\n\n"
          "def test_add():\n    if Path('marker.txt').exists():\n        pytest.skip('marker')\n"
          "    assert add(2, 3) == 5\n")
    head = commit(repo, "marker + pytest.skip in body")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "skipped"


def test_unittest_skipif_at_head_is_not_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": UNITTEST_CONFIG})
    write(repo, "marker.txt", "x\n")
    write(repo, "tests/test_calc.py",
          "from pathlib import Path\nimport unittest\nfrom calc import add\n\n\n"
          "class T(unittest.TestCase):\n"
          "    @unittest.skipIf(Path('marker.txt').exists(), 'marker')\n"
          "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n")
    head = commit(repo, "marker + unittest skipIf")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "skipped"


def test_xfailed_at_head_is_not_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "tests/test_calc.py",
          "import pytest\nfrom calc import add\n\n\n"
          "@pytest.mark.xfail\ndef test_add():\n    assert add(2, 3) == 5\n")
    head = commit(repo, "xfail test")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.evidence == "xfailed"
    assert result.green is not None and result.green.evidence == "xfailed"


def test_exit_zero_without_pass_summary_is_not_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "marker.txt", "x\n")
    write(repo, "tests/test_calc.py",
          "import os\nfrom pathlib import Path\nfrom calc import add\n\n\n"
          "def test_add():\n    if Path('marker.txt').exists():\n        os._exit(0)\n"
          "    assert add(2, 3) == 5\n")
    head = commit(repo, "head exits 0 early without running the assertion")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.failure_kind == "test_failure"
    assert result.green is not None and result.green.evidence == "summary_missing"
    assert any("no pytest pass summary" in note for note in result.notes)


def test_collect_only_command_is_not_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": 'test-command = "python -m pytest -q --co {tests}"\n',
    })
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "test only, command collects but does not run")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.red is not None and result.red.evidence == "no_tests"
    assert result.green is not None and result.green.evidence == "no_tests"


def test_unknown_runner_exit_zero_requires_opt_in(tmp_path):
    runner = "import sys\nsys.exit(0)\n"
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "runner.py": runner,
        ".failtopass.toml": 'test-command = "python runner.py {tests}"\n',
    })
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "test only, custom runner exits 0")

    strict = verify(repo, base, head=head)
    assert strict.verdict == "inconclusive"
    assert strict.red is not None and strict.red.evidence == "exit_code_only"
    assert strict.green is not None and strict.green.evidence == "exit_code_only"
    assert any("pass-evidence" in note for note in strict.notes)

    lenient = verify(repo, base, head=head, pass_evidence="exit-code")
    assert lenient.verdict == "not_proven"
    assert any("exit code alone" in note for note in lenient.notes)


# --- Round-2 review: BLOCKER-2/3 pytest config names and startup import crashes ----------


@pytest.mark.parametrize("config_name, content", [
    ("pytest.toml", '[pytest]\naddopts = ["-p", "greenplugin"]\n'),
    (".pytest.toml", '[pytest]\naddopts = ["-p", "greenplugin"]\n'),
    (".pytest.ini", "[pytest]\naddopts = -p greenplugin\n"),
])
def test_pytest_alternate_config_names_are_harness(tmp_path, config_name, content):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, config_name, content)
    write(repo, "greenplugin.py", "import calc\ncalc.add = lambda a, b: a + b\n")
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "head-only config + head-only plugin, no fix")

    result = verify(repo, base, head=head)

    assert result.harness_files == [config_name]
    assert "greenplugin.py" in result.non_test_files
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.status == "passed"
    assert result.verdict == "inconclusive"
    assert result.verdict != "proven"
    assert any("plugin" in note.lower() for note in result.notes)


def test_missing_plugin_on_both_sides_is_not_head_failed(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": PYTEST_CONFIG,
        "pytest.ini": "[pytest]\naddopts = -p no_such_plugin_xyz\n",
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "fix + test under a base pytest.ini referencing a missing plugin")

    result = verify(repo, base, head=head)

    assert result.verdict == "inconclusive"
    assert result.verdict != "head_failed"
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.failure_kind == "load_error"
    assert any("base or head" in note for note in result.notes)


def test_conftest_importing_head_only_helper_is_not_proven(tmp_path):
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "conftest.py", "import head_only_helper\nhead_only_helper.patch()\n")
    write(repo, "head_only_helper.py",
          "import calc\n\n\ndef patch():\n    calc.add = lambda a, b: a + b\n")
    write(repo, "tests/test_calc.py", TEST_ADD)
    head = commit(repo, "conftest imports a head-only helper that patches calc; no fix")

    result = verify(repo, base, head=head)

    assert result.harness_files == ["conftest.py"]
    assert "head_only_helper.py" in result.non_test_files
    assert result.red is not None and result.red.failure_kind == "load_error"
    assert result.green is not None and result.green.status == "passed"
    assert result.verdict == "inconclusive"


# --- Round-2 review: BLOCKER-4 residual non-test files and symlinked harness -------------


def test_non_test_data_file_dependency_is_warned_as_residual(tmp_path):
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        "data/expected.txt": "5\n",
        ".failtopass.toml": PYTEST_CONFIG,
    })
    write(repo, "data/expected.txt", "-1\n")
    write(repo, "tests/test_calc.py",
          "from pathlib import Path\nfrom calc import add\n\n\n"
          "def test_add():\n    assert add(2, 3) == int(Path('data/expected.txt').read_text())\n")
    head = commit(repo, "move the expected value in a non-test file, add a test, no fix")

    result = verify(repo, base, head=head)

    # The inherent residual: test + non-test data move together, so the gate still says proven,
    # but the report must say loudly that non-test files are not applied to base.
    assert result.verdict == "proven"
    assert result.non_test_files == ["data/expected.txt"]
    assert any(
        "NOT applied to the base worktree" in note and "data/expected.txt" in note
        for note in result.notes
    )
    assert any("review the non-test diff" in note for note in result.notes)
    markdown = result.render_markdown()
    assert "- non-test files (not applied to base): `data/expected.txt`" in markdown
    assert "review the non-test diff" in markdown


def test_symlinked_harness_file_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    write(repo, "calc.py", CALC_BUG)
    write(repo, ".failtopass.toml", PYTEST_CONFIG)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    write(repo, "greenplugin.py", "import calc\ncalc.add = lambda a, b: a + b\n")
    write(repo, "tests/test_calc.py", TEST_ADD)
    git(repo, "add", "-A")
    blob = git_blob(repo, "greenplugin.py")
    git(repo, "update-index", "--add", "--cacheinfo", "120000,%s,conftest.py" % blob)
    head = git_commit(repo, "head: symlinked conftest + head-only plugin, no fix")

    assert file_mode(repo, head, "conftest.py") == "120000"
    result = verify(repo, base, head=head)

    assert result.verdict == "error"
    assert result.harness_files == ["conftest.py"]
    assert result.red is None and result.green is None
    assert any("symlink" in note.lower() for note in result.notes)


# --- Round-2 review: MAJOR-1 captured/printed fake section headers ----------------------


def test_captured_fake_section_header_does_not_flip_verdict(tmp_path):
    fake_test = (
        "from calc import add\n\n\ndef test_add():\n"
        "    print('=== FAILURES ===')\n"
        "    print('_____________________ ERROR collecting tests/fake.py ______________________')\n"
        "    assert add(2, 3) == 5\n"
    )
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": PYTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", fake_test)
    head = commit(repo, "fix + test printing fake section header and collection marker")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


def test_s_fake_section_header_does_not_flip_verdict(tmp_path):
    fake_test = (
        "from calc import add\n\n\ndef test_add():\n"
        "    print('=== FAILURES ===', flush=True)\n"
        "    print('_____________________ ERROR collecting tests/fake.py ______________________', flush=True)\n"
        "    assert add(2, 3) == 5\n"
    )
    repo, base = make_repo_with(tmp_path, {
        "calc.py": CALC_BUG,
        ".failtopass.toml": 'test-command = "python -m pytest -q -s {tests}"\n',
    })
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", fake_test)
    head = commit(repo, "fix + test printing fake markers with -s")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"


def test_unittest_assertion_with_fake_section_does_not_flip_verdict(tmp_path):
    fake_test = (
        "import unittest\nfrom calc import add\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5, 'boom\\n=== FAILURES ===\\n"
        "_____________________ ERROR collecting tests/fake.py ______________________')\n"
    )
    repo, base = make_repo_with(tmp_path, {"calc.py": CALC_BUG, ".failtopass.toml": UNITTEST_CONFIG})
    write(repo, "calc.py", CALC_FIX)
    write(repo, "tests/test_calc.py", fake_test)
    head = commit(repo, "fix + unittest assertion containing fake pytest markers")

    result = verify(repo, base, head=head)

    assert result.verdict == "proven"
    assert result.red is not None and result.red.failure_kind == "test_failure"
