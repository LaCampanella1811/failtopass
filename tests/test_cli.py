from __future__ import annotations

import json
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from failtopass import __version__
from failtopass.cli import _echo, _load_issue_json, build_parser, main
from failtopass.gitops import build_test_command

try:  # Python 3.11+
    import tomllib  # noqa: F401
    HAS_TOML = True
except ModuleNotFoundError:  # Python 3.10: TOML config is skipped without tomli
    try:
        import tomli  # noqa: F401
        HAS_TOML = True
    except ModuleNotFoundError:
        HAS_TOML = False

requires_toml = pytest.mark.skipif(
    not HAS_TOML, reason="TOML config needs Python 3.11+ (tomllib) or tomli; pass --test-cmd"
)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}

BASE_CONFIG = 'test-command = "python -m pytest -q {tests}"\n'
# A PR-supplied config that exits 1 on base and 0 on head without running any test.
MALICIOUS_CONFIG = (
    "test-command = \"python -c \\\"import pathlib,sys; "
    "sys.exit(0 if pathlib.Path('marker.txt').exists() else 1)\\\" {tests}\"\\n"
)
ALWAYS_OK_CONFIG = 'test-command = "python -c \\"import sys; sys.exit(0)\\""\n'
ALWAYS_FAIL_CONFIG = 'test-command = "python -c \\"import sys; sys.exit(3)\\""\n'
TEST_CMD = "python -m pytest -q {tests}"


def git(repo, *args):
    env = os.environ.copy()
    env.update(GIT_ENV)
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout


def write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def init_repo(tmp_path, files):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    for rel, text in files.items():
        write(repo, rel, text)
    base = commit(repo, "base")
    return repo, base


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_bytes(repo, rel, raw):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def git_commit(repo, message):
    """Commit the index as-is (used for hand-built symlink entries)."""
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def git_blob(repo, text):
    env = os.environ.copy()
    env.update(GIT_ENV)
    proc = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=text, capture_output=True, text=True, env=env, check=True,
    )
    return proc.stdout.strip()


ISSUE = {
    "title": "add() subtracts instead of adding",
    "body": "Calling add(2, 3) returns -1 but should return 5.",
    "html_url": "https://github.com/acme/calc/issues/1",
    "user": {"login": "tester"},
    "labels": [{"name": "bug"}],
}

AGENT_WRITES_TEST = (
    "import pathlib\n"
    "root = pathlib.Path.cwd()\n"
    "(root / 'tests').mkdir(exist_ok=True)\n"
    "(root / 'tests' / 'test_issue.py').write_text(\n"
    "    'from calc import add\\n\\n\\ndef test_issue():\\n    assert add(2, 3) == 5\\n',\n"
    "    encoding='utf-8',\n"
    ")\n"
)


def write_issue_json(tmp_path, bom=False):
    path = tmp_path / "issue.json"
    payload = json.dumps(ISSUE).encode("utf-8")
    path.write_bytes((b"\xef\xbb\xbf" + payload) if bom else payload)
    return path


def agent_command(tmp_path, source=AGENT_WRITES_TEST):
    script = tmp_path / "agent.py"
    script.write_text(source, encoding="utf-8")
    return '"%s" "%s"' % (sys.executable, script)


