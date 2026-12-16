from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

import failtopass.repro as repro_module
from failtopass.cli import main
from failtopass.gitops import build_test_command, remove_worktree
from failtopass.repro import (
    AgentRun,
    ReproError,
    ReproResult,
    _fix_green_confirmed,
    prepare,
    reproduce,
)
from failtopass.verify import RunResult, escape_markdown_text, fenced_code, inline_code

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

ISSUE_OTHER = {
    "title": "multiply() returns the wrong sign",
    "body": "Calling mul(2, 3) returns -6 but should return 6.",
    "html_url": "https://github.com/acme/calc/issues/2",
    "user": {"login": "tester"},
    "labels": [{"name": "bug"}],
}

TEST_CMD = "python -m pytest -q {tests}"
STATE_FILENAME = ".failtopass-repro.json"

AGENT_SOURCE = r'''
import pathlib
import sys
prompt = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
print("wrote a failing test for:", prompt.splitlines()[0])
'''

AGENT_ASSERT_FALSE = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "def test_issue():\n    assert False\n",
    encoding="utf-8",
)
print("wrote a trivially failing test")
'''

AGENT_NOOP = r'''
import sys
print("nothing to do")
'''

AGENT_FIXES_SOURCE = r'''
import pathlib
import sys
prompt = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
root = pathlib.Path.cwd()
(root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
print("changed source and added a test")
'''

AGENT_MARKER = r'''
import pathlib
(pathlib.Path.cwd() / "agent-ran.txt").write_text("agent ran", encoding="utf-8")
print("agent ran")
'''

AGENT_FAIL_EXIT = r'''
import sys
print("agent failed on purpose")
print("more detail", file=sys.stderr)
sys.exit(3)
'''

AGENT_TIMEOUT = r'''
import pathlib
import time
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
print("agent starting", flush=True)
time.sleep(2.5)
'''

AGENT_CUSTOM_PATH = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "checks").mkdir(exist_ok=True)
(root / "checks" / "add_check.py").write_text(
    "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
print("wrote checks/add_check.py")
'''

AGENT_NONASCII = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_caf\u00e9.py").write_text(
    "from calc import add\n\n\ndef test_cafe():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
print("wrote a non-ascii test")
'''

AGENT_LOADS_MISSING = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from definitely_missing_module_xyz import thing\n\n\ndef test_issue():\n    assert thing\n",
    encoding="utf-8",
)
print("wrote a test with a missing import")
'''

AGENT_RENAME = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
subprocess.run(["git", "mv", "calc.py", "tests/moved_calc.py"], cwd=root, check=True)
print("moved calc.py")
'''

AGENT_COMMITS_TEST = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: add failing test"], cwd=root, check=True,
               capture_output=True)
print("committed a failing test")
'''

AGENT_COMMITS_TEST_WITH_PYTEST = r'''
import pathlib
import subprocess
import sys
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_issue.py"], cwd=root,
               capture_output=True)
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: add test and run it"], cwd=root, check=True,
               capture_output=True)
print("committed a test after running pytest")
'''

AGENT_COMMITS_SOURCE_ONLY = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
(root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: fix source"], cwd=root, check=True,
               capture_output=True)
print("committed a source change")
'''

AGENT_COMMITS_TEST_AND_SOURCE = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
(root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: test and source"], cwd=root, check=True,
               capture_output=True)
print("committed test and source")
'''

AGENT_COMMITS_TEST_THEN_UNCOMMITTED_NONTEST = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: add failing test"], cwd=root, check=True,
               capture_output=True)
(root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
print("committed test, then modified calc.py")
'''

AGENT_COMMITS_MODIFY_EXISTING_TEST = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
(root / "tests" / "test_old.py").write_text(
    "from calc import add\n\n\ndef test_old():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: make existing test fail"], cwd=root, check=True,
               capture_output=True)
print("modified the existing test")
'''

AGENT_COMMITS_RENAME_TEST = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
subprocess.run(["git", "mv", "tests/test_old.py", "tests/test_new.py"], cwd=root, check=True)
(root / "tests" / "test_new.py").write_text(
    "from calc import add\n\n\ndef test_new():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: rename and fail"], cwd=root, check=True,
               capture_output=True)
print("renamed the existing test")
'''

AGENT_COMMITS_TEST_THEN_UNCOMMITTED_TEST = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: add failing test"], cwd=root, check=True,
               capture_output=True)
(root / "tests" / "test_extra.py").write_text(
    "from calc import add\n\n\ndef test_extra():\n    assert add(4, 5) == 9\n",
    encoding="utf-8",
)
print("committed one test and left another uncommitted")
'''


def git(repo, *args):
    env = os.environ.copy()
    env.update(GIT_ENV)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env)


def make_repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    return repo


def add_fix_commit(repo, message="fix add"):
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def agent_cmd(tmp_path, source, name="agent.py"):
    script = tmp_path / name
    script.write_text(source, encoding="utf-8")
    return '"%s" "%s" "{prompt_file}"' % (sys.executable, script)


