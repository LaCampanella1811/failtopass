from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from failtopass.gitops import remove_worktree
from failtopass.repro import reproduce

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}

ISSUE = {
    "title": "add() subtracts instead of adding",
    "body": "Calling add(2, 3) returns -1 but should return 5.",
    "html_url": "https://github.com/acme/calc/issues/1",
    "user": {"login": "tester"},
    "labels": [{"name": "bug"}],
}

TEST_CMD = "python -m pytest -q {tests}"

AGENT_SOURCE = """
import pathlib
import sys
prompt = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\\n\\n\\ndef test_issue():\\n    assert add(2, 3) == 5\\n",
    encoding="utf-8",
)
print("wrote a failing test for:", prompt.splitlines()[0])
"""

AGENT_NOOP = """
import sys
print("nothing to do")
"""

AGENT_FIXES_SOURCE = """
import pathlib
import sys
prompt = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
root = pathlib.Path.cwd()
(root / "calc.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\\n\\ndef test_issue():\\n    assert add(2, 3) == 5\\n",
    encoding="utf-8",
)
print("changed source and added a test")
"""


def git(repo, *args):
    import os

    env = os.environ.copy()
    env.update(GIT_ENV)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    return repo


def agent_cmd(tmp_path, source):
    script = tmp_path / "agent.py"
    script.write_text(source, encoding="utf-8")
    return '"%s" "%s" "{prompt_file}"' % (sys.executable, script)


def test_prepared_without_agent(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    try:
        assert result.verdict == "prepared"
        assert Path(result.prompt_path).is_file()
        assert Path(result.worktree).is_dir()
        prompt = Path(result.prompt_path).read_text(encoding="utf-8")
        assert "add() subtracts instead of adding" in prompt
        assert "probe" not in prompt.lower()
    finally:
        remove_worktree(repo, Path(result.worktree))
        shutil.rmtree(workdir, ignore_errors=True)


def test_reproduced_with_fake_agent(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "reproduced"
    assert result.agent is not None and result.agent.exit_code == 0
    assert result.test_files == ["tests/test_issue.py"]
    assert result.test is not None and result.test.status == "failed"
    assert result.test.failure_kind == "test_failure"


def test_no_changes_when_agent_does_nothing(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_NOOP),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "no_changes"
    assert result.changed_files == []


def test_rejects_non_test_changes(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_FIXES_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "non_test_changes"
    assert "calc.py" in result.changed_files