def test_version(capsys):
    assert main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_cli_proven(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "test_calc.py",
          "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "fix")

    code = main(["verify", "--repo", str(repo), "--base", base, "--test-cmd",
                 "python -m pytest -q {tests}", "--timeout", "120"])
    out = capsys.readouterr().out
    assert code == 0
    assert "PROVEN" in out


@requires_toml
def test_cli_verify_reads_config_from_base_ref(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        ".failtopass.toml": BASE_CONFIG + 'test-globs = ["checks/**"]\n',
    })
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, ".failtopass.toml", ALWAYS_OK_CONFIG + 'test-globs = ["docs/**"]\n')
    write(repo, "checks/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "head: change config and add a test under checks/")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 0
    assert "Verdict: PROVEN" in out
    assert data["verdict"] == "proven"
    assert data["test_files"] == ["checks/test_calc.py"]
    assert "pytest" in data["test_command"]
    assert "checks/test_calc.py" in data["test_command"]
    assert sorted(data["non_test_files"]) == [".failtopass.toml", "calc.py"]
    assert any("NOT applied to the base worktree" in note for note in data["notes"])


@requires_toml
def test_cli_verify_head_config_cannot_fabricate_verdict(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        ".failtopass.toml": BASE_CONFIG,
    })
    # The PR does not fix calc.py; it adds a marker file and a self-serving test command.
    write(repo, "marker.txt", "present only at head\n")
    write(repo, ".failtopass.toml", MALICIOUS_CONFIG)
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "head: malicious config plus marker and test, no fix")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 1
    assert "Verdict: PROVEN" not in out
    assert data["verdict"] == "head_failed"
    assert data["test_command"].startswith("python -m pytest")
    assert "marker" not in data["test_command"]


@requires_toml
def test_cli_verify_ignores_untracked_worktree_config(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "pyproject.toml": '[tool.failtopass]\n' + BASE_CONFIG,
    })
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "head: fix and add test")
    # Untracked local config: verify must read the base ref, not the working tree.
    write(repo, ".failtopass.toml", ALWAYS_OK_CONFIG + 'test-globs = ["docs/**"]\n')

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    capsys.readouterr()
    data = read_json(report_path)
    assert code == 0
    assert data["verdict"] == "proven"
    assert data["test_files"] == ["tests/test_calc.py"]
    assert data["test_command"] == build_test_command(TEST_CMD, ["tests/test_calc.py"])


def test_cli_verify_no_base_config_is_clear_error(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    # Head adds a malicious config, a marker file and a test; base has no config at all.
    write(repo, "marker.txt", "present only at head\n")
    write(repo, ".failtopass.toml", MALICIOUS_CONFIG)
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "head: add own config and marker, no base config")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 1
    assert data["verdict"] == "error"
    assert data["test_command"] == ""
    assert data["red"] is None and data["green"] is None
    assert "Verdict: PROVEN" not in out
    assert any("No test command configured at base" in note for note in data["notes"])
    assert any("--test-cmd" in note for note in data["notes"])


def test_cli_explicit_test_cmd_overrides_base_config(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        ".failtopass.toml": ALWAYS_FAIL_CONFIG,
    })
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "head: fix and add test")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--test-cmd", TEST_CMD,
                 "--json", str(report_path)])
    capsys.readouterr()
    data = read_json(report_path)
    assert code == 0
    assert data["verdict"] == "proven"
    assert data["test_command"] == build_test_command(TEST_CMD, ["tests/test_calc.py"])


@requires_toml
def test_cli_base_config_test_files_and_pyproject_harness(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "src/calc.py": "def add(a, b):\n    return a - b\n",
        "pyproject.toml": (
            "[tool.failtopass]\n"
            + BASE_CONFIG
            + 'test-files = ["verification/calc_checks.py"]\n'
        ),
    })
    write(repo, "src/calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "pyproject.toml", (
        "[tool.failtopass]\n"
        + BASE_CONFIG
        + 'test-files = ["verification/calc_checks.py"]\n'
        + "\n[tool.pytest.ini_options]\npythonpath = [\"src\"]\n"
    ))
    write(repo, "verification/calc_checks.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "head: fix, add pytest pythonpath config and a check under verification/")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 0
    assert "Verdict: PROVEN" in out
    assert data["verdict"] == "proven"
    assert data["test_files"] == ["verification/calc_checks.py"]
    assert data["harness_files"] == ["pyproject.toml"]
    assert "python -m pytest" in data["test_command"]


@requires_toml
def test_cli_deleted_test_file_is_no_tests(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        ".failtopass.toml": BASE_CONFIG,
    })
    (repo / "tests" / "test_calc.py").unlink()
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    commit(repo, "head: fix and delete the old test")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 0
    assert "NO TEST CHANGES" in out
    assert "Verdict: PROVEN" not in out
    assert data["verdict"] == "no_tests"
    assert data["red"] is None and data["green"] is None
    assert any("deleted" in note for note in data["notes"])
    assert main(["verify", "--repo", str(repo), "--base", base, "--fail-on-no-tests"]) == 1


