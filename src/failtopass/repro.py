from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import __version__
from .gitops import (
    add_worktree,
    apply_patch,
    build_test_command,
    is_test_path,
    list_worktree_changes,
    remove_worktree,
    rev_parse,
    run,
    truncate,
)
from .verify import RunResult, classify_failure, run_tests

ISSUE_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/(?:issues|pull)/(\d+)")


class ReproError(RuntimeError):
    """The reproduction could not be prepared or verified."""


def parse_issue_url(url):
    match = ISSUE_RE.match((url or "").strip())
    if not match:
        raise ReproError("Not a GitHub issue URL: %r" % (url,))
    return match.group(1), match.group(2), int(match.group(3))


def _api_get(url, token=None, timeout=30):
    headers = {"User-Agent": "failtopass", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        hint = " Set GITHUB_TOKEN if you hit the API rate limit." if exc.code in (403, 429) else ""
        raise ReproError("GitHub API returned %s %s.%s" % (exc.code, exc.reason, hint)) from exc
    except urllib.error.URLError as exc:
        raise ReproError("Could not reach GitHub: %s" % exc.reason) from exc


def fetch_issue(owner, repo, number, token=None):
    return _api_get("https://api.github.com/repos/%s/%s/issues/%d" % (owner, repo, number), token=token)


def issue_markdown(issue):
    labels = ", ".join(label.get("name", "") for label in (issue.get("labels") or []))
    author = (issue.get("user") or {}).get("login", "")
    lines = [
        "# Issue: " + (issue.get("title") or ""),
        "",
        "- author: " + author,
        "- labels: " + labels,
        "- url: " + (issue.get("html_url") or ""),
        "",
        (issue.get("body") or "").strip(),
        "",
    ]
    return "\n".join(lines)


PROMPT_TEMPLATE = """You are an expert software engineer reproducing a bug report in this repository.

{issue}

## Your goal
Produce a MINIMAL, DETERMINISTIC test that FAILS on this commit because of the reported bug.
Do NOT fix the bug. Do NOT change non-test source files.

## Rules
- Follow the repository's existing test conventions and helpers.
- Intended test command (the {tests} placeholder is replaced by the test files):
    {test_command}
- Prefer a test that runs offline and fast (no external services).
- Confirm the new test fails with a real test failure (assertion or wrong behaviour), not an
  environment or import error.
- You may add new test files or modify existing test files only. Test directories and test helpers
  are fine.
- Do not commit. Leave your changes in the working tree.

## Final report
End with a short summary containing:
1. The test file(s) you added or changed.
2. The exact command you ran.
3. Why the failure demonstrates the reported issue.
"""


@dataclass
class AgentRun:
    command: str
    exit_code: int
    status: str
    duration_s: float
    log_tail: str

    def to_dict(self):
        return asdict(self)


@dataclass
class ReproResult:
    verdict: str
    issue_url: str = ""
    issue_title: str = ""
    ref: str = ""
    commit: str = ""
    prompt_path: str = ""
    worktree: str = ""
    agent: AgentRun | None = None
    changed_files: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    test_command: str = ""
    test: RunResult | None = None
    notes: list[str] = field(default_factory=list)
    tool_version: str = __version__

    def to_dict(self):
        data = {
            "tool": "failtopass",
            "tool_version": __version__,
            "verdict": self.verdict,
            "issue_url": self.issue_url,
            "issue_title": self.issue_title,
            "ref": self.ref,
            "commit": self.commit,
            "prompt_path": self.prompt_path,
            "worktree": self.worktree,
            "agent": self.agent.to_dict() if self.agent else None,
            "changed_files": list(self.changed_files),
            "test_files": list(self.test_files),
            "test_command": self.test_command,
            "test": self.test.to_dict() if self.test else None,
            "notes": list(self.notes),
        }
        return data

    def render_markdown(self):
        labels = {
            "reproduced": "REPRODUCED (new test fails on this commit)",
            "prepared": "PREPARED (agent not run; prompt and worktree are ready)",
            "no_changes": "NO CHANGES (the agent did not write a test)",
            "not_reproduced": "NOT REPRODUCED (the new test passed)",
            "inconclusive": "INCONCLUSIVE (test could not load)",
            "non_test_changes": "REJECTED (agent changed non-test files)",
            "error": "ERROR (could not complete the reproduction)",
            "agent_timeout": "TIMEOUT (agent run exceeded the limit)",
        }
        lines = []
        lines.append("# failtopass reproduction report")
        lines.append("")
        lines.append("**Verdict: %s**" % labels.get(self.verdict, self.verdict))
        lines.append("")
        lines.append("- issue: " + (self.issue_url or "(local JSON)"))
        lines.append("- title: " + (self.issue_title or "(none)"))
        lines.append("- ref: %s (%s)" % (self.ref, self.commit or "?"))
        if self.prompt_path:
            lines.append("- prompt: " + self.prompt_path)
        if self.worktree:
            lines.append("- worktree: " + self.worktree)
        if self.agent:
            lines.append("- agent exit: %s (%s, %.1fs)" % (
                self.agent.exit_code, self.agent.status, self.agent.duration_s))
        lines.append("- changed files: " + (", ".join(self.changed_files) if self.changed_files else "(none)"))
        lines.append("- test files: " + (", ".join(self.test_files) if self.test_files else "(none)"))
        if self.test_command:
            lines.append("- test command: " + self.test_command)
        lines.append("")
        if self.agent and self.agent.log_tail.strip():
            lines.append("## Agent log (tail)")
            lines.append("")
            lines.append("~~~")
            lines.append(self.agent.log_tail.rstrip())
            lines.append("~~~")
            lines.append("")
        if self.test is not None:
            lines.append("## Test run on this commit")
            lines.append("")
            lines.append("- command: " + self.test.command)
            lines.append("- exit code: %s" % self.test.exit_code)
            lines.append("- status: " + self.test.status)
            if self.test.failure_kind:
                lines.append("- failure kind: " + self.test.failure_kind)
            lines.append("- duration: %.2fs" % self.test.duration_s)
            lines.append("")
            if self.test.output_tail.strip():
                lines.append("~~~")
                lines.append(self.test.output_tail.rstrip())
                lines.append("~~~")
                lines.append("")
        if self.notes:
            lines.append("## Notes")
            lines.append("")
            for note in self.notes:
                lines.append("- " + note)
            lines.append("")
        lines.append("---")
        lines.append("Generated by failtopass %s. No red, no green." % __version__)
        lines.append("")
        return "\n".join(lines)


def _token():
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def prepare(repo, issue_url=None, issue=None, ref="HEAD", workdir=None, test_command=None,
            test_globs=None, prompt_only=True):
    repo = Path(repo).resolve()
    result = ReproResult(verdict="error")
    if issue is None:
        if not issue_url:
            raise ReproError("Provide an issue URL or an issue JSON file.")
        owner, name, number = parse_issue_url(issue_url)
        issue = fetch_issue(owner, name, number, token=_token())
        issue_url = issue.get("html_url") or issue_url
    result.issue_url = issue_url or issue.get("html_url") or ""
    result.issue_title = issue.get("title") or ""

    workdir = Path(workdir).resolve() if workdir else Path(tempfile.mkdtemp(prefix="failtopass-repro-"))
    workdir.mkdir(parents=True, exist_ok=True)
    worktree = workdir / "repo"
    try:
        result.commit = rev_parse(repo, ref)
        add_worktree(repo, result.commit, worktree)
    except Exception as exc:  # noqa: BLE001
        result.notes.append(str(exc))
        return result
    result.ref = ref
    result.worktree = str(worktree)
    result.prompt_path = str(workdir / "prompt.md")

    cmd_hint = test_command or "python -m pytest -q {tests}"
    prompt = PROMPT_TEMPLATE.format(issue=issue_markdown(issue), test_command=cmd_hint, tests="{tests}")
    Path(result.prompt_path).write_text(prompt, encoding="utf-8")
    result.verdict = "prepared"
    return result


def reproduce(repo, issue_url=None, issue=None, ref="HEAD", agent_cmd=None, test_command=None,
              timeout=1800, workdir=None, test_globs=None, keep=False):
    repo = Path(repo).resolve()
    result = prepare(repo, issue_url=issue_url, issue=issue, ref=ref, workdir=workdir,
                     test_command=test_command, test_globs=test_globs)
    if result.verdict == "error":
        return result
    worktree = Path(result.worktree)
    workdir = worktree.parent

    if not agent_cmd:
        result.verdict = "prepared"
        result.notes.append(
            "No agent command was given. Run your coding agent with the prompt above inside the worktree, "
            "then re-run with --agent-cmd, or run the tests manually and verify them with failtopass verify."
        )
        return _finish(result, repo, worktree, workdir, True)

    prompt_file = result.prompt_path
    command = agent_cmd.replace("{prompt_file}", prompt_file).replace("{worktree}", str(worktree))
    env = {
        "FAILTOPASS_PROMPT_FILE": prompt_file,
        "FAILTOPASS_WORKTREE": str(worktree),
        "FAILTOPASS_ISSUE_URL": result.issue_url or "",
        # Do not hand repository tokens to an agent that is reading untrusted issue text.
        "GITHUB_TOKEN": "",
        "GH_TOKEN": "",
    }
    started = time.monotonic()
    try:
        proc = run(command, cwd=worktree, timeout=timeout, env=env)
        log = (proc.stdout or "") + (proc.stderr or "")
        status = "completed" if proc.returncode == 0 else "failed"
        code = proc.returncode
    except Exception as exc:  # noqa: BLE001
        if exc.__class__.__name__ == "TimeoutExpired":
            out = exc.stdout or ""
            err = exc.stderr or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            result.agent = AgentRun(command, 124, "timeout", round(time.monotonic() - started, 1),
                                    truncate(out + err, 8000))
            result.verdict = "agent_timeout"
            result.notes.append("The agent command timed out after %s seconds." % timeout)
            return _finish(result, repo, worktree, workdir, keep)
        out = getattr(exc, "stdout", "") or ""
        err = getattr(exc, "stderr", "") or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        result.notes.append("Agent command could not run: " + str(exc))
        result.agent = AgentRun(command, 127, "error", round(time.monotonic() - started, 1),
                                truncate(out + err, 8000))
        result.verdict = "error"
        return _finish(result, repo, worktree, workdir, keep)
    result.agent = AgentRun(command, code, status, round(time.monotonic() - started, 1), truncate(log, 8000))
    (workdir / "agent.log").write_text(log, encoding="utf-8")
    if code != 0:
        result.notes.append("The agent command exited with code %s; see the agent log in %s." % (code, workdir / "agent.log"))

    changed = list_worktree_changes(worktree)
    result.changed_files = changed
    if not changed:
        result.verdict = "no_changes"
        result.notes.append("The agent finished without adding or changing any files.")
        return _finish(result, repo, worktree, workdir, keep)

    def is_test(item):
        if test_globs:
            return is_test_path(item) or any(__import__("fnmatch").fnmatch(item, g) for g in test_globs)
        return is_test_path(item)

    non_tests = [item for item in changed if not is_test(item)]
    tests = [item for item in changed if is_test(item)]
    if non_tests:
        result.verdict = "non_test_changes"
        result.notes.append("The agent changed non-test files: " + ", ".join(non_tests))
        result.notes.append("Refusing to count this as a reproduction; restore them and keep only the test.")
        return _finish(result, repo, worktree, workdir, keep)
    if not tests:
        result.verdict = "no_changes"
        result.notes.append("Only non-test files were touched.")
        return _finish(result, repo, worktree, workdir, keep)
    result.test_files = tests

    if not test_command:
        result.verdict = "error"
        result.notes.append(
            "No test command configured. Add test-command to .failtopass.toml or pass --test-cmd "
            "(for example: pytest -q {tests})."
        )
        return _finish(result, repo, worktree, workdir, keep)

    command_line = build_test_command(test_command, tests)
    result.test_command = command_line
    test = run_tests(worktree, command_line, timeout)
    result.test = test
    if test.status == "passed":
        result.verdict = "not_reproduced"
        result.notes.append("The new test passed; it does not demonstrate the issue.")
    elif test.status == "timeout":
        result.verdict = "error"
        result.notes.append("The test run timed out.")
    elif test.failure_kind == "load_error":
        result.verdict = "inconclusive"
        result.notes.append("The test could not load (import/collection error).")
    else:
        result.verdict = "reproduced"
    return _finish(result, repo, worktree, workdir, keep)


def _finish(result, repo, worktree, workdir, keep):
    if not keep:
        remove_worktree(repo, worktree)
        result.worktree = ""
    return result
