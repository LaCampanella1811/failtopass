from __future__ import annotations

import os
import subprocess

import pytest

from failtopass.verify import verify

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
    assert result.test_files == ["tests/test_calc.py"]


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