def test_load_issue_json_accepts_utf8_bom(tmp_path):
    issue = {"title": "bug", "body": "body", "labels": []}
    path = tmp_path / "issue.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(issue).encode("utf-8"))
    assert _load_issue_json(path) == issue


def test_cli_repro_malformed_issue_json_is_clear_error(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    code = main(["repro", "--issue-json", str(bad), "--repo", str(repo)])
    captured = capsys.readouterr()
    assert code == 2
    assert "could not read issue JSON" in captured.err
    assert "Traceback" not in captured.err


# --- repro CLI wiring (keep/cleanup, config globs, resume, fix-ref) ---------------------


def test_cli_repro_bom_issue_json_keeps_worktree_by_default(tmp_path, capsys):
    repo, _base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    issue_path = write_issue_json(tmp_path, bom=True)
    workdir = tmp_path / "work"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(workdir), "--agent-cmd", agent_command(tmp_path),
        "--test-cmd", "python -m pytest -q {tests}", "--timeout", "120", "--keep",
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "REPRODUCED" in out
    assert (workdir / "repo").is_dir()
    assert (workdir / "prompt.md").is_file()
    assert (workdir / "changes.patch").is_file()
    assert (workdir / "agent.log").is_file()


def test_cli_repro_cleanup_removes_worktree_after_artifacts(tmp_path, capsys):
    repo, _base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    issue_path = write_issue_json(tmp_path)
    workdir = tmp_path / "work"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(workdir), "--agent-cmd", agent_command(tmp_path),
        "--test-cmd", "python -m pytest -q {tests}", "--timeout", "120", "--cleanup",
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "REPRODUCED" in out
    assert not (workdir / "repo").exists()
    assert (workdir / "changes.patch").is_file()
    assert (workdir / "agent.log").is_file()


def test_cli_repro_prepared_manual_certify_without_issue_args(tmp_path, capsys):
    repo, _base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    issue_path = write_issue_json(tmp_path)
    workdir = tmp_path / "work"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(workdir), "--test-cmd", "python -m pytest -q {tests}",
    ])
    capsys.readouterr()
    assert code == 0
    assert (workdir / "repo").is_dir()
    # A human (or agent) adds the failing test to the prepared worktree.
    tests_dir = workdir / "repo" / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "test_issue.py").write_text(
        "from calc import add\n\n\ndef test_issue():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"
    code2 = main([
        "repro", "--repo", str(repo), "--workdir", str(workdir),
        "--test-cmd", "python -m pytest -q {tests}", "--json", str(report_path),
    ])
    out = capsys.readouterr().out
    assert code2 == 0
    assert "REPRODUCED" in out
    assert read_json(report_path)["verdict"] == "reproduced"


@requires_toml
def test_cli_repro_passes_config_test_globs(tmp_path, capsys):
    repo, _base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        ".failtopass.toml": (
            'test-command = "python -m pytest -q {tests}"\n'
            'test-globs = ["verification/**"]\n'
        ),
    })
    agent = (
        "import pathlib\n"
        "root = pathlib.Path.cwd()\n"
        "(root / 'verification').mkdir(exist_ok=True)\n"
        "(root / 'verification' / 'calc_check.py').write_text(\n"
        "    'from calc import add\\n\\n\\ndef test_issue():\\n    assert add(2, 3) == 5\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
    )
    issue_path = write_issue_json(tmp_path)
    workdir = tmp_path / "work"
    report_path = tmp_path / "report.json"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(workdir), "--agent-cmd", agent_command(tmp_path, agent),
        "--timeout", "120", "--json", str(report_path),
    ])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 0
    assert "REPRODUCED" in out
    assert data["verdict"] == "reproduced"
    assert data["test_globs"] == ["verification/**"]
    assert data["test_files"] == ["verification/calc_check.py"]