def run_source_in(worktree, source):
    proc = subprocess.run([sys.executable, "-c", source], cwd=str(worktree),
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc


def write(worktree, rel, text):
    target = Path(worktree) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def notes_text(result):
    return "\n".join(result.notes)


def patch_text(result):
    return Path(result.patch_path).read_bytes().decode("utf-8", "replace")


def worktree_paths(repo):
    out = git(repo, "worktree", "list", "--porcelain").stdout
    return [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]


def apply_patch_to_fresh_worktree(repo, commit, patch_path, tmp_path, name="applied"):
    """Apply changes.patch to a clean worktree at commit and return {relative path: text}."""
    dest = tmp_path / name
    git(repo, "worktree", "add", "--detach", "--force", str(dest), commit)
    try:
        env = os.environ.copy()
        env.update(GIT_ENV)
        proc = subprocess.run(
            ["git", "-C", str(dest), "apply", "--whitespace=nowarn", "--recount", str(patch_path)],
            capture_output=True, env=env,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        files = {}
        for path in sorted(dest.rglob("*")):
            if path.is_file() and ".git" not in path.parts:
                rel = path.relative_to(dest).as_posix()
                try:
                    files[rel] = path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    files[rel] = ""
        return files
    finally:
        remove_worktree(repo, dest)


# ---------------------------------------------------------------------------
# Original tests (extended for B2 defaults/artifacts)
# ---------------------------------------------------------------------------

def test_prepared_without_agent(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    try:
        assert result.verdict == "prepared"
        assert Path(result.prompt_path).is_file()
        assert Path(result.worktree).is_dir()
        assert result.worktree_kept is True
        assert (workdir / STATE_FILENAME).is_file()
        prompt = Path(result.prompt_path).read_text(encoding="utf-8")
        assert "add() subtracts instead of adding" in prompt
        assert "probe" not in prompt.lower()
        assert "No test command configured" not in notes_text(result)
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
    # B2: the agent's test survives by default, and artifacts are written.
    assert result.worktree_kept is True
    assert Path(result.worktree).is_dir()
    assert (Path(result.worktree) / "tests" / "test_issue.py").is_file()
    assert Path(result.prompt_path).is_file()
    assert Path(result.agent_log_path).is_file()
    assert Path(result.patch_path).is_file()
    assert (workdir / STATE_FILENAME).is_file()
    assert result.changed_files == ["tests/test_issue.py"]
    assert result.committed_files == []
    assert result.working_tree_files == ["tests/test_issue.py"]
    # M6.4: the failure alone is labelled honestly and does not claim proof.
    assert "does not check that the failure is caused by the reported bug" in notes_text(result)
    assert "assert False" in notes_text(result)
    assert "REPRODUCED (new test fails on this commit)" in result.render_markdown()
    assert "FIX-VERIFIED" not in result.render_markdown()


def test_no_changes_when_agent_does_nothing(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_NOOP),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "no_changes"
    assert result.changed_files == []
    assert result.worktree_kept is True
    assert Path(result.agent_log_path).is_file()
    assert Path(result.patch_path).is_file()
    assert patch_text(result) == ""


def test_rejects_non_test_changes(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_FIXES_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "non_test_changes"
    assert "calc.py" in result.changed_files
    # B2: the note points at the surviving worktree and patch, not at a deleted tree.
    notes = notes_text(result)
    assert "worktree was kept at" in notes
    assert result.worktree in notes
    assert result.patch_path in notes
    assert "Revert the non-test files" in notes
    assert Path(result.worktree).is_dir()
    assert (Path(result.worktree) / "calc.py").is_file()
    assert Path(result.patch_path).is_file()


# ---------------------------------------------------------------------------
# B2: artifacts, cleanup, notes
# ---------------------------------------------------------------------------

def test_changes_patch_includes_untracked_files_and_applies(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "reproduced"
    patch = patch_text(result)
    assert "tests/test_issue.py" in patch
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "tests/test_issue.py" in applied
    assert "assert add(2, 3) == 5" in applied["tests/test_issue.py"]
    assert "return a - b" in applied["calc.py"]  # base source is unchanged
    # Result JSON exposes artifact and survival information.
    data = result.to_dict()
    assert data["verdict"] == "reproduced"
    assert data["worktree_kept"] is True
    assert data["patch_path"] == result.patch_path
    assert data["agent_log_path"] == result.agent_log_path
    assert data["fix_verified"] is None
    markdown = result.render_markdown()
    assert "change patch: " + inline_code(result.patch_path) in markdown
    assert "agent log: " + inline_code(result.agent_log_path) in markdown


def test_keep_false_removes_worktree_but_saves_artifacts(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir, keep=False)
    assert result.verdict == "reproduced"
    assert result.worktree == ""
    assert result.worktree_kept is False
    assert not (workdir / "repo").exists()
    assert Path(result.prompt_path).is_file()
    assert Path(result.agent_log_path).is_file()
    assert Path(result.patch_path).is_file()
    assert "tests/test_issue.py" in patch_text(result)
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "tests/test_issue.py" in applied
    notes = notes_text(result)
    assert "worktree was removed after the run" in notes
    assert result.patch_path in notes


def test_non_test_changes_with_cleanup_keeps_patch(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_FIXES_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir, keep=False)
    assert result.verdict == "non_test_changes"
    assert result.worktree == ""
    assert result.worktree_kept is False
    assert not (workdir / "repo").exists()
    patch = patch_text(result)
    assert "calc.py" in patch
    assert "tests/test_issue.py" in patch
    notes = notes_text(result)
    assert result.patch_path in notes
    assert "worktree was removed after the run" in notes


def test_agent_timeout_preserves_log_patch_and_worktree(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_TIMEOUT),
                       test_command=TEST_CMD, timeout=1.5, workdir=workdir)
    assert result.verdict == "agent_timeout"
    assert result.agent is not None and result.agent.status == "timeout"
    assert result.agent.exit_code == 124
    assert "timed out" in notes_text(result)
    # B2: logs and partial work are saved on timeout, before any cleanup.
    assert Path(result.agent_log_path).is_file()
    assert Path(result.agent_log_path).name == "agent.log"
    assert Path(result.patch_path).is_file()
    assert result.worktree_kept is True
    assert (Path(result.worktree) / "tests" / "test_issue.py").is_file()
    assert "tests/test_issue.py" in patch_text(result)
    assert result.changed_files == ["tests/test_issue.py"]


def test_agent_nonzero_exit_logs_and_preserves(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_FAIL_EXIT),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "no_changes"
    assert result.agent is not None and result.agent.exit_code == 3
    assert "exited with code 3" in notes_text(result)
    log = Path(result.agent_log_path).read_text(encoding="utf-8")
    assert "agent failed on purpose" in log
    assert result.worktree_kept is True
    assert Path(result.patch_path).is_file()


# ---------------------------------------------------------------------------
# Prepared -> manual -> certify and existing-workdir safety
# ---------------------------------------------------------------------------

def test_prepared_reused_and_certified_without_agent(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    worktree = Path(first.worktree)
    prompt_before = Path(first.prompt_path).read_text(encoding="utf-8")
    # Simulate the user's manual agent editing the prepared worktree.
    write(worktree, "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")

    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=120, workdir=workdir)
    assert second.verdict == "reproduced"
    assert second.reused is True
    assert "Reusing existing worktree" in notes_text(second)
    assert second.worktree == str(worktree)
    assert Path(second.prompt_path).read_text(encoding="utf-8") == prompt_before
    assert second.changed_files == ["tests/test_manual.py"]
    assert second.committed_files == []
    assert second.working_tree_files == ["tests/test_manual.py"]
    assert second.agent is None
    assert second.test is not None and second.test.status == "failed"
    assert Path(second.patch_path).is_file()
    applied = apply_patch_to_fresh_worktree(repo, second.commit, second.patch_path, tmp_path)
    assert "tests/test_manual.py" in applied


def test_prepared_manual_commit_certified(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    worktree = Path(first.worktree)
    run_source_in(worktree, AGENT_COMMITS_TEST)
    head = git(worktree, "rev-parse", "HEAD").stdout.strip()
    assert head != first.commit

    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=120, workdir=workdir)
    assert second.verdict == "reproduced"
    assert second.reused is True
    assert second.committed_files == ["tests/test_issue.py"]
    assert second.working_tree_files == []
    assert second.changed_files == ["tests/test_issue.py"]
    assert second.end_commit == head
    assert Path(second.patch_path).is_file()
    applied = apply_patch_to_fresh_worktree(repo, second.commit, second.patch_path, tmp_path)
    assert "tests/test_issue.py" in applied


def test_resume_with_issue_url_matches_without_network(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    write(Path(first.worktree), "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")

    def no_fetch(*args, **kwargs):
        raise AssertionError("resuming an existing workdir must not fetch the issue again")

    monkeypatch.setattr(repro_module, "fetch_issue", no_fetch)

    # The CLI passes the issue URL; matching must work against the recorded state offline.
    resumed = reproduce(repo, issue_url=ISSUE["html_url"], agent_cmd=None,
                        test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert resumed.verdict == "reproduced"
    assert resumed.reused is True
    assert resumed.issue_url == ISSUE["html_url"]
    assert resumed.issue_title == ISSUE["title"]

    wrong = reproduce(repo, issue_url=ISSUE_OTHER["html_url"], agent_cmd=None,
                      test_command=TEST_CMD, timeout=60, workdir=workdir)
    assert wrong.verdict == "error"
    assert "was prepared for" in notes_text(wrong)
    assert (Path(first.worktree) / "tests" / "test_manual.py").is_file()


def test_resume_regenerates_missing_prompt(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    Path(first.prompt_path).unlink()
    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert second.verdict == "prepared"
    assert second.reused is True
    prompt = Path(second.prompt_path).read_text(encoding="utf-8")
    assert "add() subtracts instead of adding" in prompt
    assert "was missing and has been regenerated" in notes_text(second)


def test_resume_with_new_test_globs_uses_new_classification(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    worktree = Path(first.worktree)
    write(worktree, "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")
    prompt_before = Path(first.prompt_path).read_text(encoding="utf-8")

    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=120, workdir=workdir, test_globs=["tests/**"])
    assert second.verdict == "reproduced"
    assert second.test_selection == "globs"
    assert second.test_globs == ["tests/**"]
    assert second.test_files == ["tests/test_manual.py"]
    notes = notes_text(second)
    assert "different test globs" in notes
    assert Path(second.prompt_path).read_text(encoding="utf-8") == prompt_before


def test_prepared_manual_test_run_with_caches_certified(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    worktree = Path(first.worktree)
    write(worktree, "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")
    # A manual agent will run the test command; without a .gitignore that leaves caches in the tree.
    manual = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_manual.py"],
                            cwd=str(worktree), capture_output=True, text=True)
    assert manual.returncode == 1
    assert (worktree / "tests" / "__pycache__").is_dir()
    assert (worktree / ".pytest_cache").is_dir()

    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=120, workdir=workdir)
    assert second.verdict == "reproduced"
    assert second.changed_files == ["tests/test_manual.py"]
    assert second.ignored_files
    assert all(("__pycache__" in item or ".pytest_cache" in item) for item in second.ignored_files)
    assert "Ignored generated test/cache artifacts" in notes_text(second)
    patch = patch_text(second)
    assert "test_manual.py" in patch
    assert "__pycache__" not in patch
    assert ".pytest_cache" not in patch
    applied = apply_patch_to_fresh_worktree(repo, second.commit, second.patch_path, tmp_path)
    assert "tests/test_manual.py" in applied
    assert not any("__pycache__" in item or ".pytest_cache" in item for item in applied)


def test_prepared_clean_reuse_returns_prepared(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    assert second.verdict == "prepared"
    assert second.reused is True
    assert second.worktree == first.worktree
    assert Path(second.worktree).is_dir()
    assert "Reusing existing worktree" in notes_text(second)
    assert "Run your coding agent" in notes_text(second)
    assert Path(second.prompt_path).read_text(encoding="utf-8") == Path(
        first.prompt_path).read_text(encoding="utf-8")


def test_prepared_then_agent_cmd_runs_in_reused_worktree(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    prompt_path = Path(first.prompt_path)
    original = prompt_path.read_text(encoding="utf-8")
    # A manually edited prompt must never be silently replaced by a reuse.
    prompt_path.write_text("MANUAL-PROMPT-MARKER\n" + original, encoding="utf-8")

    second = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert second.verdict == "reproduced"
    assert second.reused is True
    assert second.worktree == first.worktree
    assert prompt_path.read_text(encoding="utf-8").startswith("MANUAL-PROMPT-MARKER")
    log = Path(second.agent_log_path).read_text(encoding="utf-8")
    assert "MANUAL-PROMPT-MARKER" in log


def test_dirty_worktree_refuses_agent_and_preserves_changes(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    worktree = Path(first.worktree)
    write(worktree, "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")

    second = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_MARKER),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert second.verdict == "error"
    assert second.agent is None
    assert "already contains changes" in notes_text(second)
    assert "Refusing to run the agent again" in notes_text(second)
    assert "Re-run without --agent-cmd" in notes_text(second)
    assert not (worktree / "agent-ran.txt").exists()
    assert (worktree / "tests" / "test_manual.py").is_file()
    assert second.changed_files == ["tests/test_manual.py"]
    assert Path(second.patch_path).is_file()
    applied = apply_patch_to_fresh_worktree(repo, second.commit, second.patch_path, tmp_path)
    assert "tests/test_manual.py" in applied


def test_existing_unrelated_workdir_refused(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "manual-notes.txt").write_text("do not delete", encoding="utf-8")

    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert result.verdict == "error"
    notes = notes_text(result)
    assert "already exists and is not a failtopass repro work directory" in notes
    assert "Refusing to reuse or overwrite" in notes
    assert result.worktree == ""
    assert (workdir / "manual-notes.txt").read_text(encoding="utf-8") == "do not delete"
    assert not (workdir / STATE_FILENAME).exists()
    assert not (workdir / "repo").exists()


def test_existing_workdir_from_other_issue_refused(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    worktree = Path(first.worktree)
    write(worktree, "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")
    prompt_before = Path(first.prompt_path).read_text(encoding="utf-8")

    wrong = reproduce(repo, issue=ISSUE_OTHER, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert wrong.verdict == "error"
    assert "was prepared for" in notes_text(wrong)
    assert "Use a new --workdir" in notes_text(wrong)
    assert (worktree / "tests" / "test_manual.py").is_file()
    assert Path(first.prompt_path).read_text(encoding="utf-8") == prompt_before

    right = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=120, workdir=workdir)
    assert right.verdict == "reproduced"
    assert right.changed_files == ["tests/test_manual.py"]


def test_existing_workdir_from_other_repo_refused(tmp_path):
    repo = make_repo(tmp_path)
    other = make_repo(tmp_path, name="repo2")
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    result = reproduce(other, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert result.verdict == "error"
    assert "was prepared for repository" in notes_text(result)
    assert Path(first.worktree).is_dir()


def test_missing_worktree_refused(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    worktree = Path(first.worktree)
    remove_worktree(repo, worktree)
    assert not worktree.exists()

    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert second.verdict == "error"
    notes = notes_text(second)
    assert "is missing" in notes
    assert "Restore it" in notes
    assert Path(first.prompt_path).is_file()
    assert (workdir / STATE_FILENAME).is_file()


def test_ref_mismatch_and_moved_head_on_reuse(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    worktree = Path(first.worktree)
    write(worktree, "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")

    # The repository moves on while the worktree stays at the prepared commit.
    (repo / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "move main")
    moved = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert moved != first.commit

    # An explicit --ref that now points somewhere else must be refused, not ignored.
    explicit = reproduce(repo, issue=ISSUE, ref="main", agent_cmd=None, test_command=TEST_CMD,
                         timeout=60, workdir=workdir)
    assert explicit.verdict == "error"
    notes = notes_text(explicit)
    assert "now resolves to" in notes
    assert "Use a new --workdir" in notes
    assert (worktree / "tests" / "test_manual.py").is_file()

    # The default --ref HEAD still reuses the prepared commit, with a note.
    resumed = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                        timeout=120, workdir=workdir)
    assert resumed.verdict == "reproduced"
    assert resumed.reused is True
    assert resumed.commit == first.commit
    assert "Repository HEAD now resolves to" in notes_text(resumed)
    assert resumed.changed_files == ["tests/test_manual.py"]


def test_missing_test_command_does_not_create_worktree_or_run_agent(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    agent = agent_cmd(tmp_path, AGENT_MARKER)
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent, test_command=None,
                       timeout=60, workdir=workdir)
    assert result.verdict == "error"
    assert result.agent is None
    assert "No test command configured" in notes_text(result)
    assert "validated before a worktree is created" in notes_text(result)
    assert result.worktree == ""
    assert not workdir.exists()
    assert not list(tmp_path.rglob("agent-ran.txt"))

    workdir2 = tmp_path / "work2"
    prepared = prepare(repo, issue=ISSUE, test_command=None, workdir=workdir2)
    assert prepared.verdict == "error"
    assert "No test command configured" in notes_text(prepared)
    assert not workdir2.exists()


def test_issue_url_fetch_prepares_prompt_and_reproduces(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    calls = []

    def fake_fetch(owner, name, number, token=None):
        calls.append((owner, name, number))
        return dict(ISSUE)

    monkeypatch.setattr(repro_module, "fetch_issue", fake_fetch)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue_url="https://github.com/acme/calc/issues/1",
                       agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert calls == [("acme", "calc", 1)]
    assert result.verdict == "reproduced"
    assert result.issue_url == ISSUE["html_url"]
    assert result.issue_title == ISSUE["title"]
    prompt = Path(result.prompt_path).read_text(encoding="utf-8")
    assert "add() subtracts instead of adding" in prompt


def test_no_test_command_with_issue_url_does_not_fetch_or_create_workdir(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)

    def fail_fetch(*args, **kwargs):
        raise AssertionError("the issue must not be fetched before test-command validation")

    monkeypatch.setattr(repro_module, "fetch_issue", fail_fetch)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue_url="https://github.com/acme/calc/issues/1",
                       test_command=None, timeout=60, workdir=workdir)
    assert result.verdict == "error"
    assert "No test command configured" in notes_text(result)
    assert not workdir.exists()


def test_workdir_inside_repo_warns(tmp_path):
    repo = make_repo(tmp_path)
    workdir = repo / ".failtopass" / "issue-1"
    try:
        result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                           timeout=60, workdir=workdir)
        assert result.verdict == "prepared"
        assert "inside the target repository" in notes_text(result)
        assert Path(result.worktree).is_dir()
    finally:
        worktree = workdir / "repo"
        remove_worktree(repo, worktree)
        shutil.rmtree(repo / ".failtopass", ignore_errors=True)


# ---------------------------------------------------------------------------
# M6: agent commits, renamed files, test_globs, non-ASCII paths
# ---------------------------------------------------------------------------

def test_agent_commit_test_detected(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "reproduced"
    assert result.test_files == ["tests/test_issue.py"]
    assert result.committed_files == ["tests/test_issue.py"]
    assert result.working_tree_files == []
    assert result.changed_files == ["tests/test_issue.py"]
    assert result.end_commit != result.commit
    assert result.worktree_kept is True
    head = git(Path(result.worktree), "rev-parse", "HEAD").stdout.strip()
    assert head == result.end_commit
    assert "tests/test_issue.py" in patch_text(result)
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "tests/test_issue.py" in applied


def test_agent_commit_modifying_existing_test_detected(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_old.py").write_text(
        "def test_old():\n    assert True\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add an existing passing test")
    workdir = tmp_path / "work"
    result = reproduce(
        repo, issue=ISSUE,
        agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_MODIFY_EXISTING_TEST),
        test_command=TEST_CMD, timeout=120, workdir=workdir,
    )
    assert result.verdict == "reproduced"
    assert result.committed_files == ["tests/test_old.py"]
    assert result.working_tree_files == []
    assert result.changed_files == ["tests/test_old.py"]
    assert result.test_files == ["tests/test_old.py"]
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "assert add(2, 3) == 5" in applied["tests/test_old.py"]


def test_agent_committed_test_rename_runs_new_path(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_old.py").write_text(
        "def test_old():\n    assert True\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add an existing passing test")
    workdir = tmp_path / "work"
    result = reproduce(
        repo, issue=ISSUE,
        agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_RENAME_TEST),
        test_command=TEST_CMD, timeout=120, workdir=workdir,
    )
    assert result.verdict == "reproduced"
    # Both sides of the committed rename are reported; the deleted old test is skipped for the run.
    assert result.committed_files == ["tests/test_new.py", "tests/test_old.py"]
    assert result.changed_files == ["tests/test_new.py", "tests/test_old.py"]
    assert result.test_files == ["tests/test_new.py"]
    assert "do not exist in the worktree were skipped: tests/test_old.py" in notes_text(result)
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "tests/test_new.py" in applied
    assert "tests/test_old.py" not in applied


def test_agent_commit_with_generated_caches_not_rejected(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(
        repo, issue=ISSUE,
        agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST_WITH_PYTEST),
        test_command=TEST_CMD, timeout=120, workdir=workdir,
    )
    assert result.verdict == "reproduced"
    assert result.committed_files == ["tests/test_issue.py"]
    assert result.changed_files == ["tests/test_issue.py"]
    assert result.ignored_files
    assert any("__pycache__" in item for item in result.ignored_files)
    assert "Ignored generated test/cache artifacts" in notes_text(result)
    patch = patch_text(result)
    assert "tests/test_issue.py" in patch
    assert "__pycache__" not in patch
    assert ".pytest_cache" not in patch
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "tests/test_issue.py" in applied
    assert not any("__pycache__" in item or ".pytest_cache" in item for item in applied)


def test_agent_commit_non_test_rejected(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE,
                       agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_SOURCE_ONLY),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "non_test_changes"
    assert result.committed_files == ["calc.py"]
    assert result.changed_files == ["calc.py"]
    assert "The agent changed non-test files: calc.py" in notes_text(result)
    assert "calc.py" in patch_text(result)
    assert result.worktree_kept is True


def test_agent_commit_and_uncommitted_changes_union(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(
        repo, issue=ISSUE,
        agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST_THEN_UNCOMMITTED_NONTEST),
        test_command=TEST_CMD, timeout=120, workdir=workdir,
    )
    assert result.verdict == "non_test_changes"
    assert result.committed_files == ["tests/test_issue.py"]
    assert result.working_tree_files == ["calc.py"]
    assert result.changed_files == ["calc.py", "tests/test_issue.py"]
    assert "calc.py" in notes_text(result)
    patch = patch_text(result)
    assert "calc.py" in patch
    assert "tests/test_issue.py" in patch
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "tests/test_issue.py" in applied
    assert "return a + b" in applied["calc.py"]


def test_agent_commit_and_uncommitted_test_both_used(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(
        repo, issue=ISSUE,
        agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST_THEN_UNCOMMITTED_TEST),
        test_command=TEST_CMD, timeout=120, workdir=workdir,
    )
    assert result.verdict == "reproduced"
    assert result.committed_files == ["tests/test_issue.py"]
    assert result.working_tree_files == ["tests/test_extra.py"]
    assert result.changed_files == ["tests/test_extra.py", "tests/test_issue.py"]
    assert result.test_files == ["tests/test_extra.py", "tests/test_issue.py"]
    assert "test_extra.py" in result.test_command
    assert "test_issue.py" in result.test_command
    assert result.test is not None and result.test.failure_kind == "test_failure"


def test_agent_commit_with_test_and_source_rejected(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(
        repo, issue=ISSUE,
        agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST_AND_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=workdir,
    )
    assert result.verdict == "non_test_changes"
    assert result.test is None  # tests are not run once non-test files changed
    assert sorted(result.committed_files) == ["calc.py", "tests/test_issue.py"]
    assert "calc.py" in notes_text(result)


def test_rename_of_non_test_file_rejected(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_RENAME),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "non_test_changes"
    assert "calc.py" in result.changed_files
    assert "tests/moved_calc.py" in result.changed_files
    assert "calc.py" in notes_text(result)
    assert result.worktree_kept is True


def test_non_ascii_test_filename(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_NONASCII),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "reproduced"
    assert result.test_files == ["tests/test_caf\u00e9.py"]
    assert result.changed_files == ["tests/test_caf\u00e9.py"]
    assert (Path(result.worktree) / "tests" / "test_caf\u00e9.py").is_file()
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "tests/test_caf\u00e9.py" in applied
    assert "assert add(2, 3) == 5" in applied["tests/test_caf\u00e9.py"]


def test_test_globs_select_custom_test_paths(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_PATH),
                       test_command=TEST_CMD, timeout=120, workdir=workdir,
                       test_globs=["checks/**"])
    assert result.verdict == "reproduced"
    assert result.test_files == ["checks/add_check.py"]
    assert result.test_globs == ["checks/**"]
    assert result.test_selection == "globs"
    prompt = Path(result.prompt_path).read_text(encoding="utf-8")
    assert "checks/**" in prompt
    assert "test globs" in prompt
    markdown = result.render_markdown()
    assert "checks/**" in markdown
    assert "globs replace built-in patterns" in markdown
    applied = apply_patch_to_fresh_worktree(repo, result.commit, result.patch_path, tmp_path)
    assert "checks/add_check.py" in applied


def test_test_globs_replace_builtin_patterns(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir,
                       test_globs=["checks/**"])
    assert result.verdict == "non_test_changes"
    assert result.test is None
    assert result.changed_files == ["tests/test_issue.py"]
    notes = notes_text(result)
    assert "Effective test selection" in notes
    assert "checks/**" in notes
    assert "built-in test naming patterns are not used" in notes
    assert "worktree was kept at" in notes


def test_load_error_reported_inconclusive(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_LOADS_MISSING),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "inconclusive"
    assert result.test is not None and result.test.failure_kind == "load_error"
    assert "could not load" in notes_text(result)
    assert result.worktree_kept is True
    assert Path(result.patch_path).is_file()


def test_environment_error_not_called_reproduced(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command="definitely-not-a-real-runner-xyz {tests}",
                       timeout=120, workdir=workdir)
    assert result.verdict == "error"
    assert result.verdict != "reproduced"
    assert result.test is not None and result.test.failure_kind == "environment_error"
    assert "environment error" in notes_text(result)
    assert result.worktree_kept is True
    assert Path(result.patch_path).is_file()


# ---------------------------------------------------------------------------
# M6.4: optional fix-ref green check and honest limitation notes
# ---------------------------------------------------------------------------

def test_fix_ref_verifies_green(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix_sha = add_fix_commit(repo)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST),
                       test_command=TEST_CMD, timeout=120, workdir=workdir, fix_ref="HEAD")
    assert result.verdict == "reproduced"
    assert result.committed_files == ["tests/test_issue.py"]
    assert result.end_commit != result.commit
    assert result.fix_verified is True
    assert result.fix_ref == "HEAD"
    assert result.fix_commit == fix_sha
    assert result.test is not None and result.test.status == "failed"
    assert result.fix_test is not None and result.fix_test.status == "passed"
    notes = notes_text(result)
    assert "Fix check: the new test passes at fix ref" in notes
    markdown = result.render_markdown()
    assert "REPRODUCED AND FIX-VERIFIED" in markdown
    assert "Fix check" in markdown
    assert result.fix_test.command in markdown
    data = result.to_dict()
    assert data["fix_verified"] is True
    assert data["fix_commit"] == fix_sha
    assert data["fix_test"]["status"] == "passed"
    # The temporary fix worktree is cleaned up; only the repo and repro worktree remain.
    assert len(worktree_paths(repo)) == 2
    assert result.worktree_kept is True
    assert (Path(result.worktree) / "tests" / "test_issue.py").is_file()


def test_fix_ref_rejects_assert_false(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix_sha = add_fix_commit(repo)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, ref=start,
                       agent_cmd=agent_cmd(tmp_path, AGENT_ASSERT_FALSE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir, fix_ref=fix_sha)
    assert result.verdict == "fix_failed"
    assert result.fix_verified is False
    assert result.fix_commit == fix_sha
    assert result.fix_test is not None and result.fix_test.status == "failed"
    assert result.fix_test.failure_kind == "test_failure"
    notes = notes_text(result)
    assert "fails at fix ref" in notes
    assert "assert False" in notes
    assert "NOT VERIFIED AGAINST FIX" in result.render_markdown()
    assert "FIX-VERIFIED" not in result.render_markdown()
    assert len(worktree_paths(repo)) == 2
    assert result.worktree_kept is True


def test_fix_ref_same_commit_fix_failed(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir, fix_ref=start)
    assert result.verdict == "fix_failed"
    assert result.fix_verified is False
    assert result.fix_test is None
    assert "same commit as the reproduction commit" in notes_text(result)


def test_fix_ref_unresolved_fix_unverified(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir,
                       fix_ref="refs/heads/no-such-fix-ref")
    assert result.verdict == "fix_unverified"
    assert result.fix_verified is False
    assert result.fix_commit == ""
    assert result.fix_test is None
    assert "could not resolve fix ref" in notes_text(result)
    assert result.worktree_kept is True
    assert Path(result.patch_path).is_file()


def test_fix_ref_apply_conflict_fix_unverified(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    # The fix commit already adds a different tests/test_issue.py, so the agent patch conflicts.
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_issue.py").write_text(
        "from calc import add\n\ndef test_existing_fix_test():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix with its own test")
    fix_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir, fix_ref=fix_sha)
    assert result.verdict == "fix_unverified"
    assert result.fix_verified is False
    assert result.fix_test is None
    assert "could not be applied to fix ref" in notes_text(result)
    assert "failtopass verify" in notes_text(result)
    assert result.fix_red_test is None
    assert len(worktree_paths(repo)) == 2
    assert result.worktree_kept is True


def test_without_fix_ref_reproduced_notes_limitation(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_ASSERT_FALSE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    # A trivially failing test is still reported as failing on this commit...
    assert result.verdict == "reproduced"
    assert result.fix_verified is None
    assert result.fix_ref == ""
    assert result.fix_test is None
    # ...but the report says what that does and does not mean.
    notes = notes_text(result)
    assert "does not check that the failure is caused by the reported bug" in notes
    assert "assert False" in notes
    assert "--fix-ref" in notes
    assert "failtopass verify" in notes
    markdown = result.render_markdown()
    assert "REPRODUCED (new test fails on this commit)" in markdown
    assert "does not check that the failure is caused by the reported bug" in markdown
    assert "FIX-VERIFIED" not in markdown
    assert result.to_dict()["fix_verified"] is None

# ===========================================================================
# task-15: B-1 fix-ref false FIX-VERIFIED, M-1 cleanup loss, M-2 issue shape,
# and the feasible minors from the independent repro review.
# ===========================================================================

AGENT_PASSING_TEST = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == -1\n",
    encoding="utf-8",
)
print("wrote a passing test")
'''

AGENT_MALICIOUS_NAMES = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "docs").mkdir(exist_ok=True)
(root / "docs" / "evil_[x](y).md").write_text("not a test\n", encoding="utf-8")
(root / "tests" / "test_issue.py").write_text(
    "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
    encoding="utf-8",
)
print("wrote a test plus a non-test file")
'''

AGENT_TOUCH_COMMIT_REVERT = r'''
import pathlib
import subprocess
root = pathlib.Path.cwd()
path = root / "tests" / "test_preexisting.py"
original = path.read_text(encoding="utf-8")
path.write_text(original + "\n# agent touch\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], cwd=root, check=True)
subprocess.run(["git", "commit", "-m", "agent: touch test"], cwd=root, check=True,
               capture_output=True)
path.write_text(original, encoding="utf-8")
print("touched, committed and reverted")
'''

SKIP_CONFTEST = (
    "import pathlib\n"
    "import pytest\n\n\n"
    "def pytest_collection_modifyitems(config, items):\n"
    "    if pathlib.Path(\"skip-marker.txt\").exists():\n"
    "        for item in items:\n"
    "            item.add_marker(pytest.mark.skip(reason=\"skipped at fix ref\"))\n"
)

XFAIL_CONFTEST = (
    "import pathlib\n"
    "import pytest\n\n\n"
    "def pytest_collection_modifyitems(config, items):\n"
    "    if pathlib.Path(\"xfail-marker.txt\").exists():\n"
    "        for item in items:\n"
    "            item.add_marker(pytest.mark.xfail(reason=\"xfailed at fix ref\", strict=False))\n"
)

DESELECT_CONFTEST = (
    "import pathlib\n\n\n"
    "def pytest_collection_modifyitems(config, items):\n"
    "    if pathlib.Path(\"deselect-marker.txt\").exists():\n"
    "        del items[:]\n"
)

SKIP_ALL_CONFTEST = (
    "import pytest\n\n\n"
    "def pytest_collection_modifyitems(config, items):\n"
    "    for item in items:\n"
    "        item.add_marker(pytest.mark.skip(reason=\"all tests skipped at fix ref\"))\n"
)

MALICIOUS_TITLE = "[click](https://evil.example) **bold**\n# Fake heading"
MALICIOUS_ISSUE = dict(ISSUE, title=MALICIOUS_TITLE)


def assert_not_fix_verified(result):
    markdown = result.render_markdown()
    assert result.fix_verified is not True
    assert not (result.verdict == "reproduced" and result.fix_verified)
    assert "REPRODUCED AND FIX-VERIFIED" not in markdown
    assert "**Verdict: REPRODUCED" not in markdown


def add_committed_file(repo, rel, text, message="add file"):
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def make_fix_toggle_repo(tmp_path, conftest_source, marker_name):
    """Base commit has a conftest that changes behaviour when a marker file exists at the fix ref."""
    repo = make_repo(tmp_path)
    add_committed_file(repo, "conftest.py", conftest_source, "base test harness")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    add_committed_file(repo, marker_name, "1\n", "fix commit toggles harness condition")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, start, fix


# --- B-1: only actual passing tests confirm the fix ref --------------------------------

FIX_GREEN_CASES = [
    ("1 passed in 0.15s", "python -m pytest -q", True),
    (". [100%]\n1 passed, 2 warnings in 0.15s", "pytest", True),
    ("======= 2 passed in 0.30s =======", "pytest", True),
    ("1 skipped in 0.02s", "pytest", False),
    ("1 passed, 1 skipped in 0.02s", "pytest", False),
    ("1 xfailed in 0.02s", "pytest", False),
    ("1 xpassed in 0.02s", "pytest", False),
    ("1 deselected in 0.01s", "pytest", False),
    ("no tests ran in 0.01s", "pytest", False),
    ("1 passed in 0.01s\n99 skipped in 0.02s", "pytest", False),
    ("1 passed in 0.01s\n1 passed in 0.02s", "pytest", False),
    ("", "python -m pytest -q", False),
    ("all good", "my-runner", False),
    (
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s",
        "cargo test",
        True,
    ),
    (
        "test result: ok. 0 passed; 0 failed; 2 ignored; 0 measured; 0 filtered out; finished in 0.01s",
        "cargo test",
        False,
    ),
    (
        "test result: ok. 1 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.01s",
        "cargo test",
        False,
    ),
    (
        "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n\n"
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s",
        "cargo test",
        True,
    ),
    ("----------------------------------------------------------------------\nRan 1 test in 0.001s\n\nOK\n",
     "python -m unittest", True),
    ("Ran 1 test in 0.001s\n\nOK (skipped=1)\n", "python -m unittest", False),
    ("Ran 2 tests in 0.001s\n\nOK (skipped=1)\n", "python -m unittest", False),
    ("Ran 1 test in 0.001s\n\nOK (expected failures=1)\n", "python -m unittest", False),
    ("Tests:       1 passed, 1 total\nTime:        0.2 s\n", "npm test", True),
    ("Tests:       1 skipped, 1 total\nTime:        0.2 s\n", "npm test", False),
    ("Tests:       1 passed, 1 skipped, 2 total\n", "npm test", False),
    ("  1 passing (10ms)\n", "npm test", True),
    ("  0 passing (1ms)\n  1 pending\n", "npm test", False),
    ("  1 passing (10ms)\n  1 pending\n", "npm test", False),
    ("# tests 1\n# pass 1\n# fail 0\n", "node --test", True),
    ("# tests 1\n# pass 0\n# fail 0\n", "node --test", False),
    ("# tests 2\n# pass 1\n# fail 0\n# skipped 1\n", "node --test", False),
    ("Passed!  - Failed:     0, Passed:     1, Skipped:     0, Total:     1, Duration: 1 s",
     "dotnet test", True),
    ("Passed!  - Failed:     0, Passed:     0, Skipped:     1, Total:     1, Duration: 1 s",
     "dotnet test", False),
    ("Passed!  - Failed:     0, Passed:     1, Skipped:     1, Total:     2, Duration: 1 s",
     "dotnet test", False),
    ("ok  \texample.com/pkg\t0.1s\n", "go test ./...", False),
    ("ok  \tpkg\t0.1s [no tests to run]\n", "go test ./...", False),
    ("ok  \tpkg\t0.1s\n--- SKIP: TestX\n", "go test -v ./...", False),
    ("--- PASS: TestA (0.00s)\n--- SKIP: TestB (0.00s)\nok  \tpkg\t0.1s\n",
     "go test -v ./...", False),
    ("no test files\n", "go test ./...", False),
    ("--- PASS: TestA (0.00s)\nPASS\nok  \tpkg\t0.1s\n", "go test -v ./...", True),
]


@pytest.mark.parametrize("output,command,expected", FIX_GREEN_CASES)
def test_fix_green_confirmed_runner_summaries(output, command, expected):
    confirmed, reason = _fix_green_confirmed(output, command)
    assert confirmed is expected, reason
    assert reason


@pytest.mark.parametrize(
    "conftest_source,marker,label",
    [
        (SKIP_CONFTEST, "skip-marker.txt", "skipped"),
        (XFAIL_CONFTEST, "xfail-marker.txt", "xfailed"),
        (DESELECT_CONFTEST, "deselect-marker.txt", "deselected"),
    ],
)
def test_fix_ref_skip_xfail_deselect_only_not_fix_verified(
    tmp_path, conftest_source, marker, label
):
    # The harness is identical at base and fix; only the non-harness marker file differs, so the
    # fix run exits 0 without any test passing. That must never be FIX-VERIFIED.
    repo, start, fix = make_fix_toggle_repo(tmp_path, conftest_source, marker)
    workdir = tmp_path / "work"
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=workdir, fix_ref=fix,
    )
    assert result.test is not None and result.test.status == "failed"
    assert result.verdict == "fix_unverified"
    assert_not_fix_verified(result)
    notes = notes_text(result)
    assert "Fix check" in notes
    assert "FIX-VERIFIED" not in result.render_markdown().split("**Verdict:")[1].split("\n")[0]
    # The fix ref changes source only (the marker is not test-side), so no red replay is needed;
    # the green run exits 0 with skipped/xfailed/no-test evidence and is rejected.
    assert result.fix_red_test is None
    assert result.fix_test is not None
    if label == "deselected":
        # pytest exits 5 when no tests are collected -> the green run is an environment error.
        assert result.fix_test.status == "failed"
    else:
        assert result.fix_test.status == "passed"
        assert result.fix_test.evidence != "passed"
    assert result.worktree_kept is True


def test_fix_ref_skip_harness_added_at_fix_not_fix_verified(tmp_path):
    # Independent reviewer B-1 reproduction 1: the fix commit fixes calc.py AND adds a root
    # conftest.py that skips every test. The fix-ref harness does not exist on the base side.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "conftest.py").write_text(SKIP_ALL_CONFTEST, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix plus skip harness")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "fix_unverified"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "passed"
    assert result.fix_red_test.evidence != "passed"
    notes = notes_text(result)
    assert "harness" in notes
    assert "conftest.py" in notes
    assert "not comparable" in notes
    assert "failtopass verify" in notes
    assert "Red run with the fix ref's test-side changes" in result.render_markdown()


def test_fix_ref_harness_monkeypatch_not_fix_verified(tmp_path):
    # Independent reviewer B-1 reproduction 2: the fix commit only adds a conftest.py that
    # monkeypatches calc.add; calc.py at the fix ref is still buggy.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "conftest.py").write_text(
        "import calc\n\ncalc.add = lambda a, b: a + b\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fake green via harness only")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "return a - b" in git(repo, "show", fix + ":calc.py").stdout
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    # With the fix ref's test-side changes applied to the prepared commit, the test passes without
    # any source fix: the failure came from the fix-ref harness, not from a bug fix.
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "passed"
    assert result.fix_red_test.evidence == "passed"
    notes = notes_text(result)
    assert "conftest.py" in notes
    assert "test-side" in notes
    assert "harness" in notes
    assert "passes without the source fix" in notes
    assert "FIX-VERIFIED" in notes
    assert "failtopass verify" in notes
    assert result.worktree_kept is True
    assert len(worktree_paths(repo)) == 2


def test_base_skipped_run_is_inconclusive_not_reproduced(tmp_path):
    # If the test is skipped on this commit, exit 0 does not mean it passed.
    repo = make_repo(tmp_path)
    add_committed_file(repo, "conftest.py", SKIP_ALL_CONFTEST, "base skip-all harness")
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.test is not None and result.test.exit_code == 0
    assert result.verdict == "inconclusive"
    assert result.verdict != "not_reproduced"
    assert result.test.evidence != "passed"
    notes = notes_text(result)
    assert "did not show that the test passed" in notes
    markdown = result.render_markdown()
    assert "**Verdict: INCONCLUSIVE" in markdown
    assert "NOT REPRODUCED" not in markdown


def test_fix_ref_unknown_runner_green_not_confirmed(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command="python -c \"import calc, sys; sys.exit(0 if calc.add(2, 3) == 5 else 1)\" {tests}",
        timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "fix_unverified"
    assert_not_fix_verified(result)
    notes = notes_text(result)
    assert "did not confirm" in notes or "could not run properly" in notes
    assert result.test is not None and result.test.status == "failed"


def test_fix_ref_unchecked_note_on_prepared_and_dirty(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    prepared = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                         timeout=60, workdir=workdir, fix_ref="HEAD")
    assert prepared.verdict == "prepared"
    assert prepared.fix_ref == ""
    assert prepared.fix_test is None
    assert "Fix ref 'HEAD' was requested but not checked" in notes_text(prepared)
    assert "no changes to certify yet" in notes_text(prepared)

    write(Path(prepared.worktree), "tests/test_manual.py", "def test_manual():\n    assert False\n")
    dirty = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_MARKER),
                      test_command=TEST_CMD, timeout=120, workdir=workdir, fix_ref="HEAD")
    assert dirty.verdict == "error"
    assert dirty.agent is None
    assert "Fix ref 'HEAD' was requested but not checked" in notes_text(dirty)
    assert "already contains changes" in notes_text(dirty)


def test_fix_ref_unchecked_note_on_non_test_changes(tmp_path):
    repo = make_repo(tmp_path)
    result = reproduce(repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_FIXES_SOURCE),
                       test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
                       fix_ref="HEAD")
    assert result.verdict == "non_test_changes"
    assert result.fix_ref == ""
    assert result.fix_test is None
    notes = notes_text(result)
    assert "Fix ref 'HEAD' was requested but not checked" in notes
    assert "non-test files" in notes


def test_fix_ref_unchecked_note_on_not_reproduced(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    result = reproduce(repo, issue=ISSUE, ref=start,
                       agent_cmd=agent_cmd(tmp_path, AGENT_PASSING_TEST),
                       test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
                       fix_ref=fix)
    assert result.verdict == "not_reproduced"
    assert result.fix_ref == ""
    assert result.fix_test is None
    notes = notes_text(result)
    assert "Fix ref" in notes
    assert "requested but not checked" in notes
    assert "passed on this commit" in notes

# --- M-1: cleanup never deletes the only copy when the patch artifact fails ---------------


def block_patch_artifact(workdir):
    blocker = Path(workdir) / ".failtopass-repro.index"
    blocker.mkdir()
    return blocker


def test_cleanup_keeps_worktree_when_patch_artifact_fails(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    worktree = Path(first.worktree)
    write(worktree, "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")
    block_patch_artifact(workdir)
    try:
        result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                           timeout=120, workdir=workdir, keep=False)
    finally:
        shutil.rmtree(Path(workdir) / ".failtopass-repro.index", ignore_errors=True)
    assert result.verdict == "reproduced"
    assert result.patch_path == ""
    assert result.worktree_kept is True
    assert result.worktree == str(worktree)
    assert worktree.is_dir()
    assert (worktree / "tests" / "test_manual.py").is_file()
    assert len(worktree_paths(repo)) == 2
    notes = notes_text(result)
    assert "Could not write the change patch artifact" in notes
    assert "Cleanup was requested, but the worktree was kept" in notes
    assert "no changes were removed" in notes


def test_non_test_changes_with_patch_failure_keeps_worktree_and_guidance(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    worktree = Path(first.worktree)
    write(worktree, "calc.py", "def add(a, b):\n    return a + b\n")
    write(worktree, "tests/test_issue.py",
          "from calc import add\n\ndef test_issue():\n    assert add(2, 3) == 5\n")
    block_patch_artifact(workdir)
    try:
        result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                           timeout=120, workdir=workdir, keep=False)
    finally:
        shutil.rmtree(Path(workdir) / ".failtopass-repro.index", ignore_errors=True)
    assert result.verdict == "non_test_changes"
    assert result.patch_path == ""
    assert result.worktree_kept is True
    assert result.worktree == str(worktree)
    assert worktree.is_dir()
    notes = notes_text(result)
    assert "Could not write the change patch artifact" in notes
    assert "The change patch artifact could not be written, so the worktree is kept" in notes
    assert "also saved in" not in notes
    assert "Cleanup was requested, but the worktree was kept" in notes


# --- M-2: malformed-shape issue JSON must error cleanly with no orphan worktree -----------

MALFORMED_ISSUE_CASES = [
    ([], "JSON object"),
    ("hello", "JSON object"),
    (5, "JSON object"),
    ({"title": 5}, "title"),
    ({"html_url": 5}, "html_url"),
    ({"labels": "not-a-list"}, "labels"),
    ({"labels": [{"name": 5}]}, "label"),
    ({"user": "not-an-object"}, "user"),
    ({"user": {"login": 5}}, "login"),
    (None, "JSON object"),
]


@pytest.mark.parametrize("payload,expected", MALFORMED_ISSUE_CASES)
def test_cli_malformed_issue_json_shapes_error_cleanly(tmp_path, capsys, payload, expected):
    repo = make_repo(tmp_path)
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(payload), encoding="utf-8")
    workdir = tmp_path / "work"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(workdir), "--test-cmd", TEST_CMD,
    ])
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert code == 2
    assert "Traceback" not in combined
    assert "failtopass:" in captured.err
    assert expected in captured.err
    assert not workdir.exists()
    assert len(worktree_paths(repo)) == 1


def test_malformed_issue_shapes_direct_library_raise_without_workdir_or_worktree(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    for payload in ([], "hello", 5, {"title": 5}, {"html_url": 5}, {"labels": [{"name": 5}]}):
        with pytest.raises(ReproError):
            reproduce(repo, issue=payload, test_command=TEST_CMD, timeout=60, workdir=workdir)
        assert not workdir.exists()
        assert len(worktree_paths(repo)) == 1
    with pytest.raises(ReproError):
        prepare(repo, issue=[], test_command=TEST_CMD, workdir=workdir)
    assert not workdir.exists()


def test_issue_labels_accept_strings_and_objects(tmp_path):
    repo = make_repo(tmp_path)
    issue = {"title": "labels test", "labels": ["bug", {"name": "ui"}]}
    result = reproduce(repo, issue=issue, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=tmp_path / "work")
    assert result.verdict == "prepared"
    prompt = Path(result.prompt_path).read_text(encoding="utf-8")
    assert "bug, ui" in prompt


def test_issue_url_and_json_consistency_checked(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    with pytest.raises(ReproError) as excinfo:
        reproduce(repo, issue_url=ISSUE["html_url"], issue=ISSUE_OTHER, agent_cmd=None,
                  test_command=TEST_CMD, timeout=60, workdir=workdir)
    assert "Conflicting issue identity" in str(excinfo.value)
    assert not workdir.exists()
    assert len(worktree_paths(repo)) == 1

    issue_without_url = {"title": ISSUE["title"], "body": ISSUE["body"],
                         "labels": [{"name": "bug"}]}
    first = reproduce(repo, issue_url=ISSUE["html_url"], issue=issue_without_url,
                      agent_cmd=None, test_command=TEST_CMD, timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    state = json.loads((workdir / STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["issue_url"] == ISSUE["html_url"]
    assert state["issue"]["html_url"] == ISSUE["html_url"]
    write(Path(first.worktree), "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")
    resumed = reproduce(repo, issue_url=ISSUE["html_url"], agent_cmd=None,
                        test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert resumed.verdict == "reproduced"


def test_minimal_issue_json_resume_by_url_without_fetch(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    minimal = {"title": ISSUE["title"], "body": ISSUE["body"]}
    first = reproduce(repo, issue=minimal, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    assert first.issue_url == ""
    write(Path(first.worktree), "tests/test_manual.py",
          "from calc import add\n\ndef test_manual():\n    assert add(2, 3) == 5\n")

    def no_fetch(*args, **kwargs):
        raise AssertionError("resuming an existing workdir must not fetch the issue")

    monkeypatch.setattr(repro_module, "fetch_issue", no_fetch)
    resumed = reproduce(repo, issue_url=ISSUE["html_url"], agent_cmd=None,
                        test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert resumed.verdict == "reproduced"
    assert resumed.issue_url == ISSUE["html_url"]
    notes = notes_text(resumed)
    assert "without a URL" in notes
    assert "adopting" in notes
    state = json.loads((workdir / STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["issue_url"] == ISSUE["html_url"]
    assert state["issue"]["html_url"] == ISSUE["html_url"]

    wrong = reproduce(repo, issue_url=ISSUE_OTHER["html_url"], agent_cmd=None,
                      test_command=TEST_CMD, timeout=60, workdir=workdir)
    assert wrong.verdict == "error"
    assert "was prepared for" in notes_text(wrong)
    again = reproduce(repo, issue_url=ISSUE["html_url"], agent_cmd=None,
                      test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert again.verdict == "reproduced"
    assert "adopting" not in notes_text(again)


# --- m-1: committed non-test recovery guidance -------------------------------------------


def test_committed_non_test_guidance_recipe_restores_certification(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE,
                      agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST_AND_SOURCE),
                      test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert first.verdict == "non_test_changes"
    notes = notes_text(first)
    assert "Some non-test changes are in commit(s) made by the agent: calc.py" in notes
    assert "reset --mixed" in notes
    assert first.commit in notes
    worktree = Path(first.worktree)
    env = os.environ.copy()
    env.update(GIT_ENV)
    subprocess.run(["git", "-C", str(worktree), "reset", "--mixed", first.commit],
                   check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(worktree), "checkout", first.commit, "--", "calc.py"],
                   check=True, capture_output=True, env=env)
    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=120, workdir=workdir)
    assert second.verdict == "reproduced"
    assert second.changed_files == ["tests/test_issue.py"]
    assert second.committed_files == []
    assert second.test_files == ["tests/test_issue.py"]
    assert "return a - b" in (worktree / "calc.py").read_text(encoding="utf-8")


# --- m-2: resume falls back to the test command / test globs recorded in state -----------


def test_resume_uses_state_test_command_and_test_globs(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      test_globs=["checks/**"], timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    write(Path(first.worktree), "checks/add_check.py",
          "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    prompt_before = Path(first.prompt_path).read_text(encoding="utf-8")

    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=None,
                       test_globs=None, timeout=120, workdir=workdir)
    assert second.verdict == "reproduced"
    assert second.reused is True
    assert second.test_command == build_test_command(TEST_CMD, ["checks/add_check.py"])
    assert second.test_files == ["checks/add_check.py"]
    assert second.test_globs == ["checks/**"]
    assert second.test_selection == "globs"
    notes = notes_text(second)
    assert "Using test command recorded in the work directory state" in notes
    assert "Using test globs recorded in the work directory state" in notes
    assert "different test globs" not in notes
    assert "different test command" not in notes
    assert Path(second.prompt_path).read_text(encoding="utf-8") == prompt_before

    third = reproduce(repo, issue=ISSUE, agent_cmd=None,
                      test_command="python -m pytest -q -x {tests}",
                      timeout=120, workdir=workdir)
    assert third.verdict == "reproduced"
    assert third.test_command == build_test_command(
        "python -m pytest -q -x {tests}", ["checks/add_check.py"]
    )
    assert "different test command" in notes_text(third)
    assert third.test_globs == ["checks/**"]


def test_resume_without_recorded_or_supplied_test_command_preserves_worktree(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    state_path = workdir / STATE_FILENAME
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.pop("test_command", None)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    write(Path(first.worktree), "tests/test_manual.py", "def test_manual():\n    assert False\n")
    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=None,
                       test_globs=None, timeout=60, workdir=workdir)
    assert second.verdict == "error"
    notes = notes_text(second)
    assert "No test command was supplied and the work directory state" in notes
    assert "--test-cmd" in notes
    assert Path(first.worktree).is_dir()
    assert (Path(first.worktree) / "tests" / "test_manual.py").is_file()


def test_malformed_state_types_refused_without_touching_worktree(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    write(Path(first.worktree), "tests/test_manual.py", "def test_manual():\n    assert False\n")
    state_path = workdir / STATE_FILENAME
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["test_globs"] = "tests/**"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert result.verdict == "error"
    assert "invalid 'test_globs' field" in notes_text(result)
    assert (Path(first.worktree) / "tests" / "test_manual.py").is_file()


# --- m-3: config value types are validated before touching git ----------------------------


def test_invalid_command_timeout_and_glob_types_raise_clean_errors(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    with pytest.raises(ReproError) as excinfo:
        reproduce(repo, issue=ISSUE, test_command=5, workdir=workdir)
    assert "test-command" in str(excinfo.value)
    with pytest.raises(ReproError) as excinfo:
        reproduce(repo, issue=ISSUE, test_command=TEST_CMD, timeout="abc", workdir=workdir)
    assert "timeout" in str(excinfo.value)
    for bad_timeout in (0, -5, True):
        with pytest.raises(ReproError) as excinfo:
            reproduce(repo, issue=ISSUE, test_command=TEST_CMD, timeout=bad_timeout,
                      workdir=workdir)
        assert "timeout" in str(excinfo.value)
    with pytest.raises(ReproError) as excinfo:
        reproduce(repo, issue=ISSUE, test_command=TEST_CMD, test_globs="tests/**",
                  workdir=workdir)
    assert "test-globs" in str(excinfo.value)
    assert not workdir.exists()
    assert len(worktree_paths(repo)) == 1


@pytest.mark.parametrize(
    "config",
    [
        "test-command = 5\n",
        'test-command = "python -m pytest -q {tests}"\ntimeout = "abc"\n',
    ],
)
def test_cli_bad_config_types_error_cleanly(tmp_path, capsys, config):
    repo = make_repo(tmp_path)
    (repo / ".failtopass.toml").write_text(config, encoding="utf-8")
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir = tmp_path / "work"
    code = main(["repro", "--issue-json", str(issue_path), "--repo", str(repo),
                 "--workdir", str(workdir)])
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert code == 2
    assert "Traceback" not in combined
    assert "failtopass:" in captured.err
    assert not workdir.exists()
    assert len(worktree_paths(repo)) == 1


# --- m-4: prompt only promises test selection; m-6 report escaping; m-7 net changes; n-3 ---


def test_prompt_states_only_selected_paths_count(tmp_path):
    repo = make_repo(tmp_path)
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=tmp_path / "work")
    prompt = Path(result.prompt_path).read_text(encoding="utf-8")
    assert "Only paths selected as test files" in prompt
    assert "root-level helpers/fixtures" in prompt
    assert "Test directories and test helpers are fine." not in prompt


def test_render_markdown_escapes_untrusted_fields():
    ticks = chr(96) * 3
    agent_log = ticks + "\n# fake\n" + ticks
    test_output = "~~~\n# Fake verdict PROVEN\n~~~"
    note = "see " + chr(96) + "assert False" + chr(96) + " and [link](https://evil.example)"
    malicious_file = "docs/evil_[x](y).md"
    result = ReproResult(
        verdict="non_test_changes",
        issue_url="https://github.com/a/b/issues/1",
        issue_title=MALICIOUS_TITLE,
        ref="main",
        commit="a" * 40,
        worktree=str(Path("C:/tmp/work [x](y)")),
        worktree_kept=True,
        agent=AgentRun(command="echo " + chr(96) + "id" + chr(96), exit_code=0,
                       status="completed", duration_s=0.1, log_tail=agent_log),
        changed_files=[malicious_file, "bad\n# H"],
        test_files=["tests/test_ok.py"],
        notes=[note],
        test=RunResult(command="python -m pytest -q tests/test_ok.py", exit_code=1,
                       status="failed", failure_kind="test_failure", duration_s=0.2,
                       output_tail=test_output),
    )
    markdown = result.render_markdown()
    assert "[click](https://evil.example)" not in markdown
    assert "**bold**" not in markdown
    assert "- title: " + escape_markdown_text(MALICIOUS_TITLE) in markdown
    assert "bad\n# H" not in markdown
    assert inline_code("bad\n# H") in markdown
    assert "bad # H" in markdown
    assert "[link](https://evil.example)" not in markdown
    assert "- " + escape_markdown_text(note) in markdown
    assert fenced_code(agent_log) in markdown
    assert fenced_code(test_output) in markdown
    assert "- changed files: " + inline_code(malicious_file) in markdown


def test_report_escapes_malicious_title_and_filename(tmp_path):
    repo = make_repo(tmp_path)
    result = reproduce(repo, issue=MALICIOUS_ISSUE,
                       agent_cmd=agent_cmd(tmp_path, AGENT_MALICIOUS_NAMES),
                       test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work")
    assert result.verdict == "non_test_changes"
    assert "docs/evil_[x](y).md" in result.changed_files
    assert "docs/evil_[x](y).md" in result.notes[0]
    markdown = result.render_markdown()
    assert "**Verdict: REJECTED" in markdown
    assert "[click](https://evil.example)" not in markdown
    assert "**bold**" not in markdown
    assert "- title: " + escape_markdown_text(MALICIOUS_TITLE) in markdown
    assert "[link](https://evil.example)" not in markdown
    assert "- " + escape_markdown_text(result.notes[0]) in markdown
    assert "- changed files: " + inline_code("docs/evil_[x](y).md") in markdown


def test_committed_then_reverted_change_is_not_reproduced(tmp_path):
    repo = make_repo(tmp_path)
    add_committed_file(repo, "tests/test_preexisting.py",
                       "def test_preexisting():\n    assert False\n",
                       "pre-existing failing test")
    workdir = tmp_path / "work"
    result = reproduce(repo, issue=ISSUE,
                       agent_cmd=agent_cmd(tmp_path, AGENT_TOUCH_COMMIT_REVERT),
                       test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert result.verdict == "no_changes"
    assert result.test is None
    assert result.changed_files == []
    assert result.committed_files == ["tests/test_preexisting.py"]
    assert result.working_tree_files == ["tests/test_preexisting.py"]
    assert result.end_commit != result.commit
    assert Path(result.patch_path).is_file()
    assert Path(result.patch_path).stat().st_size == 0
    notes = notes_text(result)
    assert "net effect on the worktree is empty" in notes
    markdown = result.render_markdown()
    assert "**Verdict: NO CHANGES" in markdown
    assert "**Verdict: REPRODUCED" not in markdown


def test_prepared_with_cleanup_keeps_worktree_with_note(tmp_path):
    repo = make_repo(tmp_path)
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=tmp_path / "work", keep=False)
    assert result.verdict == "prepared"
    assert result.worktree_kept is True
    assert Path(result.worktree).is_dir()
    assert "prepared worktree is always kept" in notes_text(result)


# ===========================================================================
# task-22: B-1R fix-ref test-support symmetry (replay on red), M-2
# pass-evidence opt-in, M-3 network/JSON errors, M-4/M-5 wording, n-2/n-3/n-4.
# ===========================================================================

AGENT_MODULE_LEVEL_TEST = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))\nfrom calc import add\n\nassert add(2, 3) == 5\n",
    encoding="utf-8",
)
print("wrote a module-level failing test")
'''

AGENT_HELPER_TEST = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "from tests.helpers import helper_ok\n\n\ndef test_issue():\n    assert helper_ok()\n",
    encoding="utf-8",
)
print("wrote a test importing tests.helpers")
'''

AGENT_FIXTURE_DATA_TEST = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "tests").mkdir(exist_ok=True)
(root / "tests" / "test_issue.py").write_text(
    "import pathlib\n\n\ndef test_issue():\n    data = pathlib.Path('tests/data/expected.txt').read_text(encoding='utf-8').strip()\n    assert data == '2'\n",
    encoding="utf-8",
)
print("wrote a test reading tests/data/expected.txt")
'''

CUSTOM_RUNNER_CMD = "python -c \"import calc, sys; sys.exit(0 if calc.add(2, 3) == 5 else 1)\" {tests}"
CUSTOM_RUNNER_ALWAYS_OK_CMD = "python -c \"import sys; sys.exit(0)\" {tests}"


# --- B-1R: fix-ref test-support files are replayed on the red side ------------------------


def test_fix_ref_tests_init_only_not_fix_verified(tmp_path):
    # Reviewer B-1R repro 1: fix commit only adds tests/__init__.py which patches calc.add.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "tests").mkdir()
    (repo / "tests" / "__init__.py").write_text(
        "import calc\n\ncalc.add = lambda a, b: a + b\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "test package patches calc; no source fix")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "return a - b" in git(repo, "show", fix + ":calc.py").stdout
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "passed"
    assert result.fix_red_test.evidence == "passed"
    notes = notes_text(result)
    assert "tests/__init__.py" in notes
    assert "test-side" in notes
    assert "passes without the source fix" in notes
    assert "failtopass verify" in notes
    markdown = result.render_markdown()
    assert "**Verdict: NOT REPRODUCED" in markdown
    assert "NOT REPRODUCED (test passes on the prepared commit once the fix ref's test-side changes are applied" in markdown
    assert "NOT REPRODUCED (the new test passed)" not in markdown
    assert "Red run with the fix ref's test-side changes" in markdown
    assert len(worktree_paths(repo)) == 2
    assert result.worktree_kept is True


def test_fix_ref_test_helper_only_not_fix_verified(tmp_path):
    # Reviewer B-1R repro 2: fix commit only flips tests/helpers.py; no source fix.
    repo = make_repo(tmp_path)
    add_committed_file(repo, "tests/helpers.py", "def helper_ok():\n    return False\n",
                       "base test helper")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "tests" / "helpers.py").write_text("def helper_ok():\n    return True\n",
                                               encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "test helper returns True; no source fix")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "return a - b" in git(repo, "show", fix + ":calc.py").stdout
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_HELPER_TEST),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.test is not None and result.test.status == "failed"
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None and result.fix_red_test.status == "passed"
    notes = notes_text(result)
    assert "tests/helpers.py" in notes
    assert "test-side" in notes
    assert "passes without the source fix" in notes
    assert len(worktree_paths(repo)) == 2


def test_fix_ref_test_fixture_data_only_not_fix_verified(tmp_path):
    # Reviewer B-1R repro 3: fix commit only changes tests/data/expected.txt.
    repo = make_repo(tmp_path)
    add_committed_file(repo, "tests/data/expected.txt", "1\n", "base fixture data")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    add_committed_file(repo, "tests/data/expected.txt", "2\n", "fixture data changes; no source fix")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "return a - b" in git(repo, "show", fix + ":calc.py").stdout
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_FIXTURE_DATA_TEST),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.test is not None and result.test.status == "failed"
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None and result.fix_red_test.status == "passed"
    notes = notes_text(result)
    assert "tests/data/expected.txt" in notes
    assert "test-side" in notes
    assert "passes without the source fix" in notes
    assert len(worktree_paths(repo)) == 2


def test_fix_ref_with_own_test_and_source_fix_accepted(tmp_path):
    # A normal fix commit that fixes source AND adds its own test must still be accepted: the
    # fix-ref test file is replayed on red, and the agent's test still fails there as a test failure.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_fix_own.py").write_text(
        "from calc import add\n\ndef test_fix_own():\n    assert add(4, 5) == 9\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix calc and add own test")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "reproduced"
    assert result.fix_verified is True
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "failed"
    assert result.fix_red_test.failure_kind == "test_failure"
    assert result.fix_test is not None and result.fix_test.status == "passed"
    notes = notes_text(result)
    assert "tests/test_fix_own.py" in notes
    assert "still fails there as a test failure" in notes
    assert "REPRODUCED AND FIX-VERIFIED" in result.render_markdown()
    assert len(worktree_paths(repo)) == 2


# --- M-1: legitimate fix refs touching harness/test-side/other paths are accepted ----------


def test_fix_ref_with_pyproject_bump_and_source_fix_accepted(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[project]\nname = \"calc\"\nversion = \"0.1.1\"\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix calc and bump pyproject")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "reproduced"
    assert result.fix_verified is True
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "failed"
    assert result.fix_red_test.failure_kind == "test_failure"
    notes = notes_text(result)
    assert "pyproject.toml" in notes
    assert "still fails there as a test failure" in notes


def test_fix_ref_with_docs_harness_files_and_source_fix_accepted(tmp_path):
    # docs/Makefile and docs/package.json match harness basenames; replaying them on red must not
    # over-reject a genuine source fix.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "Makefile").write_text("all:\n\techo docs\n", encoding="utf-8")
    (repo / "docs" / "package.json").write_text("{\"name\": \"docs\"}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix calc plus docs Makefile/package.json")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "reproduced"
    assert result.fix_verified is True
    notes = notes_text(result)
    assert "docs/Makefile" in notes
    assert "docs/package.json" in notes
    assert "still fails there as a test failure" in notes


def test_fix_ref_base_drift_harness_only_on_prepared_commit_accepted(tmp_path):
    # Prepared commit (main) added pyproject.toml; the fix branch forked before that and only
    # fixes calc.py. The fix ref's test-side state (no pyproject.toml) is replayed on red.
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-b", "fix")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix calc")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "main")
    (repo / "pyproject.toml").write_text(
        "[project]\nname = \"calc\"\nversion = \"0.2.0\"\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "main adds pyproject harness")
    prepared = git(repo, "rev-parse", "main").stdout.strip()
    assert prepared != fix
    result = reproduce(
        repo, issue=ISSUE, ref=prepared, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "reproduced"
    assert result.fix_verified is True
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "failed"
    assert result.fix_red_test.failure_kind == "test_failure"
    assert "pyproject.toml" in notes_text(result)
    assert "still fails there as a test failure" in notes_text(result)
    assert len(worktree_paths(repo)) == 2


def test_fix_ref_deleted_test_support_file_is_replayed(tmp_path):
    repo = make_repo(tmp_path)
    add_committed_file(repo, "tests/helpers.py", "def helper_ok():\n    return False\n",
                       "base helper")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "tests" / "helpers.py").unlink()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix calc and remove stale helper")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "reproduced"
    assert result.fix_verified is True
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "failed"
    assert result.fix_red_test.failure_kind == "test_failure"
    notes = notes_text(result)
    assert "tests/helpers.py" in notes
    assert "still fails there as a test failure" in notes


# --- M-2: pass-evidence opt-in for custom runners ------------------------------------------


def test_fix_ref_red_load_error_is_fix_unverified(tmp_path):
    # The fix ref adds a test-side conftest.py that imports a module which only exists at the fix
    # ref. With the fix ref's test-side changes applied to the prepared commit, the red run cannot
    # load; the green result is therefore not comparable and must not be FIX-VERIFIED.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "helper_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "conftest.py").write_text("import helper_mod\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix calc, add helper module and conftest import")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "fix_unverified"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "failed"
    assert result.fix_red_test.failure_kind in ("load_error", "environment_error")
    notes = notes_text(result)
    assert "tests/conftest.py" in notes
    assert "not comparable" in notes
    assert "failtopass verify" in notes
    assert "Red run with the fix ref's test-side changes" in result.render_markdown()


def test_fix_ref_custom_runner_python_script_opt_in(tmp_path):
    # A custom runner (python {tests}) with a module-level assertion: exit code 0 on the fixed
    # code, exit 1 on the buggy code. Without the opt-in there is no positive pass summary.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    common = dict(
        issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_MODULE_LEVEL_TEST),
        test_command="python {tests}", timeout=120, fix_ref=fix,
    )
    default = reproduce(repo, workdir=tmp_path / "work-default", **common)
    assert default.verdict == "fix_unverified"
    assert_not_fix_verified(default)
    opt_in = reproduce(repo, workdir=tmp_path / "work-optin", pass_evidence="exit-code", **common)
    assert opt_in.verdict == "reproduced"
    assert opt_in.fix_verified is True
    assert opt_in.fix_test is not None and opt_in.fix_test.status == "passed"
    assert opt_in.fix_test.evidence in ("exit_code_only", "summary_missing")
    assert "REPRODUCED AND FIX-VERIFIED" in opt_in.render_markdown()


def test_fix_ref_custom_runner_requires_pass_evidence_opt_in(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    common = dict(
        issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=CUSTOM_RUNNER_CMD, timeout=120, fix_ref=fix,
    )
    default = reproduce(repo, workdir=tmp_path / "work-default", **common)
    assert default.verdict == "fix_unverified"
    assert_not_fix_verified(default)
    assert default.fix_test is not None and default.fix_test.evidence in (
        "exit_code_only", "summary_missing",
    )
    assert default.fix_red_test is None  # fix ref changes source only

    opt_in = reproduce(repo, workdir=tmp_path / "work-optin", pass_evidence="exit-code", **common)
    assert opt_in.verdict == "reproduced"
    assert opt_in.fix_verified is True
    assert opt_in.fix_test is not None and opt_in.fix_test.status == "passed"
    assert opt_in.fix_test.evidence in ("exit_code_only", "summary_missing")
    assert "pass-evidence = exit-code" in notes_text(opt_in)
    assert "REPRODUCED AND FIX-VERIFIED" in opt_in.render_markdown()


def test_base_exit_zero_custom_runner_opt_in(tmp_path):
    repo = make_repo(tmp_path)
    common = dict(
        issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=CUSTOM_RUNNER_ALWAYS_OK_CMD, timeout=120,
    )
    default = reproduce(repo, workdir=tmp_path / "work-default", **common)
    assert default.verdict == "inconclusive"
    assert default.test is not None and default.test.evidence == "exit_code_only"
    assert "**Verdict: INCONCLUSIVE" in default.render_markdown()
    opt_in = reproduce(repo, workdir=tmp_path / "work-optin", pass_evidence="exit-code", **common)
    assert opt_in.verdict == "not_reproduced"
    assert opt_in.fix_verified is None
    assert opt_in.test is not None and opt_in.test.evidence == "exit_code_only"
    assert "**Verdict: NOT REPRODUCED (the new test passed)" in opt_in.render_markdown()


def test_cli_repro_config_pass_evidence_exit_code(tmp_path, capsys):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    config = (
        "test-command = 'python -c \"import calc, sys; sys.exit(0 if calc.add(2, 3) == 5 else 1)\" {tests}'\n"
        "pass-evidence = \"exit-code\"\n"
    )
    (repo / ".failtopass.toml").write_text(config, encoding="utf-8")
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir = tmp_path / "work"
    report_path = tmp_path / "report.json"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--ref", start, "--fix-ref", fix, "--workdir", str(workdir),
        "--agent-cmd", agent_cmd(tmp_path, AGENT_SOURCE), "--timeout", "120",
        "--json", str(report_path),
    ])
    out = capsys.readouterr().out
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert code == 0
    assert "REPRODUCED AND FIX-VERIFIED" in out
    assert data["verdict"] == "reproduced"
    assert data["fix_verified"] is True
    assert data["fix_red_test"] is None
    assert data["fix_test"]["evidence"] in ("exit_code_only", "summary_missing")


def test_invalid_pass_evidence_values_rejected(tmp_path, capsys):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    with pytest.raises(ReproError) as excinfo:
        reproduce(repo, issue=ISSUE, test_command=TEST_CMD, workdir=workdir,
                  pass_evidence="bogus")
    assert "pass-evidence" in str(excinfo.value)
    assert not workdir.exists()
    assert len(worktree_paths(repo)) == 1

    (repo / ".failtopass.toml").write_text(
        "test-command = \"python -m pytest -q {tests}\"\npass-evidence = \"bogus\"\n",
        encoding="utf-8",
    )
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir2 = tmp_path / "work2"
    code = main(["repro", "--issue-json", str(issue_path), "--repo", str(repo),
                 "--workdir", str(workdir2)])
    captured = capsys.readouterr()
    assert code == 2
    assert "Traceback" not in (captured.out + captured.err)
    assert "pass-evidence" in captured.err
    assert not workdir2.exists()


# --- M-3: network/JSON read errors are clean ReproErrors -----------------------------------


class FakeResponse:
    def __init__(self, payload=None, read_error=None):
        self.payload = payload
        self.read_error = read_error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        if self.read_error is not None:
            raise self.read_error
        return self.payload


NETWORK_ERROR_CASES = [
    ("timeout_open", TimeoutError("timed out"), None, None,
     "Could not read the GitHub API response"),
    ("timeout_read", None, None, TimeoutError("read timed out"),
     "Could not read the GitHub API response"),
    ("empty_body", None, b"", None, "not valid JSON"),
    ("html_body", None, b"<html>not json</html>", None, "not valid JSON"),
    ("bad_utf8", None, b"\xff\xfe\xfa", None, "not valid UTF-8"),
    ("urlerror", urllib.error.URLError("boom"), None, None, "Could not reach GitHub"),
    ("http404", urllib.error.HTTPError("https://api.github.com/x", 404, "Not Found", {}, None),
     None, None, "GitHub API returned 404"),
]


@pytest.mark.parametrize("name,open_error,payload,read_error,expected", NETWORK_ERROR_CASES)
def test_github_network_and_json_errors_are_clean(
    tmp_path, capsys, monkeypatch, name, open_error, payload, read_error, expected
):
    repo = make_repo(tmp_path)

    def fake_urlopen(request, timeout=None):
        if open_error is not None:
            raise open_error
        return FakeResponse(payload=payload, read_error=read_error)

    monkeypatch.setattr(repro_module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ReproError) as excinfo:
        repro_module.fetch_issue("acme", "calc", 1)
    assert expected in str(excinfo.value)

    workdir = tmp_path / "work"
    code = main([
        "repro", "https://github.com/acme/calc/issues/1", "--repo", str(repo),
        "--workdir", str(workdir), "--test-cmd", TEST_CMD,
    ])
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert code == 2
    assert "Traceback" not in combined
    assert "failtopass:" in captured.err
    assert expected in captured.err
    assert not workdir.exists()
    assert len(worktree_paths(repo)) == 1


# --- M-4: fix-ref-unchecked note wording ---------------------------------------------------


def test_fix_ref_unchecked_note_on_skipped_base(tmp_path):
    repo = make_repo(tmp_path)
    add_committed_file(repo, "conftest.py", SKIP_ALL_CONFTEST, "base skip-all harness")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work", fix_ref=fix,
    )
    assert result.verdict == "inconclusive"
    assert result.fix_ref == ""
    assert result.fix_test is None
    notes = notes_text(result)
    assert "Fix ref" in notes and "requested but not checked" in notes
    assert "did not run and pass" in notes
    assert "could not load on this commit" not in notes


def test_fix_ref_unchecked_note_on_resume_failure(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    assert first.verdict == "prepared"
    (repo / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "move main")
    result = reproduce(repo, issue=ISSUE, ref="main", agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir, fix_ref="HEAD")
    assert result.verdict == "error"
    notes = notes_text(result)
    assert "was prepared at" in notes
    assert ("Fix ref 'HEAD' was requested but not checked because preparing or resuming the "
            "worktree failed.") in notes
    assert "no worktree was prepared" not in notes
    assert Path(first.worktree).is_dir()


# --- M-5: committed non-test guidance reflects net-change semantics ------------------------


def test_committed_non_test_checkout_only_revert_certifies(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE,
                      agent_cmd=agent_cmd(tmp_path, AGENT_COMMITS_TEST_AND_SOURCE),
                      test_command=TEST_CMD, timeout=120, workdir=workdir)
    assert first.verdict == "non_test_changes"
    notes = notes_text(first)
    assert "restore those files to their prepared-commit content" in notes
    assert "checkout" in notes
    worktree = Path(first.worktree)
    env = os.environ.copy()
    env.update(GIT_ENV)
    subprocess.run(["git", "-C", str(worktree), "checkout", first.commit, "--", "calc.py"],
                   check=True, capture_output=True, env=env)
    # No reset: the agent commit is still HEAD, but changes are measured against the prepared commit.
    assert git(worktree, "rev-parse", "HEAD").stdout.strip() != first.commit
    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=120, workdir=workdir)
    assert second.verdict == "reproduced"
    assert second.changed_files == ["tests/test_issue.py"]
    assert second.test_files == ["tests/test_issue.py"]


# --- n-3/n-4: prepare cleanup of created ancestor dirs; issue error ordering ---------------


def test_failed_prepare_cleans_created_ancestor_dirs(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "newparent" / "nested" / "work"
    existing = tmp_path / "existing"
    existing.mkdir()
    workdir2 = existing / "created" / "work"

    def fail_state(*args, **kwargs):
        raise ReproError("simulated state write failure")

    monkeypatch.setattr(repro_module, "_write_state", fail_state)
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert result.verdict == "error"
    assert "simulated state write failure" in notes_text(result)
    assert not workdir.exists()
    assert not (tmp_path / "newparent").exists()
    assert len(worktree_paths(repo)) == 1

    result2 = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                        timeout=60, workdir=workdir2)
    assert result2.verdict == "error"
    assert existing.is_dir()
    assert not (existing / "created").exists()
    assert len(worktree_paths(repo)) == 1


def test_workdir_only_missing_issue_reported_before_missing_command(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "new" / "work"
    with pytest.raises(ReproError) as excinfo:
        reproduce(repo, workdir=workdir, test_command=None, timeout=60)
    assert "Provide an issue URL or a non-null issue JSON object file." in str(excinfo.value)
    assert not workdir.exists()
    assert not (tmp_path / "new").exists()
    assert len(worktree_paths(repo)) == 1


# ===========================================================================
# task-26: B-1G fix-ref red replay honors effective test-globs; round-3 minors.
# ===========================================================================

AGENT_CUSTOM_HELPER_TEST = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "checks").mkdir(exist_ok=True)
(root / "checks" / "add_check.py").write_text(
    "from helpers import helper_ok\n\n\ndef test_add():\n    assert helper_ok()\n",
    encoding="utf-8",
)
print("wrote checks/add_check.py importing helpers")
'''

AGENT_CUSTOM_DATA_TEST = r'''
import pathlib
root = pathlib.Path.cwd()
(root / "checks").mkdir(exist_ok=True)
(root / "checks" / "add_check.py").write_text(
    "import pathlib\n\n\ndef test_add():\n    data = pathlib.Path('checks/data/expected.txt').read_text(encoding='utf-8').strip()\n    assert data == '2'\n",
    encoding="utf-8",
)
print("wrote checks/add_check.py reading checks/data/expected.txt")
'''

CUSTOM_GLOB = ["checks/**"]


def _repo_with_checks_init_fix(tmp_path, fix_source=False):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    if fix_source:
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "checks").mkdir()
    (repo / "checks" / "__init__.py").write_text(
        "import calc\n\ncalc.add = lambda a, b: a + b\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add checks/__init__.py patch" + (" plus source fix" if fix_source else ""))
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, start, fix


def test_fix_ref_custom_glob_init_only_not_fix_verified(tmp_path):
    # B-1G repro: with --test-glob 'checks/**', checks/__init__.py monkeypatches calc; no source fix.
    repo, start, fix = _repo_with_checks_init_fix(tmp_path)
    assert "return a - b" in git(repo, "show", fix + ":calc.py").stdout
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_PATH),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=CUSTOM_GLOB, fix_ref=fix,
    )
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "passed"
    assert result.fix_red_test.evidence == "passed"
    assert result.test_files == ["checks/add_check.py"]
    assert result.test_globs == CUSTOM_GLOB
    notes = notes_text(result)
    assert "checks/__init__.py" in notes
    assert "test-side" in notes
    assert "passes without the source fix" in notes
    assert "effective test-globs selected fix-ref paths" in notes
    markdown = result.render_markdown()
    assert "NOT REPRODUCED (test passes on the prepared commit once the fix ref's test-side changes are applied" in markdown
    assert "FIX-VERIFIED" in notes
    assert "REPRODUCED AND FIX-VERIFIED" not in markdown
    assert len(worktree_paths(repo)) == 2


def test_fix_ref_custom_glob_helper_only_not_fix_verified(tmp_path):
    repo = make_repo(tmp_path)
    add_committed_file(repo, "checks/helpers.py", "def helper_ok():\n    return False\n",
                       "base checks helper")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "checks" / "helpers.py").write_text("def helper_ok():\n    return True\n",
                                               encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "checks helper flips; no source fix")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "return a - b" in git(repo, "show", fix + ":calc.py").stdout
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_HELPER_TEST),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=CUSTOM_GLOB, fix_ref=fix,
    )
    assert result.test is not None and result.test.status == "failed"
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None and result.fix_red_test.status == "passed"
    notes = notes_text(result)
    assert "checks/helpers.py" in notes
    assert "passes without the source fix" in notes
    assert len(worktree_paths(repo)) == 2


def test_fix_ref_custom_glob_data_only_not_fix_verified(tmp_path):
    repo = make_repo(tmp_path)
    add_committed_file(repo, "checks/data/expected.txt", "1\n", "base checks fixture data")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    add_committed_file(repo, "checks/data/expected.txt", "2\n",
                       "checks fixture data changes; no source fix")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "return a - b" in git(repo, "show", fix + ":calc.py").stdout
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_DATA_TEST),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=CUSTOM_GLOB, fix_ref=fix,
    )
    assert result.test is not None and result.test.status == "failed"
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None and result.fix_red_test.status == "passed"
    notes = notes_text(result)
    assert "checks/data/expected.txt" in notes
    assert "passes without the source fix" in notes


def test_fix_ref_custom_glob_init_plus_source_not_fix_verified(tmp_path):
    repo, start, fix = _repo_with_checks_init_fix(tmp_path, fix_source=True)
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_PATH),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=CUSTOM_GLOB, fix_ref=fix,
    )
    # The source fix is real, but the fix ref's test-side checks/__init__.py makes the test pass on
    # the prepared commit too, so the fix is not demonstrated by this test.
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None and result.fix_red_test.status == "passed"
    notes = notes_text(result)
    assert "checks/__init__.py" in notes
    assert "passes without the source fix" in notes


def test_fix_ref_custom_glob_source_only_fix_verified(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_PATH),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=CUSTOM_GLOB, fix_ref=fix,
    )
    assert result.verdict == "reproduced"
    assert result.fix_verified is True
    assert result.fix_red_test is None
    assert result.fix_test is not None and result.fix_test.status == "passed"
    assert result.test_files == ["checks/add_check.py"]
    assert "REPRODUCED AND FIX-VERIFIED" in result.render_markdown()