def test_cli_repro_fix_ref_checks_green_half(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    fix = commit(repo, "fix add")
    issue_path = write_issue_json(tmp_path)
    workdir = tmp_path / "work"
    report_path = tmp_path / "report.json"
    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--ref", base, "--fix-ref", fix, "--workdir", str(workdir),
        "--agent-cmd", agent_command(tmp_path), "--test-cmd", "python -m pytest -q {tests}",
        "--timeout", "120", "--json", str(report_path),
    ])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 0
    assert data["verdict"] == "reproduced"
    assert data["fix_verified"] is True
    assert "FIX-VERIFIED" in out


# --- round-2 review: CLI behaviour ------------------------------------------------------


def test_cli_no_config_no_test_changes_is_no_tests(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    write(repo, "README.md", "docs only\n")
    commit(repo, "docs only, no config anywhere")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 0
    assert "NO TEST CHANGES" in out
    assert data["verdict"] == "no_tests"
    assert data["red"] is None and data["green"] is None
    assert main(["verify", "--repo", str(repo), "--base", base, "--fail-on-no-tests"]) == 1


@requires_toml
def test_cli_harness_only_change_is_no_tests_with_harness_report(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "conftest.py": "# base\n",
        ".failtopass.toml": BASE_CONFIG,
    })
    write(repo, "conftest.py", "# changed\n")
    commit(repo, "harness only")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    out = capsys.readouterr().out
    data = read_json(report_path)
    assert code == 0
    assert data["verdict"] == "no_tests"
    assert data["harness_files"] == ["conftest.py"]
    assert "- test harness files: `conftest.py`" in out
    assert any("only test-harness files changed" in note for note in data["notes"])


@requires_toml
def test_cli_malformed_base_config_with_explicit_test_cmd(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        ".failtopass.toml": "test-command = [broken\n",
    })
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "fix + test")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base,
                 "--test-cmd", TEST_CMD, "--json", str(report_path)])
    capsys.readouterr()
    data = read_json(report_path)
    assert code == 0
    assert data["verdict"] == "proven"
    assert any("Could not read failtopass config at base" in note for note in data["notes"])

    # Without an explicit command the malformed base config is a clear error.
    code2 = main(["verify", "--repo", str(repo), "--base", base])
    out2 = capsys.readouterr().out
    assert code2 == 1
    assert "Verdict: ERROR" in out2
    assert "could not parse .failtopass.toml at" in out2


@requires_toml
def test_cli_base_config_bom_is_loaded(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    write_bytes(repo, ".failtopass.toml", b"\xef\xbb\xbf" + BASE_CONFIG.encode("utf-8"))
    base = commit(repo, "base: config with UTF-8 BOM")
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "head: fix + test")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    capsys.readouterr()
    data = read_json(report_path)
    assert code == 0
    assert data["verdict"] == "proven"


@requires_toml
def test_cli_symlinked_base_config_is_dereferenced(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    write(repo, "calc.py", "def add(a, b):\n    return a - b\n")
    write(repo, "config/failtopass.toml", BASE_CONFIG)
    git(repo, "add", "-A")
    blob = git_blob(repo, "config/failtopass.toml")
    git(repo, "update-index", "--add", "--cacheinfo", "120000,%s,.failtopass.toml" % blob)
    base = git_commit(repo, "base with symlinked config")
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    git(repo, "add", "calc.py", "tests/test_calc.py")
    git_commit(repo, "head: fix + test")

    report_path = tmp_path / "report.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(report_path)])
    capsys.readouterr()
    data = read_json(report_path)
    assert code == 0
    assert data["verdict"] == "proven"
    assert data["test_command"].startswith("python -m pytest")


def test_cli_json_write_to_directory_is_clean_error(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    write(repo, "README.md", "docs only\n")
    commit(repo, "docs only")
    target = tmp_path / "report.json"
    target.mkdir()

    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(target)])
    captured = capsys.readouterr()
    assert code == 2
    assert "could not write report" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("raw", [b"null", b'"hello"', b"123", b'["a"]'])