def test_fix_ref_custom_glob_conftest_skip_fix_unverified(tmp_path):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "checks").mkdir()
    (repo / "checks" / "conftest.py").write_text(SKIP_ALL_CONFTEST, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fix calc and add checks/conftest.py skip-all")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_PATH),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=CUSTOM_GLOB, fix_ref=fix,
    )
    assert result.verdict == "fix_unverified"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None
    assert result.fix_red_test.status == "passed"
    assert result.fix_red_test.evidence != "passed"
    notes = notes_text(result)
    assert "checks/conftest.py" in notes
    assert "not comparable" in notes


def test_fix_ref_cli_test_glob_flag_init_only_not_fix_verified(tmp_path, capsys):
    repo, start, fix = _repo_with_checks_init_fix(tmp_path)
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir = tmp_path / "work"
    report_path = tmp_path / "report.json"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--ref", start, "--fix-ref", fix, "--test-glob", "checks/**",
        "--test-cmd", TEST_CMD, "--workdir", str(workdir),
        "--agent-cmd", agent_cmd(tmp_path, AGENT_CUSTOM_PATH), "--timeout", "120",
        "--json", str(report_path),
    ])
    out = capsys.readouterr().out
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert code == 1
    assert "**Verdict: NOT REPRODUCED (" in out
    assert "NOT REPRODUCED (test passes on the prepared commit once the fix ref's test-side changes" in out
    assert "REPRODUCED AND FIX-VERIFIED" not in out
    assert data["verdict"] == "not_reproduced"
    assert data["test_globs"] == ["checks/**"]
    assert data["test_selection"] == "globs"
    assert data["test_files"] == ["checks/add_check.py"]
    assert data["fix_verified"] is False
    assert data["fix_red_test"]["status"] == "passed"
    assert data["fix_test"] is None


def test_fix_ref_cli_config_test_globs_init_only_not_fix_verified(tmp_path, capsys):
    repo, start, fix = _repo_with_checks_init_fix(tmp_path)
    (repo / ".failtopass.toml").write_text(
        "test-command = \"python -m pytest -q {tests}\"\n"
        "test-globs = [\"checks/**\"]\n",
        encoding="utf-8",
    )
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir = tmp_path / "work"
    report_path = tmp_path / "report.json"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--ref", start, "--fix-ref", fix, "--workdir", str(workdir),
        "--agent-cmd", agent_cmd(tmp_path, AGENT_CUSTOM_PATH), "--timeout", "120",
        "--json", str(report_path),
    ])
    out = capsys.readouterr().out
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert code == 1
    assert "REPRODUCED AND FIX-VERIFIED" not in out
    assert data["verdict"] == "not_reproduced"
    assert data["test_globs"] == ["checks/**"]
    assert data["test_selection"] == "globs"
    assert data["test_files"] == ["checks/add_check.py"]
    assert data["fix_verified"] is False
    assert data["fix_red_test"]["status"] == "passed"


def test_fix_ref_cli_config_test_globs_source_only_fix_verified(tmp_path, capsys):
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    (repo / ".failtopass.toml").write_text(
        "test-command = \"python -m pytest -q {tests}\"\n"
        "test-globs = [\"checks/**\"]\n",
        encoding="utf-8",
    )
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir = tmp_path / "work"
    report_path = tmp_path / "report.json"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--ref", start, "--fix-ref", fix, "--workdir", str(workdir),
        "--agent-cmd", agent_cmd(tmp_path, AGENT_CUSTOM_PATH), "--timeout", "120",
        "--json", str(report_path),
    ])
    out = capsys.readouterr().out
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert code == 0
    assert "REPRODUCED AND FIX-VERIFIED" in out
    assert data["verdict"] == "reproduced"
    assert data["fix_verified"] is True
    assert data["test_globs"] == ["checks/**"]
    assert data["test_files"] == ["checks/add_check.py"]
    assert data["fix_red_test"] is None


def test_fix_ref_narrow_glob_helper_boundary_documented(tmp_path):
    # Narrow glob checks/*_check.py selects checks/add_check.py but not checks/helpers.py. The
    # helper is not a selected test/harness path, so it is trusted as fix-side and not replayed;
    # the report must say so explicitly (documented trust boundary).
    repo = make_repo(tmp_path)
    add_committed_file(repo, "checks/helpers.py", "def helper_ok():\n    return False\n",
                       "base checks helper")
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "checks" / "helpers.py").write_text("def helper_ok():\n    return True\n",
                                               encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "checks helper flips; no source fix")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_CUSTOM_HELPER_TEST),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=["checks/*_check.py"], fix_ref=fix,
    )
    assert result.test_files == ["checks/add_check.py"]
    assert result.fix_red_test is None  # helper did not match the narrow glob -> no replay
    assert result.verdict == "reproduced"
    assert result.fix_verified is True
    notes = notes_text(result)
    assert "not replayed on the red side and remain trusted as fix-side changes: checks/helpers.py" in notes
    assert "Use a broader test-glob" in notes
    assert "REPRODUCED AND FIX-VERIFIED" in result.render_markdown()


def test_fix_ref_broad_glob_matching_source_is_conservative(tmp_path):
    # A broad glob such as *.py also matches fix-side production source (calc.py), which is then
    # replayed on red: the test passes there and the fix is conservatively reported as not
    # reproduced, with an explicit caveat. Use a narrower test-glob for fix checks.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    fix = add_fix_commit(repo)
    result = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work",
        test_globs=["*.py"], fix_ref=fix,
    )
    assert result.verdict == "not_reproduced"
    assert_not_fix_verified(result)
    assert result.fix_test is None
    assert result.fix_red_test is not None and result.fix_red_test.status == "passed"
    notes = notes_text(result)
    assert "calc.py" in notes
    assert "effective test-globs selected fix-ref paths that are not builtin test/harness files" in notes
    assert "conservatively reported as not reproduced" in notes
    assert "Use a narrower test-glob" in notes
    assert "NOT REPRODUCED (test passes on the prepared commit once the fix ref's test-side changes are applied" in result.render_markdown()


# --- round-3 feasible minors ---------------------------------------------------------------


def test_pass_evidence_persisted_in_state_and_resumed(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command="python {tests}",
                      timeout=60, workdir=workdir, pass_evidence="exit-code")
    assert first.verdict == "prepared"
    state = json.loads((workdir / STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["pass_evidence"] == "exit-code"
    write(Path(first.worktree), "tests/test_issue.py", "print('no failure here')\n")

    # Resume without an explicit/config pass-evidence: the state record applies.
    second = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command="python {tests}",
                       timeout=120, workdir=workdir)
    assert second.verdict == "not_reproduced"
    assert second.test is not None and second.test.evidence == "exit_code_only"
    assert "Using pass-evidence recorded in the work directory state: exit-code" in notes_text(second)

    # Working-tree config overrides the state record.
    (repo / ".failtopass.toml").write_text('pass-evidence = "summary"\n', encoding="utf-8")
    third = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command="python {tests}",
                      timeout=120, workdir=workdir)
    assert third.verdict == "inconclusive"
    assert "Using pass-evidence recorded in the work directory state" not in notes_text(third)
    assert third.test is not None and third.test.evidence == "exit_code_only"

    # Explicit argument overrides both config and state.
    fourth = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command="python {tests}",
                       timeout=120, workdir=workdir, pass_evidence="exit-code")
    assert fourth.verdict == "not_reproduced"


def test_invalid_state_pass_evidence_refused(tmp_path):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    first = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                      timeout=60, workdir=workdir)
    state_path = workdir / STATE_FILENAME
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["pass_evidence"] = "bogus"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert result.verdict == "error"
    assert "invalid 'pass_evidence' field" in notes_text(result)
    assert Path(first.worktree).is_dir()


def test_summary_allow_skipped_is_verify_only_hint(tmp_path, capsys):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "work"
    with pytest.raises(ReproError) as excinfo:
        reproduce(repo, issue=ISSUE, test_command=TEST_CMD, workdir=workdir,
                  pass_evidence="summary-allow-skipped")
    message = str(excinfo.value)
    assert "verify only" in message
    assert "--pass-evidence summary" in message
    assert not workdir.exists()

    (repo / ".failtopass.toml").write_text(
        "test-command = \"python -m pytest -q {tests}\"\n"
        "pass-evidence = \"summary-allow-skipped\"\n",
        encoding="utf-8",
    )
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir2 = tmp_path / "work2"
    code = main(["repro", "--issue-json", str(issue_path), "--repo", str(repo),
                 "--workdir", str(workdir2)])
    captured = capsys.readouterr()
    assert code == 2
    assert "Traceback" not in (captured.out + captured.err)
    assert "verify only" in captured.err
    assert not workdir2.exists()


def test_mkdir_partial_failure_cleans_created_ancestors(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    workdir = tmp_path / "deep" / "a" / "b" / "work"
    real_mkdir = Path.mkdir

    def flaky_mkdir(self, *args, **kwargs):
        if kwargs.get("parents"):
            real_mkdir(self.parent, parents=True, exist_ok=True)
        raise OSError("simulated mkdir failure")

    monkeypatch.setattr(Path, "mkdir", flaky_mkdir)
    result = reproduce(repo, issue=ISSUE, agent_cmd=None, test_command=TEST_CMD,
                       timeout=60, workdir=workdir)
    assert result.verdict == "error"
    assert "Could not create work directory" in notes_text(result)
    assert not workdir.exists()
    assert not (tmp_path / "deep").exists()
    assert len(worktree_paths(repo)) == 1

def test_malformed_config_falls_back_for_pass_evidence(tmp_path):
    # An unreadable working-tree config must not block explicit test-cmd/agent runs: pass-evidence
    # falls back to the state record / summary with a warning note; explicit pass_evidence skips
    # config reading entirely.
    repo = make_repo(tmp_path)
    start = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / ".failtopass.toml").write_text("this is not = [valid toml\n", encoding="utf-8")
    default = reproduce(
        repo, issue=ISSUE, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=TEST_CMD, timeout=120, workdir=tmp_path / "work-default",
    )
    assert default.verdict == "reproduced"
    assert "Could not read working-tree failtopass config for pass-evidence" in notes_text(default)
    assert "falling back to the recorded/default pass-evidence mode" in notes_text(default)

    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(repo, "add", "calc.py")
    git(repo, "commit", "-m", "fix calc")
    fix = git(repo, "rev-parse", "HEAD").stdout.strip()
    explicit = reproduce(
        repo, issue=ISSUE, ref=start, agent_cmd=agent_cmd(tmp_path, AGENT_SOURCE),
        test_command=CUSTOM_RUNNER_CMD, timeout=120, workdir=tmp_path / "work-explicit",
        fix_ref=fix, pass_evidence="exit-code",
    )
    assert explicit.verdict == "reproduced"
    assert explicit.fix_verified is True
    assert "Could not read working-tree failtopass config" not in notes_text(explicit)

def test_cli_malformed_config_with_explicit_test_cmd_works(tmp_path, capsys):
    repo = make_repo(tmp_path)
    (repo / ".failtopass.toml").write_text("this is not = [valid toml\n", encoding="utf-8")
    issue_path = tmp_path / "issue.json"
    issue_path.write_text(json.dumps(ISSUE), encoding="utf-8")
    workdir = tmp_path / "work"
    report_path = tmp_path / "report.json"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(workdir), "--test-cmd", TEST_CMD,
        "--agent-cmd", agent_cmd(tmp_path, AGENT_SOURCE), "--timeout", "120",
        "--json", str(report_path),
    ])
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert code == 0
    assert "Traceback" not in combined
    assert "ignoring unreadable working-tree config because --test-cmd was given" in captured.err
    assert data["verdict"] == "reproduced"
    assert any("Could not read working-tree failtopass config for pass-evidence" in note
               for note in data["notes"])

    # Without an explicit test command, a malformed working-tree config still errors cleanly.
    workdir2 = tmp_path / "work2"
    code2 = main(["repro", "--issue-json", str(issue_path), "--repo", str(repo),
                  "--workdir", str(workdir2)])
    captured2 = capsys.readouterr()
    assert code2 == 2
    assert "Traceback" not in (captured2.out + captured2.err)
    assert "failtopass:" in captured2.err
    assert not workdir2.exists()