def test_cli_issue_json_wrong_shape_is_clean_error(tmp_path, capsys, raw):
    repo = tmp_path / "repo"
    repo.mkdir()
    issue_path = tmp_path / "issue.json"
    issue_path.write_bytes(raw)

    code = main(["repro", "--issue-json", str(issue_path), "--repo", str(repo),
                 "--workdir", str(tmp_path / "work")])
    captured = capsys.readouterr()
    assert code == 2
    assert "issue JSON must be a JSON object" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "work" / "repo").exists()


def test_cli_empty_test_cmd_is_clear_error(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n"})
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "test only")
    report_path = tmp_path / "report.json"

    code = main(["verify", "--repo", str(repo), "--base", base, "--test-cmd", "",
                 "--json", str(report_path)])
    capsys.readouterr()
    data = read_json(report_path)
    assert code == 1
    assert data["verdict"] == "error"
    assert any("test command is empty" in note for note in data["notes"])


def test_cli_pass_evidence_flag_is_wired(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "runner.py": "import sys\nsys.exit(0)\n",
    })
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "test only, custom runner exits 0")
    runner_cmd = "python runner.py {tests}"

    strict_path = tmp_path / "strict.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--test-cmd", runner_cmd,
                 "--json", str(strict_path)])
    capsys.readouterr()
    strict = read_json(strict_path)
    assert code == 1
    assert strict["verdict"] == "inconclusive"
    assert strict["green"]["evidence"] == "exit_code_only"

    lenient_path = tmp_path / "lenient.json"
    code2 = main(["verify", "--repo", str(repo), "--base", base, "--test-cmd", runner_cmd,
                  "--pass-evidence", "exit-code", "--json", str(lenient_path)])
    capsys.readouterr()
    lenient = read_json(lenient_path)
    assert code2 == 1
    assert lenient["verdict"] == "not_proven"
    assert any("exit code alone" in note for note in lenient["notes"])


# --- round-3 review: CLI pass-evidence modes and repro wiring ---------------------------


def test_cli_pass_evidence_choices():
    parser = build_parser()
    verify_args = parser.parse_args(["verify", "--base", "main", "--pass-evidence", "summary-allow-skipped"])
    assert verify_args.pass_evidence == "summary-allow-skipped"
    repro_args = parser.parse_args(
        ["repro", "https://github.com/acme/calc/issues/1", "--pass-evidence", "exit-code"]
    )
    assert repro_args.pass_evidence == "exit-code"
    assert parser.parse_args(["repro", "url"]).pass_evidence is None


@requires_toml
def test_cli_mixed_skip_policy_flag(tmp_path, capsys):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        ".failtopass.toml": BASE_CONFIG,
    })
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "import pytest\nfrom calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\n"
          "@pytest.mark.skip(reason='not applicable')\ndef test_unrelated():\n    assert True\n")
    commit(repo, "fix + test with one pass and one skip")

    strict_path = tmp_path / "strict.json"
    code = main(["verify", "--repo", str(repo), "--base", base, "--json", str(strict_path)])
    capsys.readouterr()
    strict = read_json(strict_path)
    assert code == 1
    assert strict["verdict"] == "inconclusive"
    assert strict["green"]["evidence"] == "skipped"

    lenient_path = tmp_path / "lenient.json"
    code2 = main(["verify", "--repo", str(repo), "--base", base,
                  "--pass-evidence", "summary-allow-skipped", "--json", str(lenient_path)])
    capsys.readouterr()
    lenient = read_json(lenient_path)
    assert code2 == 0
    assert lenient["verdict"] == "proven"
    assert any("summary-allow-skipped" in note for note in lenient["notes"])


def test_cli_repro_passes_pass_evidence_and_fix_ref(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    issue_path = write_issue_json(tmp_path)
    captured = {}

    class FakeResult:
        verdict = "prepared"
        worktree = "/tmp/worktree"
        prompt_path = "/tmp/prompt.md"
        notes = []

        def render_markdown(self):
            return "**Verdict: PREPARED**\n"

        def to_dict(self):
            return {"verdict": "prepared"}

    def fake_reproduce(repo_arg, **kwargs):
        captured["repo"] = repo_arg
        captured.update(kwargs)
        return FakeResult()

    monkeypatch.setattr("failtopass.cli.reproduce", fake_reproduce)

    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(tmp_path / "work"), "--fix-ref", "fixref",
        "--pass-evidence", "exit-code",
    ])
    capsys.readouterr()
    assert code == 0
    assert captured["pass_evidence"] == "exit-code"
    assert captured["fix_ref"] == "fixref"

    captured.clear()
    code2 = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(tmp_path / "work2"),
    ])
    capsys.readouterr()
    assert code2 == 0
    # None lets reproduce() read pass-evidence from the working-tree config itself.
    assert captured["pass_evidence"] is None


# --- round-4: repro tolerates an unreadable working-tree config when --test-cmd is explicit --


class _FakePreparedResult:
    verdict = "prepared"
    worktree = "/tmp/worktree"
    prompt_path = "/tmp/prompt.md"
    notes = []

    def render_markdown(self):
        return "**Verdict: PREPARED**\n"

    def to_dict(self):
        return {"verdict": "prepared"}


@requires_toml
def test_cli_repro_unreadable_config_with_explicit_test_cmd(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    write(repo, ".failtopass.toml", "this is not = [valid toml\n")
    issue_path = write_issue_json(tmp_path)
    captured = {}

    def fake_reproduce(repo_arg, **kwargs):
        captured["repo"] = repo_arg
        captured.update(kwargs)
        return _FakePreparedResult()

    monkeypatch.setattr("failtopass.cli.reproduce", fake_reproduce)

    # Without --test-cmd the unreadable config is still an error (exit 2).
    code = main(["repro", "--issue-json", str(issue_path), "--repo", str(repo)])
    err = capsys.readouterr().err
    assert code == 2
    assert captured == {}
    assert "could not" in err

    # With --test-cmd, explicit flags win: config is ignored with a warning, pass-evidence stays
    # None so reproduce() can resolve it from state/summary.
    code2 = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(tmp_path / "work"), "--test-cmd", TEST_CMD,
    ])
    out2 = capsys.readouterr()
    assert code2 == 0
    assert "ignoring unreadable working-tree config because --test-cmd was given" in out2.err
    assert captured["test_command"] == TEST_CMD
    assert captured["pass_evidence"] is None
    assert captured["test_globs"] == []
    assert captured["timeout"] == 1800

    # An explicit --pass-evidence is passed through even with the unreadable config.
    captured.clear()
    code3 = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(tmp_path / "work2"), "--test-cmd", TEST_CMD,
        "--pass-evidence", "exit-code", "--timeout", "42",
    ])
    out3 = capsys.readouterr()
    assert code3 == 0
    assert "ignoring unreadable working-tree config" in out3.err
    assert captured["pass_evidence"] == "exit-code"
    assert captured["timeout"] == 42


@requires_toml
def test_cli_repro_malformed_test_globs_with_explicit_test_cmd(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    write(
        repo,
        ".failtopass.toml",
        'test-command = "python -m pytest -q {tests}"\ntest-globs = "tests/*.py"\ntimeout = 123\n',
    )
    issue_path = write_issue_json(tmp_path)
    captured = {}

    def fake_reproduce(repo_arg, **kwargs):
        captured["repo"] = repo_arg
        captured.update(kwargs)
        return _FakePreparedResult()

    monkeypatch.setattr("failtopass.cli.reproduce", fake_reproduce)

    # Malformed test-globs still errors when no explicit selection/command is given.
    code = main(["repro", "--issue-json", str(issue_path), "--repo", str(repo)])
    err = capsys.readouterr().err
    assert code == 2
    assert captured == {}
    assert "test-globs" in err

    # Explicit --test-cmd tolerates malformed test-globs; other config values (timeout) survive.
    code2 = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(tmp_path / "work"), "--test-cmd", TEST_CMD,
    ])
    out2 = capsys.readouterr()
    assert code2 == 0
    assert "ignoring malformed test-globs" in out2.err
    assert captured["test_command"] == TEST_CMD
    assert captured["test_globs"] == []
    assert captured["timeout"] == 123


# --- task-27: GBK console output + report files written before printing -----------------


REPO_ROOT = Path(__file__).resolve().parents[1]
NON_ASCII_MARKER = "\u2716"  # heavy multiplication X: not representable in GBK/CP936


def _cli_env_gbk():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "gbk"
    env.pop("PYTHONUTF8", None)
    src = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _run_cli(args, env):
    return subprocess.run(
        [sys.executable, "-m", "failtopass", *args],
        cwd=str(REPO_ROOT), env=env, capture_output=True,
    )


def _utf8_runner():
    """A custom runner writing UTF-8 non-ASCII bytes directly to stdout."""
    return (
        "import pathlib, sys\n"
        "out = sys.stdout.buffer\n"
        "fixed = 'fixed ' + chr(0x2714) + chr(10)\n"
        "bug = 'bug ' + chr(0x2716) + chr(10)\n"
        "if 'return a + b' in pathlib.Path('calc.py').read_text(encoding='utf-8'):\n"
        "    out.write(fixed.encode('utf-8'))\n"
        "    sys.exit(0)\n"
        "out.write(bug.encode('utf-8'))\n"
        "sys.exit(1)\n"
    )


def _fixed_calc_repo(tmp_path):
    repo, base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "runner.py": _utf8_runner(),
    })
    write(repo, "calc.py", "def add(a, b):\n    return a + b\n")
    write(repo, "tests/test_calc.py",
          "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    commit(repo, "fix + test; custom runner writes UTF-8 non-ASCII output")
    return repo, base


def test_cli_verify_gbk_console_prints_report_and_writes_artifacts(tmp_path):
    repo, base = _fixed_calc_repo(tmp_path)
    report_json = tmp_path / "report.json"
    report_md = tmp_path / "report.md"

    proc = _run_cli([
        "verify", "--repo", str(repo), "--base", base,
        "--test-cmd", "python runner.py {tests}", "--pass-evidence", "exit-code",
        "--timeout", "120", "--json", str(report_json), "--markdown", str(report_md),
    ], _cli_env_gbk())

    stdout = proc.stdout.decode("gbk", errors="replace")
    stderr = proc.stderr.decode("gbk", errors="replace")
    assert proc.returncode == 0, stderr
    assert "Traceback" not in stderr and "UnicodeEncodeError" not in stderr
    assert "Verdict: PROVEN" in stdout
    # GBK cannot encode the marker: the console gets a replacement character, not a traceback.
    assert "?" in stdout
    assert NON_ASCII_MARKER not in stdout
    data = read_json(report_json)
    assert data["verdict"] == "proven"
    assert NON_ASCII_MARKER in (data["red"]["output_tail"] or "")
    markdown = report_md.read_text(encoding="utf-8")
    assert "Verdict: PROVEN" in markdown
    assert NON_ASCII_MARKER in markdown


def test_cli_repro_gbk_console_writes_artifacts(tmp_path):
    repo, _base = init_repo(tmp_path, {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "runner.py": _utf8_runner(),
    })
    issue_path = write_issue_json(tmp_path)
    agent_src = (
        "import pathlib\n"
        "root = pathlib.Path.cwd()\n"
        "(root / 'tests').mkdir(exist_ok=True)\n"
        "(root / 'tests' / 'test_issue.py').write_text(\n"
        "    'from calc import add\\n\\n\\ndef test_issue():\\n    assert add(2, 3) == 5\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
    )
    workdir = tmp_path / "work"
    report_json = tmp_path / "repro.json"
    report_md = tmp_path / "repro.md"

    proc = _run_cli([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(workdir), "--agent-cmd", agent_command(tmp_path, agent_src),
        "--test-cmd", "python runner.py {tests}", "--timeout", "120",
        "--json", str(report_json), "--markdown", str(report_md),
    ], _cli_env_gbk())

    stdout = proc.stdout.decode("gbk", errors="replace")
    stderr = proc.stderr.decode("gbk", errors="replace")
    assert proc.returncode == 0, stderr
    assert "Traceback" not in stderr and "UnicodeEncodeError" not in stderr
    assert "REPRODUCED" in stdout
    assert "?" in stdout
    assert NON_ASCII_MARKER not in stdout
    data = read_json(report_json)
    assert data["verdict"] == "reproduced"
    markdown = report_md.read_text(encoding="utf-8")
    assert "REPRODUCED" in markdown
    assert NON_ASCII_MARKER in markdown


class _ExplodingStdout:
    encoding = "ascii"

    def write(self, text):
        raise UnicodeEncodeError("ascii", text, 0, len(text), "simulated console failure")

    def flush(self):
        pass


def test_cli_verify_reports_written_before_stdout_print_failure(tmp_path, monkeypatch):
    repo, base = _fixed_calc_repo(tmp_path)
    report_json = tmp_path / "report.json"
    report_md = tmp_path / "report.md"
    monkeypatch.setattr(sys, "stdout", _ExplodingStdout())

    code = main([
        "verify", "--repo", str(repo), "--base", base, "--test-cmd", TEST_CMD,
        "--json", str(report_json), "--markdown", str(report_md),
    ])

    # Printing fails even after the replacement fallback, but both artifacts were written first
    # and the verdict exit code is unchanged.
    assert code == 0
    assert read_json(report_json)["verdict"] == "proven"
    assert "Verdict: PROVEN" in report_md.read_text(encoding="utf-8")


def test_cli_repro_reports_written_before_stdout_print_failure(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    issue_path = write_issue_json(tmp_path)
    report_json = tmp_path / "repro.json"
    report_md = tmp_path / "repro.md"

    class FakeResult:
        verdict = "reproduced"
        notes = []

        def render_markdown(self):
            return "**Verdict: REPRODUCED**\n\n`" + NON_ASCII_MARKER + "`\n"

        def to_dict(self):
            return {"verdict": "reproduced", "title": "fix " + NON_ASCII_MARKER}

    monkeypatch.setattr("failtopass.cli.reproduce", lambda *a, **k: FakeResult())
    monkeypatch.setattr(sys, "stdout", _ExplodingStdout())

    code = main([
        "repro", "--issue-json", str(issue_path), "--repo", str(repo),
        "--workdir", str(tmp_path / "work"),
        "--json", str(report_json), "--markdown", str(report_md),
    ])

    assert code == 0
    assert read_json(report_json)["verdict"] == "reproduced"
    assert NON_ASCII_MARKER in report_md.read_text(encoding="utf-8")


def test_cli_gbk_stderr_replaces_unencodable_error_path(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    missing = tmp_path / (NON_ASCII_MARKER + " issue.json")

    proc = _run_cli([
        "repro", "--issue-json", str(missing), "--repo", str(repo),
        "--test-cmd", TEST_CMD,
    ], _cli_env_gbk())

    stderr = proc.stderr.decode("gbk", errors="replace")
    assert proc.returncode == 2
    assert "could not read issue JSON" in stderr
    assert "Traceback" not in stderr and "UnicodeEncodeError" not in stderr
    assert NON_ASCII_MARKER not in stderr


def test_echo_replaces_unencodable_characters_without_reconfigure():
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="gbk", errors="strict", newline="\n")
    _echo("verdict %s done" % NON_ASCII_MARKER, file=stream)
    stream.flush()
    assert buffer.getvalue().decode("gbk") == "verdict ? done\n"
