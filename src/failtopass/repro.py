from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import __version__
from .gitops import (
    add_worktree,
    build_test_command,
    is_harness_path,
    is_test_path,
    matches_test_selection,
    remove_worktree,
    run,
    truncate,
)
from .verify import (
    RunResult,
    escape_markdown_text,
    fenced_code,
    inline_code,
    run_tests,
)

ISSUE_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/(?:issues|pull)/(\d+)")

# Files kept in the repro work directory.
STATE_FILENAME = ".failtopass-repro.json"
PROMPT_FILENAME = "prompt.md"
AGENT_LOG_FILENAME = "agent.log"
PATCH_FILENAME = "changes.patch"

# Generated test/tooling caches are not agent source changes. Agents routinely run the test
# command (as the prompt asks) and a repo may lack a .gitignore for these; counting them would
# reject valid reproductions (and pollute changes.patch).
GENERATED_ARTIFACT_DIRS = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".hypothesis",
    ".tox",
    ".nox",
    ".eggs",
    ".cache",
    "htmlcov",
}
GENERATED_ARTIFACT_FILES = {".coverage", "coverage.xml"}
GENERATED_ARTIFACT_SUFFIXES = (".pyc", ".pyo", ".egg-info")

# How an exit-0 test run proves that tests passed. "summary" requires positive runner summary
# evidence; "exit-code" is the opt-in for custom runners (skipped/xfailed runs still never count).
PASS_EVIDENCE_MODES = ("summary", "exit-code")

# Fix-ref green confirmation: an exit code 0 is not enough if no test actually ran and passed
# (e.g. a skip/xfail/deselect-only run). These patterns recognize common runner summaries.
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PYTEST_SUMMARY_RE = re.compile(
    r"^(?P<body>.+?)\s+in\s+\d+(?:\.\d+)?s(?:\s*\([^)]*\))?$"
)
COUNT_TOKEN_RE = re.compile(
    r"\b(\d+)\s+(passed|failed|skipped|deselected|xfailed|xpassed|errors?|warnings?)\b",
    re.IGNORECASE,
)


class ReproError(RuntimeError):
    """The reproduction could not be prepared or verified."""


def _json_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "list"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _validate_timeout(timeout):
    if timeout is None:
        return 1800
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ReproError(
            "timeout must be a positive number of seconds (got %s: %r)"
            % (_json_type(timeout), timeout)
        )
    return timeout


def _normalize_test_globs(test_globs):
    if test_globs is None:
        return []
    if isinstance(test_globs, str) or not isinstance(test_globs, (list, tuple)):
        raise ReproError(
            "test-globs must be a list of glob strings (got %s)." % _json_type(test_globs)
        )
    globs = []
    for glob in test_globs:
        if not isinstance(glob, str) or not glob.strip():
            raise ReproError(
                "test-globs must contain non-empty strings (got %s)." % _json_type(glob)
            )
        globs.append(glob)
    return globs


def parse_issue_url(url):
    if not isinstance(url, str):
        raise ReproError("Not a GitHub issue URL: %r" % (url,))
    match = ISSUE_RE.match(url.strip())
    if not match:
        raise ReproError("Not a GitHub issue URL: %r" % (url,))
    return match.group(1), match.group(2), int(match.group(3))


def _issue_key_from_url(url):
    if not isinstance(url, str):
        return None
    match = ISSUE_RE.match(url.strip())
    if not match:
        return None
    return (match.group(1).lower(), match.group(2).lower(), int(match.group(3)))


def _api_get(url, token=None, timeout=30):
    headers = {"User-Agent": "failtopass", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:
        hint = " Set GITHUB_TOKEN if you hit the API rate limit." if exc.code in (403, 429) else ""
        raise ReproError("GitHub API returned %s %s.%s" % (exc.code, exc.reason, hint)) from exc
    except urllib.error.URLError as exc:
        raise ReproError("Could not reach GitHub: %s" % exc.reason) from exc
    except Exception as exc:  # noqa: BLE001  (timeouts, resets, incomplete reads, ...)
        raise ReproError("Could not read the GitHub API response: %s" % exc) from exc
    if isinstance(payload, (bytes, bytearray)):
        try:
            text = bytes(payload).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReproError(
                "GitHub API returned a response that was not valid UTF-8: %s" % exc
            ) from exc
    else:
        text = str(payload)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ReproError(
            "GitHub API returned a response that was not valid JSON: %s" % exc
        ) from exc


def fetch_issue(owner, repo, number, token=None):
    return _api_get("https://api.github.com/repos/%s/%s/issues/%d" % (owner, repo, number), token=token)


def _normalize_issue(issue):
    """Validate an issue payload (GitHub API or local JSON) and keep only prompt/identity fields.

    Raises ReproError with a clear message for wrong shapes/types, before any worktree is created.
    """
    if not isinstance(issue, dict):
        raise ReproError("The issue payload must be a JSON object (got %s)." % _json_type(issue))

    def text_field(name):
        value = issue.get(name)
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ReproError(
                "Issue field %r must be a string (got %s)." % (name, _json_type(value))
            )
        return value

    title = text_field("title")
    body = text_field("body")
    html_url = text_field("html_url")

    labels = []
    raw_labels = issue.get("labels")
    if raw_labels is not None:
        if not isinstance(raw_labels, list):
            raise ReproError(
                "Issue field 'labels' must be a list (got %s)." % _json_type(raw_labels)
            )
        for index, label in enumerate(raw_labels):
            if isinstance(label, str):
                labels.append({"name": label})
            elif isinstance(label, dict):
                name = label.get("name")
                if name is None:
                    name = ""
                if not isinstance(name, str):
                    raise ReproError(
                        "Issue label %d: 'name' must be a string (got %s)."
                        % (index, _json_type(name))
                    )
                labels.append({"name": name})
            else:
                raise ReproError(
                    "Issue label %d must be a string or an object with a string 'name' (got %s)."
                    % (index, _json_type(label))
                )

    login = ""
    user = issue.get("user")
    if user is not None:
        if not isinstance(user, dict):
            raise ReproError(
                "Issue field 'user' must be an object (got %s)." % _json_type(user)
            )
        raw_login = user.get("login")
        if raw_login is not None:
            if not isinstance(raw_login, str):
                raise ReproError(
                    "Issue field 'user.login' must be a string (got %s)." % _json_type(raw_login)
                )
            login = raw_login

    return {
        "title": title,
        "body": body,
        "html_url": html_url,
        "user": {"login": login},
        "labels": labels,
    }


def _issue_summary(issue):
    """Backwards-compatible name for the normalized issue record stored in state."""
    return _normalize_issue(issue or {})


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
- {test_selection}
- Prefer a test that runs offline and fast (no external services).
- Confirm the new test fails with a real test failure (assertion or wrong behaviour), not an
  environment or import error.
- You may add new test files or modify existing test files only. Only paths selected as test files
  above count: any other changed path (including root-level helpers/fixtures) is rejected as a
  non-test change. Put helper files inside a selected test path.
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
class _Changes:
    end_head: str = ""
    committed: list[str] = field(default_factory=list)
    working: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    start_is_ancestor: bool = True


@dataclass
class ReproResult:
    verdict: str
    issue_url: str = ""
    issue_title: str = ""
    ref: str = ""
    commit: str = ""
    end_commit: str = ""
    prompt_path: str = ""
    worktree: str = ""
    worktree_kept: bool = False
    reused: bool = False
    agent: AgentRun | None = None
    agent_log_path: str = ""
    patch_path: str = ""
    changed_files: list[str] = field(default_factory=list)
    committed_files: list[str] = field(default_factory=list)
    working_tree_files: list[str] = field(default_factory=list)
    ignored_files: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    test_globs: list[str] = field(default_factory=list)
    test_selection: str = ""
    test_command: str = ""
    test: RunResult | None = None
    fix_ref: str = ""
    fix_commit: str = ""
    fix_red_test: RunResult | None = None
    fix_test: RunResult | None = None
    fix_verified: bool | None = None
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
            "end_commit": self.end_commit,
            "prompt_path": self.prompt_path,
            "worktree": self.worktree,
            "worktree_kept": self.worktree_kept,
            "reused": self.reused,
            "agent": self.agent.to_dict() if self.agent else None,
            "agent_log_path": self.agent_log_path,
            "patch_path": self.patch_path,
            "changed_files": list(self.changed_files),
            "committed_files": list(self.committed_files),
            "working_tree_files": list(self.working_tree_files),
            "ignored_files": list(self.ignored_files),
            "test_files": list(self.test_files),
            "test_globs": list(self.test_globs),
            "test_selection": self.test_selection,
            "test_command": self.test_command,
            "test": self.test.to_dict() if self.test else None,
            "fix_ref": self.fix_ref,
            "fix_commit": self.fix_commit,
            "fix_red_test": self.fix_red_test.to_dict() if self.fix_red_test else None,
            "fix_test": self.fix_test.to_dict() if self.fix_test else None,
            "fix_verified": self.fix_verified,
            "notes": list(self.notes),
        }
        return data

    def _label(self):
        if self.verdict == "reproduced" and self.fix_verified:
            return LABELS["reproduced_fix_verified"]
        if (
            self.verdict == "not_reproduced"
            and self.fix_red_test is not None
            and self.fix_red_test.status == "passed"
            and self.test is not None
            and self.test.status == "failed"
        ):
            # The base run failed, but the test passed once the fix ref's test-side changes were
            # applied to the prepared commit: say so instead of claiming "the new test passed".
            return LABELS["not_reproduced_red_replay"]
        return LABELS.get(self.verdict, self.verdict)

    def render_markdown(self):
        lines = []
        lines.append("# failtopass reproduction report")
        lines.append("")
        lines.append("**Verdict: %s**" % self._label())
        lines.append("")
        lines.append("- issue: " + inline_code(self.issue_url or "(local JSON)"))
        lines.append("- title: " + escape_markdown_text(self.issue_title or "(none)"))
        lines.append("- ref: %s (%s)" % (inline_code(self.ref or "?"), self.commit or "?"))
        if self.end_commit:
            lines.append("- worktree HEAD: " + self.end_commit)
        if self.prompt_path:
            lines.append("- prompt: " + inline_code(self.prompt_path))
        if self.worktree:
            lines.append("- worktree: " + inline_code(self.worktree)
                         + ("" if self.worktree_kept else " (removed)"))
        elif self.patch_path or self.agent_log_path:
            lines.append("- worktree: (removed; artifacts kept in the work directory)")
        if self.agent_log_path:
            lines.append("- agent log: " + inline_code(self.agent_log_path))
        if self.patch_path:
            lines.append("- change patch: " + inline_code(self.patch_path))
        if self.agent:
            lines.append("- agent exit: %s (%s, %.1fs)" % (
                self.agent.exit_code, self.agent.status, self.agent.duration_s))
        if self.test_globs:
            lines.append("- test selection: globs replace built-in patterns: "
                         + ", ".join(inline_code(g) for g in self.test_globs))
        else:
            lines.append("- test selection: built-in test naming patterns")
        lines.append("- changed files: " + (", ".join(inline_code(f) for f in self.changed_files)
                                             if self.changed_files else "(none)"))
        if self.committed_files:
            lines.append("- committed changes: " + ", ".join(inline_code(f) for f in self.committed_files))
        if self.working_tree_files:
            lines.append("- working-tree changes: "
                         + ", ".join(inline_code(f) for f in self.working_tree_files))
        if self.ignored_files:
            lines.append("- ignored generated artifacts: "
                         + ", ".join(inline_code(f) for f in self.ignored_files))
        lines.append("- test files: " + (", ".join(inline_code(f) for f in self.test_files)
                                          if self.test_files else "(none)"))
        if self.test_command:
            lines.append("- test command: " + inline_code(self.test_command))
        lines.append("")
        if self.agent and self.agent.log_tail.strip():
            lines.append("## Agent log (tail)")
            lines.append("")
            lines.extend(fenced_code(self.agent.log_tail.rstrip()).split("\n"))
            lines.append("")
        if self.test is not None:
            lines.append("## Test run on this commit")
            lines.append("")
            lines.extend(_render_test_run(self.test))
        if (
            self.fix_ref
            or self.fix_test is not None
            or self.fix_red_test is not None
            or self.fix_verified is not None
        ):
            lines.append("## Fix check")
            lines.append("")
            lines.append("- fix ref: %s (%s)" % (inline_code(self.fix_ref or "?"), self.fix_commit or "?"))
            if self.fix_verified is True:
                lines.append("- result: tests ran and passed at the fix ref")
            elif self.fix_verified is False:
                lines.append("- result: the new test was not verified at the fix ref")
            lines.append("")
            if self.fix_red_test is not None:
                lines.append("### Red run with the fix ref's test-side changes applied to this commit")
                lines.append("")
                lines.extend(_render_test_run(self.fix_red_test))
            if self.fix_test is not None:
                lines.extend(_render_test_run(self.fix_test))
        if self.notes:
            lines.append("## Notes")
            lines.append("")
            for note in self.notes:
                lines.append("- " + escape_markdown_text(note))
            lines.append("")
        lines.append("---")
        lines.append("Generated by failtopass %s. No red, no green." % __version__)
        lines.append("")
        return "\n".join(lines)


LABELS = {
    "reproduced": "REPRODUCED (new test fails on this commit)",
    "reproduced_fix_verified": (
        "REPRODUCED AND FIX-VERIFIED (new test fails on this commit and passes at the fix ref)"
    ),
    "prepared": "PREPARED (agent not run; prompt and worktree are ready)",
    "no_changes": "NO CHANGES (the agent did not write a test)",
    "not_reproduced": "NOT REPRODUCED (the new test passed)",
    "not_reproduced_red_replay": (
        "NOT REPRODUCED (test passes on the prepared commit once the fix ref's test-side changes are "
        "applied; the failure is not from the source fix)"
    ),
    "inconclusive": "INCONCLUSIVE (test could not load, or did not run and pass)",
    "non_test_changes": "REJECTED (agent changed non-test files)",
    "error": "ERROR (could not complete the reproduction)",
    "agent_timeout": "TIMEOUT (agent run exceeded the limit)",
    "fix_failed": "NOT VERIFIED AGAINST FIX (test fails on this commit and still fails at the fix ref)",
    "fix_unverified": (
        "FIX CHECK INCONCLUSIVE (test fails on this commit, but the fix ref could not be validated)"
    ),
}


def _token():
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------
# Untrusted text (issue title/URL, agent-owned file names, test output, notes) is rendered with
# the same helpers as verify: code spans/blocks whose delimiters are computed from the content,
# and Markdown-escaped notes. Trusted verdicts and SHAs stay outside.

def _render_test_run(result):
    lines = []
    lines.append("- command: " + inline_code(result.command))
    lines.append("- exit code: %s" % result.exit_code)
    lines.append("- status: " + result.status)
    if result.failure_kind:
        lines.append("- failure kind: " + result.failure_kind)
    lines.append("- duration: %.2fs" % result.duration_s)
    lines.append("")
    if result.output_tail.strip():
        lines.extend(fenced_code(result.output_tail.rstrip()).split("\n"))
    else:
        lines.append("(no output)")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# Git helpers (byte-safe, quoting-safe; local to repro so behavior is stable)
# ---------------------------------------------------------------------------

def _git_bytes(repo, *args, env=None, input_bytes=None, timeout=180):
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        input=input_bytes,
        env=full_env,
        timeout=timeout,
    )


def _decode_error(proc):
    raw = proc.stderr or proc.stdout or b""
    return raw.decode("utf-8", "replace").strip()[:800]


def _rev_parse(repo, ref):
    proc = _git_bytes(repo, "rev-parse", "--verify", str(ref) + "^{commit}")
    if proc.returncode != 0:
        raise ReproError("Could not resolve %r in %s: %s" % (ref, repo, _decode_error(proc)))
    return proc.stdout.decode("ascii", "replace").strip()


def _split_z(raw):
    return [os.fsdecode(item) for item in raw.split(b"\0") if item]


def _parse_status_z(raw):
    """Parse `git status --porcelain=v1 -z -uall`; keep both sides of renames/copies."""
    items = raw.split(b"\0")
    paths = []
    index = 0
    while index < len(items):
        entry = items[index]
        index += 1
        if not entry or len(entry) < 4:
            continue
        status = entry[:2]
        paths.append(os.fsdecode(entry[3:]))
        if b"R" in status or b"C" in status:
            if index < len(items) and items[index]:
                paths.append(os.fsdecode(items[index]))
            index += 1
    return paths


def _is_generated_artifact(path):
    """True for tooling/test caches that are not meaningful agent changes."""
    normalized = str(path).replace("\\", "/")
    parts = normalized.split("/")
    if any(part in GENERATED_ARTIFACT_DIRS for part in parts[:-1]):
        return True
    if any(part.endswith(".egg-info") for part in parts[:-1]):
        return True
    name = parts[-1]
    if name in GENERATED_ARTIFACT_FILES or name.startswith(".coverage."):
        return True
    if name.endswith(GENERATED_ARTIFACT_SUFFIXES):
        return True
    return name.startswith("junit") and name.endswith(".xml")


def _diff_names(repo, base, head):
    proc = _git_bytes(
        repo, "-c", "core.quotepath=false", "diff", "--name-only", "-z", "--no-renames", base, head
    )
    if proc.returncode != 0:
        raise ReproError(
            "git diff failed while comparing %s and %s: %s" % (base, head, _decode_error(proc))
        )
    return _split_z(proc.stdout)


def _collect_changes(worktree, start_commit):
    """Changes that actually distinguish the final worktree from the prepared commit.

    `changed` is the NET change (worktree vs prepared commit: tracked changes including committed
    ones, plus untracked non-ignored files), so a path that was committed and then reverted in the
    worktree is not reported as a change and cannot be certified. `committed` and `working` are
    kept separately for transparency (raw commit range / status vs HEAD).
    """
    end_head = _rev_parse(worktree, "HEAD")
    raw_committed = []
    if end_head != start_commit:
        raw_committed = _diff_names(worktree, start_commit, end_head)
    proc = _git_bytes(
        worktree, "-c", "core.quotepath=false", "status", "--porcelain=v1", "-z", "-uall",
    )
    if proc.returncode != 0:
        raise ReproError("git status failed while listing worktree changes: " + _decode_error(proc))
    raw_working = _parse_status_z(proc.stdout)
    proc = _git_bytes(
        worktree, "-c", "core.quotepath=false", "diff", "--name-only", "-z", "--no-renames",
        start_commit,
    )
    if proc.returncode != 0:
        raise ReproError("git diff failed while listing net worktree changes: " + _decode_error(proc))
    raw_net_tracked = _split_z(proc.stdout)
    proc = _git_bytes(
        worktree, "-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard", "-z",
    )
    if proc.returncode != 0:
        raise ReproError("git ls-files failed while listing untracked files: " + _decode_error(proc))
    raw_untracked = _split_z(proc.stdout)

    raw_all = raw_committed + raw_working + raw_net_tracked + raw_untracked
    ignored = sorted({item for item in raw_all if _is_generated_artifact(item)})
    committed = sorted({item for item in raw_committed if not _is_generated_artifact(item)})
    working = sorted({item for item in raw_working if not _is_generated_artifact(item)})
    net_tracked = [item for item in raw_net_tracked if not _is_generated_artifact(item)]
    untracked = [item for item in raw_untracked if not _is_generated_artifact(item)]
    changed = sorted(set(net_tracked) | set(untracked))
    start_is_ancestor = True
    if end_head != start_commit:
        ancestor = _git_bytes(worktree, "merge-base", "--is-ancestor", start_commit, end_head)
        start_is_ancestor = ancestor.returncode == 0
    return _Changes(
        end_head=end_head,
        committed=committed,
        working=working,
        changed=changed,
        ignored=ignored,
        start_is_ancestor=start_is_ancestor,
    )


def _tree_files(repo, commit):
    proc = _git_bytes(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", commit)
    if proc.returncode != 0:
        raise ReproError("git ls-tree failed while reading %s: %s" % (commit, _decode_error(proc)))
    return set(_split_z(proc.stdout))


def _start_tree_files(worktree, start_commit):
    return _tree_files(worktree, start_commit)


def _build_changes_patch(worktree, start_commit, workdir, files):
    """Diff from the prepared commit to the final worktree state for the changed files.

    Uses a temporary index seeded with the prepared commit and stages only the
    changed (non-generated) paths, so untracked files are included and committed agent
    changes are captured by the worktree state. Literal pathspecs keep file names with
    glob/brace characters intact.
    """
    if not files:
        return b""
    start_files = _start_tree_files(worktree, start_commit)
    patch_files = [
        item for item in files
        if item in start_files or os.path.lexists(worktree / item)
    ]
    if not patch_files:
        return b""
    index_path = Path(workdir) / ".failtopass-repro.index"
    env = {"GIT_INDEX_FILE": str(index_path), "GIT_LITERAL_PATHSPECS": "1"}
    try:
        if index_path.exists():
            index_path.unlink()
        steps = (
            ("read-tree", ("read-tree", start_commit)),
            ("add", ("add", "-A", "--", *patch_files)),
            ("diff", ("diff", "--cached", "--binary", "--no-color", start_commit, "--", *patch_files)),
        )
        output = b""
        for label, args in steps:
            proc = _git_bytes(worktree, *args, env=env)
            if proc.returncode != 0:
                raise ReproError("git %s failed while building %s: %s"
                                 % (label, PATCH_FILENAME, _decode_error(proc)))
            output = proc.stdout
        return output
    finally:
        try:
            if index_path.exists():
                index_path.unlink()
        except OSError:
            pass


def _worktree_registered(repo, worktree):
    target = Path(worktree).resolve()
    proc = _git_bytes(repo, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        return False
    listed = False
    for raw in proc.stdout.splitlines():
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("worktree "):
            continue
        candidate = line[len("worktree "):]
        try:
            if Path(candidate).resolve() == target:
                listed = True
                break
        except OSError:
            continue
    if not listed:
        return False
    top = _git_bytes(worktree, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return False
    try:
        return Path(top.stdout.decode("utf-8", "replace").strip()).resolve() == target
    except OSError:
        return False


def _path_is_within(path, parent):
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


# ---------------------------------------------------------------------------
# Work directory state / artifacts
# ---------------------------------------------------------------------------

def _state_path(workdir):
    return Path(workdir) / STATE_FILENAME


def _read_state(workdir):
    path = _state_path(workdir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ReproError("Could not read work directory state %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict) or data.get("kind") != "repro":
        raise ReproError(
            "Work directory state %s is not a failtopass repro state file; refusing to reuse it." % path
        )
    for name in ("repo", "worktree", "commit"):
        value = data.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ReproError(
                "Work directory state %s has an invalid %r field; refusing to reuse it." % (path, name)
            )
    for name in ("ref", "issue_url", "issue_title", "test_command", "pass_evidence"):
        value = data.get(name)
        if value is not None and not isinstance(value, str):
            raise ReproError(
                "Work directory state %s has an invalid %r field; refusing to reuse it." % (path, name)
            )
    if data.get("pass_evidence") is not None and data["pass_evidence"] not in PASS_EVIDENCE_MODES:
        raise ReproError(
            "Work directory state %s has an invalid 'pass_evidence' field; refusing to reuse it." % path
        )
    if data.get("test_command") is not None and not data["test_command"].strip():
        raise ReproError(
            "Work directory state %s has an empty 'test_command' field; refusing to reuse it." % path
        )
    globs = data.get("test_globs")
    if globs is not None:
        if not isinstance(globs, list) or any(
            not isinstance(item, str) or not item.strip() for item in globs
        ):
            raise ReproError(
                "Work directory state %s has an invalid 'test_globs' field; refusing to reuse it." % path
            )
    if data.get("issue") is not None:
        try:
            data["issue"] = _normalize_issue(data["issue"])
        except ReproError as exc:
            raise ReproError(
                "Work directory state %s has an invalid issue record: %s" % (path, exc)
            ) from exc
    return data


def _save_state(workdir, state):
    path = _state_path(workdir)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise ReproError("Could not write work directory state %s: %s" % (path, exc)) from exc
    return path


def _write_state(workdir, repo, ref, commit, worktree, issue_url, issue_title, issue, test_command,
                 test_globs, pass_evidence="summary"):
    state = {
        "tool": "failtopass",
        "tool_version": __version__,
        "kind": "repro",
        "repo": str(repo),
        "ref": ref,
        "commit": commit,
        "worktree": str(worktree),
        "issue_url": issue_url,
        "issue_title": issue_title,
        "issue": _issue_summary(issue),
        "test_command": test_command,
        "test_globs": list(test_globs or []),
        "pass_evidence": pass_evidence or "summary",
    }
    return _save_state(workdir, state)


def _write_agent_log(result, workdir, log):
    path = Path(workdir) / AGENT_LOG_FILENAME
    try:
        path.write_text(log or "", encoding="utf-8")
    except OSError as exc:
        result.notes.append("Could not write the agent log %s: %s" % (path, exc))
        result.agent_log_path = ""
        return None
    result.agent_log_path = str(path)
    return path


def _write_change_artifact(result, worktree, workdir, start_commit):
    patch_path = Path(workdir) / PATCH_FILENAME
    try:
        patch = _build_changes_patch(worktree, start_commit, workdir, result.changed_files)
        patch_path.write_bytes(patch)
    except Exception as exc:  # noqa: BLE001
        result.notes.append("Could not write the change patch artifact %s: %s" % (patch_path, exc))
        result.patch_path = ""
        return None
    result.patch_path = str(patch_path)
    return patch_path


def _patch_artifact_saved(result):
    """True when changes.patch exists and is non-empty (safe to delete the worktree after a run)."""
    if not result.patch_path:
        return False
    path = Path(result.patch_path)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _append_workdir_location_note(result, repo, workdir):
    if _path_is_within(workdir, repo):
        result.notes.append(
            "The work directory %s is inside the target repository %s. Its files, including the worktree "
            "at %s, will appear as untracked files in that repository unless ignored; prefer a --workdir "
            "outside the repository or add it to .gitignore." % (workdir, repo, Path(workdir) / "repo")
        )


def _build_prompt(issue, test_command, test_globs):
    if test_globs:
        selection = (
            "Test selection for this run: only changed files matching these test globs count as test "
            "files: " + ", ".join("`%s`" % glob for glob in test_globs) + ". Any other changed file is "
            "rejected as a non-test change, so put your test (and any helpers it needs) in a matching path."
        )
    else:
        selection = (
            "Test selection for this run: the built-in test naming conventions (test_*.py, *_test.py, "
            "tests/ or test/ directories, ...). Only paths matching that selection count as test files; "
            "root-level helpers/fixtures outside test paths are rejected."
        )
    return PROMPT_TEMPLATE.format(
        issue=issue_markdown(issue),
        test_command=test_command,
        tests="{tests}",
        test_selection=selection,
    )


# ---------------------------------------------------------------------------
# Issue matching for an existing work directory
# ---------------------------------------------------------------------------

def _match_issue(state, workdir, issue_url, issue):
    """Match the requested issue (URL and/or normalized issue dict) against the recorded state.

    Returns (effective_issue, issue_url, issue_title, adopted_url). adopted_url is non-empty when a
    workdir prepared from a local JSON without a URL is bound to the requested URL on resume.
    """
    state_issue = state.get("issue") if isinstance(state.get("issue"), dict) else {}
    state_url = state_issue.get("html_url") or state.get("issue_url") or ""
    state_title = state_issue.get("title") or state.get("issue_title") or ""

    if issue is not None:
        requested = _normalize_issue(issue)
        requested_url = requested.get("html_url") or issue_url or ""
        requested_title = requested.get("title") or ""
        state_key = _issue_key_from_url(state_url)
        requested_key = _issue_key_from_url(requested_url)
        if requested_key and state_key:
            if requested_key != state_key:
                raise ReproError(
                    "Work directory %s was prepared for %s, not %s. Use a new --workdir."
                    % (workdir, state_url, requested_url)
                )
            return requested, (requested_url or state_url), (requested_title or state_title), ""
        if requested_url and state_url:
            if requested_url != state_url:
                if requested_title and state_title and requested_title != state_title:
                    raise ReproError(
                        "Work directory %s was prepared for issue %r, not %r. Use a new --workdir."
                        % (workdir, state_title, requested_title)
                    )
                raise ReproError(
                    "Work directory %s was prepared for %s, not %s. Use a new --workdir."
                    % (workdir, state_url, requested_url)
                )
            return requested, requested_url, (requested_title or state_title), ""
        if requested_url and not state_url:
            if requested_title and state_title and requested_title != state_title:
                raise ReproError(
                    "Work directory %s was prepared for issue %r, not %r. Use a new --workdir."
                    % (workdir, state_title, requested_title)
                )
            if not requested_title or not state_title:
                raise ReproError(
                    "Work directory %s was prepared for %r, which cannot be matched to %s. "
                    "Use a new --workdir."
                    % (workdir, state_title or state_url or "(unknown issue)", requested_url)
                )
            return requested, requested_url, requested_title, requested_url
        if state_url and not requested_url:
            if requested_title and state_title and requested_title != state_title:
                raise ReproError(
                    "Work directory %s was prepared for issue %r, not %r. Use a new --workdir."
                    % (workdir, state_title, requested_title)
                )
            if not requested_title or not state_title:
                raise ReproError(
                    "Work directory %s was prepared for %s, which cannot be matched to the requested "
                    "issue. Use a new --workdir." % (workdir, state_url)
                )
            effective = dict(requested)
            effective["html_url"] = state_url
            return effective, state_url, requested_title, ""
        # Neither side has a URL: compare titles when present.
        if requested_title and state_title and requested_title != state_title:
            raise ReproError(
                "Work directory %s was prepared for issue %r, not %r. Use a new --workdir."
                % (workdir, state_title, requested_title)
            )
        return requested, (requested_url or state_url), (requested_title or state_title), ""

    if issue_url:
        parse_issue_url(issue_url)
        requested_key = _issue_key_from_url(issue_url)
        state_key = _issue_key_from_url(state_url)
        if state_key is None:
            if state_title:
                effective = dict(state_issue)
                effective["html_url"] = issue_url
                return effective, issue_url, state_title, issue_url
            raise ReproError(
                "Work directory %s was prepared for issue %r (no URL), so it cannot be matched to %s. "
                "Use a new --workdir." % (workdir, state_title or "(local JSON)", issue_url)
            )
        if state_key != requested_key:
            raise ReproError(
                "Work directory %s was prepared for %s, not %s. Use a new --workdir."
                % (workdir, state_url, issue_url)
            )
        return state_issue, (state_url or issue_url), state_title, ""

    # No issue input: resuming a state'd workdir is allowed; use the recorded issue.
    return state_issue, (state_url or ""), state_title, ""


# ---------------------------------------------------------------------------
# Prepare / resume
# ---------------------------------------------------------------------------

def _prepare(repo, issue_url=None, issue=None, ref="HEAD", workdir=None,
             test_command=None, test_globs=None, pass_evidence=None):
    repo = Path(repo).resolve()
    result = ReproResult(verdict="error")

    # Validate/normalize inputs that do not depend on the work directory. Shape/type errors raise
    # ReproError so the CLI reports a clean error (exit 2) before touching git or creating files.
    if test_command is not None and not isinstance(test_command, str):
        raise ReproError(
            "test-command must be a non-empty string (got %s)." % _json_type(test_command)
        )
    requested_globs = _normalize_test_globs(test_globs)
    if issue is not None:
        issue = _normalize_issue(issue)
        if issue_url:
            parse_issue_url(issue_url)
            issue_key = _issue_key_from_url(issue.get("html_url") or "")
            url_key = _issue_key_from_url(issue_url)
            if issue_key and url_key and issue_key != url_key:
                raise ReproError(
                    "Conflicting issue identity: the issue JSON describes %s but the issue URL is %s. "
                    "Use matching inputs or a new --workdir." % (issue.get("html_url"), issue_url)
                )
            issue["html_url"] = issue_url
    elif issue_url:
        parse_issue_url(issue_url)

    if not repo.is_dir():
        result.notes.append("Repository path %s is not a directory." % repo)
        return result

    workdir_path = Path(workdir).resolve() if workdir is not None else None
    state = None
    if workdir_path is not None:
        if workdir_path.exists() and not workdir_path.is_dir():
            result.notes.append(
                "Work directory path %s exists and is not a directory. Refusing to use it; choose "
                "another --workdir." % workdir_path
            )
            return result
        if workdir_path.is_dir():
            try:
                entries = list(workdir_path.iterdir())
            except OSError as exc:
                result.notes.append("Could not inspect work directory %s: %s" % (workdir_path, exc))
                return result
            if entries:
                try:
                    state = _read_state(workdir_path)
                except ReproError as exc:
                    result.notes.append(str(exc))
                    return result
                if state is None:
                    result.notes.append(
                        "Work directory %s already exists and is not a failtopass repro work directory "
                        "(missing %s). Refusing to reuse or overwrite it; choose a new --workdir or "
                        "remove its contents yourself." % (workdir_path, STATE_FILENAME)
                    )
                    return result

    if state is not None:
        try:
            return _resume(repo, workdir_path, state, issue_url=issue_url, issue=issue, ref=ref,
                           test_command=test_command, test_globs=requested_globs,
                           pass_evidence=pass_evidence)
        except ReproError as exc:
            result.notes.append(str(exc))
            return result

    # Fresh work directory: validate the issue input and the test command before fetching the
    # issue or touching git.
    if issue is None and not issue_url:
        raise ReproError("Provide an issue URL or a non-null issue JSON object file.")
    result.test_globs = list(requested_globs)
    result.test_selection = "globs" if requested_globs else "builtin"
    if not test_command or not test_command.strip():
        result.notes.append(
            "No test command configured. Add test-command to .failtopass.toml or pass --test-cmd "
            "(for example: pytest -q {tests}). The test command is validated before a worktree is "
            "created or an agent is launched."
        )
        return result

    if issue is None:
        owner, name, number = parse_issue_url(issue_url)
        fetched = fetch_issue(owner, name, number, token=_token())
        issue = _normalize_issue(fetched)
        issue_url = issue.get("html_url") or issue_url
    else:
        issue_url = issue_url or issue.get("html_url") or ""
    result.issue_url = issue_url
    result.issue_title = issue.get("title") or ""
    result.ref = ref
    try:
        result.commit = _rev_parse(repo, ref)
    except ReproError as exc:
        result.notes.append(str(exc))
        return result

    created_workdir = False
    created_parents = []
    if workdir_path is None:
        workdir_path = Path(tempfile.mkdtemp(prefix="failtopass-repro-")).resolve()
        created_workdir = True
    else:
        probe = workdir_path
        while not probe.exists() and probe != probe.parent:
            created_parents.append(probe)
            probe = probe.parent
        try:
            workdir_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # mkdir(parents=True) can fail after creating some ancestors; remove only the empty
            # directories we created (leaf first, then its parents).
            for path in created_parents:
                try:
                    path.rmdir()
                except OSError:
                    continue
            result.notes.append("Could not create work directory %s: %s" % (workdir_path, exc))
            return result
        created_workdir = bool(created_parents)

    worktree = workdir_path / "repo"
    result.worktree = str(worktree)
    result.prompt_path = str(workdir_path / PROMPT_FILENAME)
    try:
        add_worktree(repo, result.commit, worktree)
        prompt = _build_prompt(issue, test_command, result.test_globs)
        Path(result.prompt_path).write_text(prompt, encoding="utf-8")
        _write_state(workdir_path, repo, ref, result.commit, worktree, result.issue_url,
                     result.issue_title, issue, test_command, result.test_globs,
                     pass_evidence=pass_evidence or "summary")
    except Exception as exc:  # noqa: BLE001
        # Never leave a half-prepared worktree/workdir behind when preparation fails.
        try:
            remove_worktree(repo, worktree)
        except Exception:  # noqa: BLE001
            pass
        if worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)
        for name in (PROMPT_FILENAME, STATE_FILENAME, STATE_FILENAME + ".tmp"):
            try:
                (workdir_path / name).unlink()
            except OSError:
                pass
        if created_workdir:
            cleanup_dirs = created_parents if created_parents else [workdir_path]
            for path in cleanup_dirs:
                try:
                    path.rmdir()
                except OSError:
                    continue
        result.worktree = ""
        result.prompt_path = ""
        result.notes.append("Could not prepare the worktree: " + str(exc))
        return result
    _append_workdir_location_note(result, repo, workdir_path)
    result.verdict = "prepared"
    return result


def _resume(repo, workdir, state, issue_url=None, issue=None, ref="HEAD",
            test_command=None, test_globs=None, pass_evidence=None):
    result = ReproResult(verdict="error")
    result.reused = True

    state_repo = state.get("repo")
    if not state_repo or Path(state_repo).resolve() != repo:
        raise ReproError(
            "Work directory %s was prepared for repository %s, not %s. Refusing to reuse or "
            "overwrite it; choose a new --workdir." % (workdir, state_repo or "(unknown)", repo)
        )
    worktree = (workdir / "repo").resolve()
    state_worktree = state.get("worktree")
    if state_worktree and Path(state_worktree).resolve() != worktree:
        raise ReproError(
            "Work directory state %s describes worktree %s, but the expected worktree is %s. "
            "Refusing to reuse it; choose a new --workdir."
            % (_state_path(workdir), state_worktree, worktree)
        )
    start_commit = state.get("commit") or ""
    if not start_commit:
        raise ReproError(
            "Work directory state %s has no recorded commit; refusing to reuse it. Use a new --workdir."
            % _state_path(workdir)
        )
    try:
        actual_start = _rev_parse(repo, start_commit)
    except ReproError as exc:
        raise ReproError(
            "The prepared commit %s recorded in %s is not available in %s: %s"
            % (start_commit, _state_path(workdir), repo, exc)
        ) from exc
    if not worktree.is_dir():
        raise ReproError(
            "Work directory %s has failtopass state prepared at %s, but its worktree %s is missing. "
            "Restore it with `git -C %s worktree add --detach %s %s` (then apply changes.patch if one "
            "was saved), or use a new --workdir."
            % (workdir, actual_start, worktree, repo, worktree, actual_start)
        )
    if not _worktree_registered(repo, worktree):
        raise ReproError(
            "Worktree %s is not a registered git worktree of %s. Refusing to use or overwrite it; "
            "choose a new --workdir or remove the stale directory yourself." % (worktree, repo)
        )

    try:
        requested_commit = _rev_parse(repo, ref)
    except ReproError as exc:
        raise ReproError("Could not resolve ref %r: %s" % (ref, exc)) from exc
    ref_note = None
    if requested_commit != actual_start:
        if ref == "HEAD":
            ref_note = (
                "Repository HEAD now resolves to %s; reusing the prepared worktree at commit %s."
                % (requested_commit, actual_start)
            )
        else:
            raise ReproError(
                "Work directory %s was prepared at %s (%s), but --ref %r now resolves to %s. Use a new "
                "--workdir to reproduce at a different ref."
                % (workdir, state.get("ref") or "(unknown)", actual_start, ref, requested_commit)
            )

    # Fall back to the test command / test globs recorded at prepare time when the caller omitted
    # them (the CLI passes None/[] when no flag or config value is present).
    state_command = state.get("test_command") or ""
    state_globs = [str(item) for item in (state.get("test_globs") or [])]
    requested_globs = [str(item) for item in (test_globs or [])]
    effective_command = test_command if (test_command and test_command.strip()) else state_command
    if requested_globs:
        effective_globs = requested_globs
        globs_from_state = False
    else:
        effective_globs = state_globs
        globs_from_state = bool(state_globs)
    result.test_globs = list(effective_globs)
    result.test_selection = "globs" if effective_globs else "builtin"
    if not effective_command:
        raise ReproError(
            "No test command was supplied and the work directory state %s has none recorded. Pass "
            "--test-cmd (for example: pytest -q {tests}) to resume; the existing worktree and prompt "
            "were left untouched." % _state_path(workdir)
        )
    command_from_state = bool(state_command) and effective_command == state_command and not (
        test_command and test_command.strip()
    )
    state_pass_evidence = state.get("pass_evidence")
    pass_evidence_from_state = (
        pass_evidence is None and state_pass_evidence in PASS_EVIDENCE_MODES
    )

    effective_issue, resolved_url, resolved_title, adopted_url = _match_issue(
        state, workdir, issue_url=issue_url, issue=issue
    )
    result.ref = state.get("ref") or ref
    result.commit = actual_start
    result.issue_url = resolved_url
    result.issue_title = resolved_title
    result.worktree = str(worktree)
    result.prompt_path = str(workdir / PROMPT_FILENAME)
    result.notes.append("Reusing existing worktree at %s (prepared at %s)." % (worktree, actual_start))
    if command_from_state:
        result.notes.append(
            "Using test command recorded in the work directory state: %r." % state_command
        )
    if globs_from_state:
        result.notes.append(
            "Using test globs recorded in the work directory state: %s." % ", ".join(effective_globs)
        )
    if pass_evidence_from_state:
        result.notes.append(
            "Using pass-evidence recorded in the work directory state: %s." % state_pass_evidence
        )
    if ref_note:
        result.notes.append(ref_note)
    if adopted_url:
        updated = dict(state)
        updated["issue_url"] = adopted_url
        updated["issue"] = dict(effective_issue)
        updated["issue"]["html_url"] = adopted_url
        updated["issue_title"] = resolved_title or state.get("issue_title") or ""
        try:
            _save_state(workdir, updated)
        except ReproError as exc:
            result.notes.append(
                "Could not update the work directory state with the adopted issue URL: %s" % exc
            )
        else:
            state = updated
            result.notes.append(
                "The work directory was prepared from a local issue JSON without a URL; adopting %s as "
                "the issue URL for this resume (state updated). If this is a different issue, use a new "
                "--workdir." % adopted_url
            )

    prompt_path = Path(result.prompt_path)
    if not prompt_path.is_file():
        prompt = _build_prompt(effective_issue, effective_command, effective_globs)
        try:
            prompt_path.write_text(prompt, encoding="utf-8")
        except OSError as exc:
            raise ReproError("Could not write prompt %s: %s" % (prompt_path, exc)) from exc
        result.notes.append("Prompt %s was missing and has been regenerated." % prompt_path)
    else:
        old_command = state.get("test_command") or ""
        old_globs = [str(item) for item in (state.get("test_globs") or [])]
        if old_command and old_command != effective_command:
            result.notes.append(
                "prompt.md was generated for a different test command (%r) and was left unchanged; "
                "this run uses %r. Use a new --workdir if the agent should see updated instructions."
                % (old_command, effective_command)
            )
        if old_globs != list(effective_globs):
            result.notes.append(
                "prompt.md was generated for different test globs (%s) and was left unchanged; this run "
                "classifies changed files with %s. Use a new --workdir if the agent should see updated "
                "instructions." % (old_globs or "built-in patterns", effective_globs or "built-in patterns")
            )
    _append_workdir_location_note(result, repo, workdir)
    result.verdict = "prepared"
    return result


def prepare(repo, issue_url=None, issue=None, ref="HEAD", workdir=None, test_command=None,
            test_globs=None, prompt_only=True, pass_evidence=None):
    """Create (or safely reuse) a worktree and prompt for a reproduction.

    `prompt_only` is accepted for backwards compatibility; prepare never runs an agent.
    `pass_evidence` is recorded in the work directory state for later resume.
    """
    if pass_evidence is not None:
        pass_evidence = _validate_pass_evidence(pass_evidence)
    return _prepare(repo, issue_url=issue_url, issue=issue, ref=ref, workdir=workdir,
                    test_command=test_command, test_globs=test_globs,
                    pass_evidence=pass_evidence)


# ---------------------------------------------------------------------------
# Analysis helpers
# ---------------------------------------------------------------------------

def _text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _apply_changes(result, changes, start_commit):
    result.end_commit = changes.end_head
    result.committed_files = list(changes.committed)
    result.working_tree_files = list(changes.working)
    result.changed_files = list(changes.changed)
    result.ignored_files = list(changes.ignored)
    if changes.ignored:
        result.notes.append(
            "Ignored generated test/cache artifacts (not counted as changes): "
            + ", ".join(changes.ignored)
        )
    if changes.end_head and changes.end_head != start_commit and not changes.start_is_ancestor:
        result.notes.append(
            "The worktree HEAD %s is not a descendant of the prepared commit %s; all differences "
            "between the two trees are treated as changes." % (changes.end_head, start_commit)
        )


def _non_test_guidance(result, worktree, start_commit, keep, non_tests):
    patch_saved = _patch_artifact_saved(result)
    committed_non_tests = [item for item in non_tests if item in result.committed_files]
    will_keep = keep or not patch_saved
    if committed_non_tests and will_keep:
        action = (
            "Some non-test changes are in commit(s) made by the agent: %s. Changes are measured "
            "against the prepared commit's worktree, so restore those files to their prepared-commit "
            "content in the worktree, for example: `git -C %s checkout %s -- %s` (optionally "
            "`git -C %s reset --mixed %s` to move the agent's commit(s) out of HEAD while keeping "
            "the worktree), then re-run without --agent-cmd to certify the remaining test changes "
            "(or use a new --workdir)."
            % (", ".join(committed_non_tests), worktree, start_commit,
               " ".join(committed_non_tests), worktree, start_commit)
        )
    elif will_keep:
        action = (
            "Revert the non-test files in the worktree, then re-run without --agent-cmd to certify "
            "the remaining test changes, or start again from a new --workdir."
        )
    else:
        action = (
            "Apply the patch to a clean worktree at the prepared commit, revert the non-test files "
            "there, and re-run with a new --workdir to certify the remaining test changes."
        )
    if will_keep:
        location = "The worktree was kept at %s; inspect the changes with `git -C %s diff %s`." % (
            worktree, worktree, start_commit)
        if patch_saved:
            location += " The complete change (test and non-test) is also saved in %s." % result.patch_path
        else:
            location += (
                " The change patch artifact could not be written, so the worktree is kept (cleanup is "
                "skipped rather than losing the only copy)."
            )
        if not keep:
            location += " Cleanup was requested but skipped so no changes were lost."
    else:
        location = (
            "The complete change (test and non-test) is saved in %s. Apply it to a clean worktree at %s, "
            "revert the non-test files, and re-run with a new --workdir."
            % (result.patch_path, start_commit)
        )
    return location + " " + action


def _summarize_runner_counts(summaries):
    parts = []
    for key in ("passed", "failed", "skipped", "deselected", "xfailed", "xpassed"):
        total = sum(item.get(key, 0) for item in summaries)
        if total:
            parts.append("%d %s" % (total, key))
    if any(item.get("no_tests") for item in summaries):
        parts.append("no tests ran")
    return ", ".join(parts) or "no test counts found"


def _pytest_summaries(lines):
    summaries = []
    for line in lines:
        cleaned = re.sub(r"^\s*=+\s*", "", line)
        cleaned = re.sub(r"\s*=+\s*$", "", cleaned).strip()
        if "test result:" in cleaned.lower():
            continue
        match = PYTEST_SUMMARY_RE.match(cleaned)
        if not match:
            continue
        body = match.group("body")
        if "no tests ran" in body.lower():
            summaries.append({"passed": 0, "failed": 0, "skipped": 0, "deselected": 0,
                              "xfailed": 0, "xpassed": 0, "no_tests": True})
            continue
        tokens = [(int(number), word.lower()) for number, word in COUNT_TOKEN_RE.findall(body)]
        if not tokens:
            continue
        counts = {"passed": 0, "failed": 0, "skipped": 0, "deselected": 0, "xfailed": 0,
                  "xpassed": 0, "no_tests": False}
        for number, word in tokens:
            if word == "passed":
                counts["passed"] += number
            elif word in ("failed", "error", "errors"):
                counts["failed"] += number
            elif word in ("skipped", "deselected", "xfailed", "xpassed"):
                counts[word] += number
        summaries.append(counts)
    return summaries


def _fix_green_confirmed(output, command=""):
    """Return (confirmed, reason): did the fix-ref run actually execute and pass tests?

    Exit code 0 alone is not enough: a run where every test was skipped/xfailed/deselected, or
    where no tests were collected, exits 0 without proving anything. Recognized runner summaries:
    pytest, unittest, cargo test, jest, mocha, node --test, dotnet test, go test. Unknown runners
    are treated as unverified rather than assumed green.

    This is a text-based FALLBACK only: live runs use verify's structured RunResult.evidence
    (see _positive_pass_evidence), which is authoritative. It exists for older verify.py versions
    or hand-built RunResult objects without an evidence field, so it is deliberately conservative
    and aligned with verify's evidence rules: multiple pytest summary lines are ambiguous
    (summary_missing); a bare Go "ok pkg" without per-test PASS lines is not positive evidence
    (summary_missing); skipped/xfailed/pending runs never count.
    """
    text = ANSI_ESCAPE_RE.sub("", output or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False, "the fix run produced no output (an empty run cannot confirm a pass)"

    pytest_summaries = _pytest_summaries(lines)
    if pytest_summaries:
        if len(pytest_summaries) > 1:
            return False, (
                "multiple pytest summary lines were found; pass evidence is ambiguous and treated "
                "as missing"
            )
        counts = _summarize_runner_counts(pytest_summaries)
        if any(item["failed"] for item in pytest_summaries):
            return False, "the fix run reported failed/error tests (%s)" % counts
        if any(
            item["passed"] <= 0 or item["skipped"] or item["xfailed"] or item["xpassed"]
            for item in pytest_summaries
        ):
            return False, (
                "not all tests passed (skipped/xfailed/xpassed tests do not count as passing "
                "evidence; %s)" % counts
            )
        return True, "pytest reported %s" % counts

    ran_matches = re.findall(r"^Ran (\d+) tests? in [\d.]+s\s*$", text, re.MULTILINE)
    status_matches = re.findall(r"^(OK|FAILED)(?:\s*\(([^)]*)\))?\s*$", text, re.MULTILINE)
    if ran_matches and status_matches:
        total = sum(int(value) for value in ran_matches)
        statuses = [status for status, _ in status_matches]
        if any(status != "OK" for status in statuses) or total <= 0:
            return False, "unittest reported %s for %d tests" % (", ".join(statuses), total)
        skipped = expected = unexpected = 0
        for _, paren in status_matches:
            if not paren:
                continue
            for pattern, kind in ((r"skipped=(\d+)", "skipped"),
                                  (r"expected failures=(\d+)", "expected"),
                                  (r"unexpected successes=(\d+)", "unexpected")):
                found = re.search(pattern, paren)
                if found:
                    value = int(found.group(1))
                    if kind == "skipped":
                        skipped += value
                    elif kind == "expected":
                        expected += value
                    else:
                        unexpected += value
        if total <= 0 or skipped or expected or unexpected:
            return False, ("unittest reported OK but did not pass all tests (%d tests, %d skipped, "
                           "%d xfailed)" % (total, skipped, expected))
        return True, "unittest reported OK for %d tests" % total

    cargo_matches = re.findall(
        r"test result:\s*(ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;\s*(\d+)\s+ignored",
        text,
    )
    if cargo_matches:
        passed = sum(int(item[1]) for item in cargo_matches)
        failed = sum(int(item[2]) for item in cargo_matches)
        ignored = sum(int(item[3]) for item in cargo_matches)
        if failed or any(item[0] != "ok" for item in cargo_matches):
            return False, "cargo test reported failed tests"
        if passed <= 0 or ignored:
            return False, "cargo test did not pass all tests (%d passed, %d ignored)" % (passed, ignored)
        return True, "cargo test reported %d passed" % passed

    jest_lines = re.findall(r"^Tests:\s+(.+)$", text, re.MULTILINE)
    if jest_lines:
        total_passed = total_failed = total_skipped = 0
        for line in jest_lines:
            found = re.search(r"(\d+)\s+passed", line)
            if found:
                total_passed += int(found.group(1))
            found = re.search(r"(\d+)\s+failed", line)
            if found:
                total_failed += int(found.group(1))
            found = re.search(r"(\d+)\s+(?:skipped|todo)", line)
            if found:
                total_skipped += int(found.group(1))
        if total_failed:
            return False, "jest reported failed tests"
        if total_passed <= 0 or total_skipped:
            return False, ("jest did not pass all tests (%d passed, %d skipped/todo)"
                           % (total_passed, total_skipped))
        return True, "jest reported %d passed" % total_passed

    mocha_passing = [int(value) for value in re.findall(r"^\s*(\d+) passing\b", text, re.MULTILINE)]
    mocha_failing = [int(value) for value in re.findall(r"^\s*(\d+) failing\b", text, re.MULTILINE)]
    mocha_pending = [int(value) for value in re.findall(r"^\s*(\d+) pending\b", text, re.MULTILINE)]
    if mocha_passing or mocha_failing or mocha_pending:
        passed = sum(mocha_passing)
        failed = sum(mocha_failing)
        pending = sum(mocha_pending)
        if failed:
            return False, "mocha reported failing tests"
        if passed <= 0 or pending:
            return False, "mocha did not pass all tests (%d passing, %d pending)" % (passed, pending)
        return True, "mocha reported %d passing" % passed

    node_pass = re.findall(r"^(?:#|ℹ)\s+pass\s+(\d+)\s*$", text, re.MULTILINE)
    node_fail = re.findall(r"^(?:#|ℹ)\s+fail\s+(\d+)\s*$", text, re.MULTILINE)
    node_skipped = re.findall(
        r"^(?:#|ℹ)\s+(?:skipped|todo|cancelled)\s+(\d+)\s*$", text, re.MULTILINE
    )
    if node_pass or node_fail or node_skipped:
        passed = sum(int(value) for value in node_pass)
        failed = sum(int(value) for value in node_fail)
        skipped = sum(int(value) for value in node_skipped)
        if failed:
            return False, "node --test reported failed tests"
        if passed <= 0 or skipped:
            return False, ("node --test did not pass all tests (%d passed, %d skipped/todo)"
                           % (passed, skipped))
        return True, "node --test reported %d passed" % passed

    dotnet_matches = re.findall(
        r"Passed!\s*-\s*Failed:\s*(\d+),\s*Passed:\s*(\d+),\s*Skipped:\s*(\d+)", text
    )
    if dotnet_matches:
        failed = sum(int(item[0]) for item in dotnet_matches)
        passed = sum(int(item[1]) for item in dotnet_matches)
        skipped = sum(int(item[2]) for item in dotnet_matches)
        if failed:
            return False, "dotnet test reported failed tests"
        if passed <= 0 or skipped:
            return False, "dotnet test did not pass all tests (%d passed, %d skipped)" % (passed, skipped)
        return True, "dotnet test reported %d passed" % passed

    go_ok = re.findall(r"^ok\s+\S+", text, re.MULTILINE)
    go_fail = re.findall(r"^(?:FAIL\b|--- FAIL:)", text, re.MULTILINE)
    go_pass = re.findall(r"^--- PASS:", text, re.MULTILINE)
    go_skip = re.findall(r"^--- SKIP:", text, re.MULTILINE)
    go_none = "no test files" in text or "no tests to run" in text
    if go_ok or go_fail or go_pass or go_skip or go_none:
        if go_fail:
            return False, "go test reported failures"
        if go_none and not go_pass:
            return False, "go test ran no tests (no test files / no tests to run)"
        if go_skip:
            return False, ("go test did not pass all tests (%d skipped, %d PASS lines)"
                           % (len(go_skip), len(go_pass)))
        if go_pass:
            return True, "go test reported %d passing tests" % len(go_pass)
        if go_ok:
            return False, (
                "go test printed ok without per-test PASS lines (non-verbose output is not positive "
                "pass evidence)"
            )
        return False, "go test ran no tests"

    if "pytest" in (command or "").lower():
        return False, ("the fix run exited 0 but no pytest passing-test summary ('N passed') was found")
    return False, (
        "could not confirm from the fix-run output that any test actually ran and passed "
        "(unrecognized runner summary; supported: pytest, unittest, cargo, jest, mocha, "
        "node --test, dotnet, go)"
    )


def _validate_pass_evidence(pass_evidence):
    if pass_evidence in PASS_EVIDENCE_MODES:
        return pass_evidence
    if pass_evidence == "summary-allow-skipped":
        raise ReproError(
            "pass-evidence 'summary-allow-skipped' is supported by verify only; repro accepts "
            "'summary' or 'exit-code'. Override it for repro with --pass-evidence summary (or "
            "exit-code for custom runners)."
        )
    raise ReproError(
        "pass-evidence must be one of %s (got %r)."
        % (", ".join(PASS_EVIDENCE_MODES), pass_evidence)
    )


def _config_pass_evidence(repo):
    """Read pass-evidence from working-tree config; return (value, warning).

    An unreadable/malformed config is not fatal here: explicit flags (test-cmd/pass-evidence)
    must be usable even when the working-tree config is broken, so pass-evidence falls back to
    the state record and then "summary", with a warning note in the report. Invalid *values* in a
    readable config are still rejected by _validate_pass_evidence.
    """
    try:
        from .config import ConfigError, cfg_get, load_config

        config = load_config(repo)
        return cfg_get(config, "pass-evidence", "pass_evidence", default=None), None
    except ConfigError as exc:
        return None, (
            "Could not read working-tree failtopass config for pass-evidence (%s); falling back to "
            "the recorded/default pass-evidence mode. Pass --pass-evidence explicitly to override a "
            "malformed config." % exc
        )
    except Exception as exc:  # noqa: BLE001
        return None, (
            "Could not read working-tree failtopass config for pass-evidence (%s); falling back to "
            "the recorded/default pass-evidence mode. Pass --pass-evidence explicitly to override a "
            "malformed config." % exc
        )


def _effective_pass_evidence(workdir, pass_evidence):
    """Resolve the pass-evidence mode for a run: argument, else recorded state, else summary.

    Precedence at the reproduce() level is explicit argument > working-tree config > state record
    > summary; config values are resolved before prepare/resume and passed in as the argument.
    """
    if pass_evidence is not None:
        return pass_evidence
    try:
        state = json.loads(_state_path(workdir).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return "summary"
    if isinstance(state, dict):
        value = state.get("pass_evidence")
        if value in PASS_EVIDENCE_MODES:
            return value
    return "summary"


def _positive_pass_evidence(run, pass_evidence="summary"):
    """Return (confirmed, reason) using verify's structured RunResult pass evidence when present.

    verify's run_tests records `evidence` for exit-0 runs ("passed", "skipped", "xfailed",
    "no_tests", "summary_missing", "exit_code_only"). In the default "summary" mode only
    evidence == "passed" (at least one passed, nothing skipped/xfailed/xpassed) counts. With
    pass-evidence = "exit-code" (opt-in for custom runners), exit_code_only / summary_missing also
    count, mirroring verify's _positive_pass(); skipped/xfailed/no_tests never count. When the
    field is absent (older verify.py or a hand-built RunResult), parse the output instead.
    """
    evidence = getattr(run, "evidence", None)
    if evidence is not None:
        if evidence == "passed":
            parts = []
            for key in ("passed", "failed", "skipped", "xfailed", "xpassed"):
                value = getattr(run, key, None)
                if value:
                    parts.append("%d %s" % (value, key))
            summary = ", ".join(parts) if parts else "passing tests reported"
            return True, "runner summary: " + summary
        if (
            pass_evidence == "exit-code"
            and getattr(run, "status", None) == "passed"
            and evidence in ("exit_code_only", "summary_missing")
        ):
            return True, "exit code 0 accepted (pass-evidence = exit-code; runner evidence: %s)" % evidence
        note = getattr(run, "note", None)
        if note:
            return False, note
        return False, "runner pass evidence was %r" % (evidence,)
    if pass_evidence == "exit-code":
        return True, "exit code 0 accepted (pass-evidence = exit-code)"
    return _fix_green_confirmed(getattr(run, "output_tail", ""), getattr(run, "command", ""))


def _replay_fix_ref_test_side(result, repo, start_commit, fix_commit, fix_ref, test_side,
                              test_command, timeout, pass_evidence):
    """Apply the fix ref's test-side changes + the agent's patch at the prepared commit and run tests.

    Mirrors verify's symmetry on the red side: the green run executes the fix commit's test files,
    helpers, fixtures and harness; the red comparison must see the same test-side state on top of
    the prepared commit. Returns True when the red run is still a test_failure (comparable to the
    green run); otherwise sets a verdict and returns False.
    """
    test_side_text = ", ".join(test_side)
    glob_only = [item for item in test_side if not (is_harness_path(item) or is_test_path(item))]
    glob_caveat = ""
    if glob_only:
        glob_caveat = (
            " Note: the effective test-globs selected fix-ref paths that are not builtin test/harness "
            "files as test-side (%s); a broad glob matching production source replays the fix itself "
            "on red, which is conservatively reported as not reproduced. Use a narrower test-glob for "
            "fix checks." % ", ".join(glob_only)
        )
    try:
        fix_files = _tree_files(repo, fix_commit)
    except ReproError as exc:
        result.verdict = "fix_unverified"
        result.notes.append(
            "Fix check: could not read the fix ref's files for the red comparison: " + str(exc)
        )
        return False
    present = [item for item in test_side if item in fix_files]
    removed = [item for item in test_side if item not in fix_files]
    red_tmp = Path(tempfile.mkdtemp(prefix="failtopass-repro-red-"))
    red_wt = red_tmp / "repo"
    red_test = None
    try:
        try:
            add_worktree(repo, start_commit, red_wt)
        except Exception as exc:  # noqa: BLE001
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: could not create a red comparison worktree at the prepared commit: %s" % exc
            )
            return False
        if present:
            checkout = _git_bytes(
                red_wt, "checkout", fix_commit, "--", *present,
                env={"GIT_LITERAL_PATHSPECS": "1"},
            )
            if checkout.returncode != 0:
                result.verdict = "fix_unverified"
                result.notes.append(
                    "Fix check: could not apply the fix ref's test-side changes (%s) to the prepared "
                    "commit for the red comparison: %s. The red and green runs would not be comparable; "
                    "not claiming FIX-VERIFIED. Run `failtopass verify` on the fix PR."
                    % (test_side_text, _decode_error(checkout))
                )
                return False
        for item in removed:
            target = red_wt / item
            try:
                if target.is_symlink() or target.is_file():
                    target.unlink()
            except OSError as exc:
                result.verdict = "fix_unverified"
                result.notes.append(
                    "Fix check: could not remove test-side file %s from the red comparison: %s. "
                    "Not claiming FIX-VERIFIED." % (item, exc)
                )
                return False
        applied = _git_bytes(
            red_wt, "apply", "--whitespace=nowarn", "--recount", str(result.patch_path)
        )
        if applied.returncode != 0:
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: the agent's test changes could not be applied to fix ref %s (%s) together "
                "with the fix ref's test-side changes (%s) on the prepared commit: %s. If the fix "
                "commit already touches the same test files, run failtopass verify on the fix PR instead."
                % (fix_ref, fix_commit, test_side_text, _decode_error(applied))
            )
            return False
        try:
            command_line = build_test_command(test_command, result.test_files)
        except Exception as exc:  # noqa: BLE001
            result.verdict = "fix_unverified"
            result.notes.append("Fix check: could not build the test command for the red comparison: %s" % exc)
            return False
        try:
            red_test = run_tests(red_wt, command_line, timeout)
        except Exception as exc:  # noqa: BLE001
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: could not run the red comparison with the fix ref's test-side changes: %s" % exc
            )
            return False
        result.fix_red_test = red_test
    finally:
        try:
            remove_worktree(repo, red_wt)
        except Exception:  # noqa: BLE001
            pass
        if red_wt.exists():
            shutil.rmtree(red_wt, ignore_errors=True)
        try:
            red_tmp.rmdir()
        except OSError:
            pass

    if red_test is not None and red_test.status == "failed" and red_test.failure_kind == "test_failure":
        return True
    if red_test is not None and red_test.status == "passed":
        red_passed, reason = _positive_pass_evidence(red_test, pass_evidence)
        if red_passed:
            result.verdict = "not_reproduced"
            result.notes.append(
                "Fix check: with the fix ref's test-side changes (%s) applied to the prepared commit, "
                "the new test passes without the source fix (%s). The failure on this commit is caused "
                "by test-side/harness changes that exist only at the fix ref, not by a source fix; not "
                "claiming FIX-VERIFIED. Run `failtopass verify` on the fix PR or point --fix-ref at a "
                "fix that does not change test support." % (test_side_text, reason) + glob_caveat
            )
        else:
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: with the fix ref's test-side/harness changes (%s) applied to the prepared "
                "commit, the red run exited 0 without positive evidence that the tests passed (%s). The "
                "red and green runs are not comparable, so the green result cannot be trusted as "
                "FIX-VERIFIED. Run `failtopass verify` on the fix PR if the fix genuinely changes test "
                "infrastructure." % (test_side_text, reason)
            )
        return False
    if red_test is not None and red_test.status == "timeout":
        result.verdict = "fix_unverified"
        result.notes.append(
            "Fix check: with the fix ref's test-side changes (%s) applied, the red run at the prepared "
            "commit timed out; the red and green runs are not comparable, so the green result is not "
            "trusted as FIX-VERIFIED." % test_side_text
        )
        return False
    result.verdict = "fix_unverified"
    result.notes.append(
        "Fix check: with the fix ref's test-side/harness changes (%s) applied to the prepared commit, "
        "the red run could not load or run properly (status %s, failure kind %s). The red and green "
        "runs are not comparable, so the green result is not trusted as FIX-VERIFIED. Run "
        "`failtopass verify` on the fix PR if the fix legitimately changes test-side code."
        % (
            test_side_text,
            red_test.status if red_test is not None else "unknown",
            (red_test.failure_kind if red_test is not None else None) or "unknown",
        )
    )
    return False


def _run_fix_check(result, repo, start_commit, test_command, timeout, fix_ref,
                   pass_evidence="summary"):
    result.fix_ref = fix_ref
    result.fix_verified = False
    if not _patch_artifact_saved(result):
        result.verdict = "fix_unverified"
        result.notes.append(
            "Fix check requested, but the change patch artifact is unavailable or empty; the new test "
            "could not be applied to the fix ref."
        )
        return
    try:
        fix_commit = _rev_parse(repo, fix_ref)
    except ReproError as exc:
        result.verdict = "fix_unverified"
        result.notes.append("Fix check: could not resolve fix ref %r: %s" % (fix_ref, exc))
        return
    result.fix_commit = fix_commit
    if fix_commit == start_commit:
        result.verdict = "fix_failed"
        result.notes.append(
            "Fix check: fix ref %r resolves to the same commit as the reproduction commit (%s), so the "
            "new test fails there too. Pass a ref that contains the fix." % (fix_ref, fix_commit)
        )
        return

    # Test-side symmetry (mirrors verify's B1b fix): the green run sees every test file, helper,
    # fixture and harness file at the fix ref. If the fix ref changes any test-side path, the red
    # comparison must run at the prepared commit with those same test-side changes applied, and the
    # test must STILL fail as a test failure there. Otherwise a fix ref that only changes test-side
    # files (conftest.py, tests/__init__.py, tests/helpers.py, tests/data/*, or custom test-glob
    # paths such as checks/__init__.py, ...) could fake green.
    try:
        fix_changed = _diff_names(repo, start_commit, fix_commit)
    except ReproError as exc:
        result.verdict = "fix_unverified"
        result.notes.append("Fix check: could not compare the fix ref with the reproduction commit: " + str(exc))
        return
    selected_globs = result.test_globs or None

    def _fix_test_side(item):
        return (
            is_harness_path(item)
            or is_test_path(item)
            or bool(selected_globs and matches_test_selection(item, globs=selected_globs))
        )

    test_side = sorted({item for item in fix_changed if _fix_test_side(item)})
    # A narrow test-glob selects e.g. checks/*_check.py; a helper next to the selected tests
    # (checks/helpers.py) is not a selected test/harness path and is not replayed on red. Surface
    # that trust boundary in the report instead of silently trusting fix-side files.
    test_dirs = set()
    for test_file in result.test_files:
        normalized = str(test_file).replace("\\", "/")
        if "/" in normalized:
            parent = normalized.rsplit("/", 1)[0]
            if parent:
                test_dirs.add(parent)
    unmatched_support = sorted(
        item for item in fix_changed
        if item not in test_side
        and any(item.startswith(directory + "/") for directory in test_dirs)
    )
    if unmatched_support:
        result.notes.append(
            "Fix check: these fix-ref changed paths are under a selected test directory but are not "
            "test/harness paths and do not match the effective test-globs, so they are not replayed "
            "on the red side and remain trusted as fix-side changes: %s. Use a broader test-glob if "
            "they are test support." % ", ".join(unmatched_support)
        )
    if test_side:
        comparable = _replay_fix_ref_test_side(
            result, repo, start_commit, fix_commit, fix_ref, test_side, test_command, timeout,
            pass_evidence,
        )
        if not comparable:
            return
        result.notes.append(
            "Fix check: applied the fix ref's test-side changes (%s) to the prepared commit for the "
            "red comparison; the new test still fails there as a test failure, so the red and green "
            "runs are comparable." % ", ".join(test_side)
        )

    fix_tmp = Path(tempfile.mkdtemp(prefix="failtopass-repro-fix-"))
    fix_wt = fix_tmp / "repo"
    fix_test = None
    try:
        try:
            add_worktree(repo, fix_commit, fix_wt)
        except Exception as exc:  # noqa: BLE001
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: could not create a worktree at fix ref %s (%s): %s"
                % (fix_ref, fix_commit, exc)
            )
            return
        try:
            applied = _git_bytes(
                fix_wt, "apply", "--whitespace=nowarn", "--recount", str(result.patch_path)
            )
        except Exception as exc:  # noqa: BLE001
            result.verdict = "fix_unverified"
            result.notes.append("Fix check: could not apply the test changes to fix ref %s: %s"
                                % (fix_ref, exc))
            return
        if applied.returncode != 0:
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: the test changes could not be applied to fix ref %s (%s): %s. If the fix "
                "commit already touches the same test files, run failtopass verify on the fix PR instead."
                % (fix_ref, fix_commit, _decode_error(applied))
            )
            return
        try:
            command_line = build_test_command(test_command, result.test_files)
        except Exception as exc:  # noqa: BLE001
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: could not build the test command for the fix ref: %s" % exc
            )
            return
        try:
            fix_test = run_tests(fix_wt, command_line, timeout)
        except Exception as exc:  # noqa: BLE001
            result.verdict = "fix_unverified"
            result.notes.append("Fix check: could not run the test at fix ref %s: %s" % (fix_ref, exc))
            return
        result.fix_test = fix_test
    finally:
        try:
            remove_worktree(repo, fix_wt)
        except Exception:  # noqa: BLE001
            pass
        if fix_wt.exists():
            shutil.rmtree(fix_wt, ignore_errors=True)
        try:
            fix_tmp.rmdir()
        except OSError:
            pass

    if fix_test is None:
        result.verdict = "fix_unverified"
        result.notes.append("Fix check: the test was not run at fix ref %s." % fix_ref)
    elif fix_test.status == "passed":
        confirmed, reason = _positive_pass_evidence(fix_test, pass_evidence)
        if confirmed:
            result.verdict = "reproduced"
            result.fix_verified = True
            result.notes.append(
                "Fix check: the new test passes at fix ref %s (%s) (%s), so it distinguishes this "
                "commit from the fix." % (fix_ref, fix_commit, reason)
            )
            result.notes.append(
                "A fail-to-pass result still does not prove the failure was caused by the reported bug; "
                "review the test."
            )
        else:
            result.verdict = "fix_unverified"
            result.notes.append(
                "Fix check: the test command exited 0 at fix ref %s (%s), but the run did not confirm "
                "that tests actually ran and passed (%s). A run where tests were skipped/xfailed/"
                "deselected or no tests ran is not evidence that the fix works; not claiming "
                "FIX-VERIFIED." % (fix_ref, fix_commit, reason)
            )
    elif fix_test.status == "failed" and fix_test.failure_kind == "test_failure":
        result.verdict = "fix_failed"
        result.notes.append(
            "Fix check: the new test fails at fix ref %s (%s) as well, so it does not demonstrate a "
            "fixable failure (a trivial `assert False` test would behave this way)."
            % (fix_ref, fix_commit)
        )
    elif fix_test.status == "timeout":
        result.verdict = "fix_unverified"
        result.notes.append(
            "Fix check: the test run timed out at fix ref %s (%s); the failure on this commit still "
            "stands, but the green half is unverified." % (fix_ref, fix_commit)
        )
    else:
        result.verdict = "fix_unverified"
        result.notes.append(
            "Fix check: the test could not run properly at fix ref %s (%s) (status %s, failure kind %s); "
            "the failure on this commit still stands, but the green half is unverified."
            % (fix_ref, fix_commit, fix_test.status, fix_test.failure_kind or "unknown")
        )


def _analyze_and_run(result, repo, worktree, start_commit, test_command, timeout,
                     fix_ref, keep, pass_evidence="summary"):
    changed = list(result.changed_files)
    # Same selection rules as verify(): test-globs replace the built-in naming heuristic.
    selected_globs = result.test_globs or None

    def is_test(item):
        return matches_test_selection(item, globs=selected_globs)

    non_tests = [item for item in changed if not is_test(item)]
    tests = [item for item in changed if is_test(item)]
    if non_tests:
        result.verdict = "non_test_changes"
        result.notes.append("The agent changed non-test files: " + ", ".join(non_tests))
        if result.test_globs:
            result.notes.append(
                "Effective test selection: only paths matching test globs %s count as tests; built-in "
                "test naming patterns are not used when test-globs are configured."
                % ", ".join(result.test_globs)
            )
        result.notes.append(_non_test_guidance(result, worktree, start_commit, keep, non_tests))
        return
    # `changed` is non-empty here and every changed path is either a non-test or a test, so tests
    # is non-empty once the non-test branch above has returned.
    existing_tests = [item for item in tests if (worktree / item).is_file()]
    missing_tests = [item for item in tests if item not in existing_tests]
    if missing_tests:
        result.notes.append(
            "Changed test paths that do not exist in the worktree were skipped: " + ", ".join(missing_tests)
        )
    if not existing_tests:
        result.verdict = "error"
        result.notes.append("None of the changed test files exist in the worktree; nothing was run.")
        return
    result.test_files = existing_tests
    try:
        command_line = build_test_command(test_command, existing_tests)
    except Exception as exc:  # noqa: BLE001  (e.g. TestPathError for unquotable Windows paths)
        result.verdict = "error"
        result.notes.append(
            "Could not build a safe test command for the selected test files: %s" % exc
        )
        return
    result.test_command = command_line
    test = run_tests(worktree, command_line, timeout)
    result.test = test
    if test.status == "passed":
        base_passed, reason = _positive_pass_evidence(test, pass_evidence)
        if base_passed:
            result.verdict = "not_reproduced"
            result.notes.append("The new test passed; it does not demonstrate the issue on this commit.")
        else:
            result.verdict = "inconclusive"
            result.notes.append(
                "The test command exited 0 on this commit, but the run did not show that the test "
                "passed (%s). A skipped/xfailed/no-tests/empty run does not demonstrate the issue."
                % reason
            )
    elif test.status == "timeout":
        result.verdict = "error"
        result.notes.append("The test run timed out.")
    elif test.failure_kind == "load_error":
        result.verdict = "inconclusive"
        result.notes.append("The test could not load (import/collection error).")
    elif test.failure_kind == "environment_error":
        result.verdict = "error"
        result.notes.append(
            "The test command could not run properly (environment error); no reproduction evidence "
            "was produced."
        )
    else:
        result.verdict = "reproduced"
        if fix_ref:
            _run_fix_check(result, repo, start_commit, test_command, timeout, fix_ref,
                           pass_evidence=pass_evidence)
        else:
            result.notes.append(
                "This verdict only means the new test fails on this commit. repro does not check that "
                "the failure is caused by the reported bug: any failing test (for example "
                "`assert False`) would qualify. Pass a fix ref (--fix-ref) to also check the test "
                "passes with a fix, or follow up with `failtopass verify` on the fix PR."
            )


def _effective_test_command(workdir, test_command):
    """Resolve the test command template for a run (argument, else recorded in state)."""
    if test_command and test_command.strip():
        return test_command
    try:
        state = json.loads(_state_path(workdir).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(state, dict):
        return ""
    recorded = state.get("test_command")
    return recorded if isinstance(recorded, str) else ""


def _persist_partial_changes(result, worktree, workdir, start_commit):
    try:
        partial = _collect_changes(worktree, start_commit)
        _apply_changes(result, partial, start_commit)
        _write_change_artifact(result, worktree, workdir, start_commit)
    except Exception as exc:  # noqa: BLE001
        result.notes.append("Could not record changes made before the agent stopped: " + str(exc))


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def reproduce(repo, issue_url=None, issue=None, ref="HEAD", agent_cmd=None, test_command=None,
              timeout=1800, workdir=None, test_globs=None, keep=None, fix_ref=None,
              pass_evidence=None):
    """Run an agent (or certify existing changes) and report whether a test fails on the commit.

    By default the worktree is kept and artifacts (prompt.md, agent.log, changes.patch and the
    state file) are written to the work directory. Pass `keep=False` to remove the worktree
    after the artifacts have been saved; if changes.patch could not be written, the worktree is
    kept anyway so the only copy of the work is never lost.

    `pass_evidence` ("summary" by default, or "exit-code" for custom runners) controls when an
    exit-0 run counts as tests passing. When omitted, `pass-evidence` is read from the working
    tree's failtopass config (like verify, but from the working tree because repro is local), then
    falls back to the value recorded in the work directory state on resume (explicit argument >
    config > state > summary). The effective mode is persisted in the state for later resumes.
    """
    repo = Path(repo).resolve()
    keep_worktree = True if keep is None else bool(keep)
    config_note = None
    if pass_evidence is not None:
        pass_evidence = _validate_pass_evidence(pass_evidence)
    else:
        configured, config_note = _config_pass_evidence(repo)
        if configured is not None:
            pass_evidence = _validate_pass_evidence(configured)
    timeout = _validate_timeout(timeout)
    result = _prepare(repo, issue_url=issue_url, issue=issue, ref=ref, workdir=workdir,
                      test_command=test_command, test_globs=test_globs,
                      pass_evidence=pass_evidence)
    if config_note:
        result.notes.append(config_note)
    if result.verdict == "error":
        if fix_ref:
            result.notes.append(
                "Fix ref %r was requested but not checked because preparing or resuming the worktree "
                "failed." % (fix_ref,)
            )
        return result
    worktree = Path(result.worktree)
    workdir_path = worktree.parent
    start_commit = result.commit
    # On resume, the test command and pass-evidence mode may come from the work directory state.
    effective_test_command = _effective_test_command(workdir_path, test_command)
    effective_pass_evidence = _effective_pass_evidence(workdir_path, pass_evidence)

    try:
        changes = _collect_changes(worktree, start_commit)
    except Exception as exc:  # noqa: BLE001
        result.verdict = "error"
        result.notes.append("Could not inspect the worktree at %s: %s" % (worktree, exc))
        return _finish(result, repo, worktree, workdir_path, keep_worktree, fix_ref)

    if not agent_cmd:
        if not changes.changed:
            result.verdict = "prepared"
            result.notes.append(
                "No agent command was given. Run your coding agent with the prompt above inside the "
                "worktree, then re-run this command with the same --workdir and without --agent-cmd "
                "to certify the changes (or run the tests yourself and check them with failtopass "
                "verify)."
            )
            if not keep_worktree:
                result.notes.append(
                    "Cleanup was requested, but a prepared worktree is always kept so you can run your "
                    "agent in it; re-run with --cleanup after the agent finishes to remove it."
                )
            return _finish(result, repo, worktree, workdir_path, True, fix_ref)
        _apply_changes(result, changes, start_commit)
        _write_change_artifact(result, worktree, workdir_path, start_commit)
        _analyze_and_run(result, repo, worktree, start_commit,
                         effective_test_command, timeout, fix_ref, keep_worktree,
                         pass_evidence=effective_pass_evidence)
        return _finish(result, repo, worktree, workdir_path, keep_worktree, fix_ref)

    if changes.changed:
        _apply_changes(result, changes, start_commit)
        _write_change_artifact(result, worktree, workdir_path, start_commit)
        result.verdict = "error"
        result.notes.append(
            "The worktree at %s already contains changes relative to the prepared commit %s. "
            "Refusing to run the agent again on top of existing changes. Re-run without --agent-cmd "
            "to certify the existing changes, or use a new --workdir to run the agent from a clean "
            "worktree." % (worktree, start_commit)
        )
        if not keep_worktree:
            result.notes.append(
                "The worktree was kept despite the cleanup request because it already contained changes; "
                "remove it manually if you no longer need it."
            )
        return _finish(result, repo, worktree, workdir_path, True, fix_ref)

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
        log = _text(getattr(exc, "stdout", "")) + _text(getattr(exc, "stderr", ""))
        _write_agent_log(result, workdir_path, log)
        if exc.__class__.__name__ == "TimeoutExpired":
            result.agent = AgentRun(command, 124, "timeout", round(time.monotonic() - started, 1),
                                    truncate(log, 8000))
            result.verdict = "agent_timeout"
            result.notes.append("The agent command timed out after %s seconds." % timeout)
        else:
            result.notes.append("Agent command could not run: " + str(exc))
            result.agent = AgentRun(command, 127, "error", round(time.monotonic() - started, 1),
                                    truncate(log, 8000))
            result.verdict = "error"
        _persist_partial_changes(result, worktree, workdir_path, start_commit)
        return _finish(result, repo, worktree, workdir_path, keep_worktree, fix_ref)

    result.agent = AgentRun(command, code, status, round(time.monotonic() - started, 1),
                            truncate(log, 8000))
    _write_agent_log(result, workdir_path, log)
    if code != 0:
        result.notes.append(
            "The agent command exited with code %s; see the agent log in %s."
            % (code, result.agent_log_path or (workdir_path / AGENT_LOG_FILENAME))
        )

    try:
        changes = _collect_changes(worktree, start_commit)
    except Exception as exc:  # noqa: BLE001
        result.verdict = "error"
        result.notes.append("Could not inspect the worktree after the agent run: " + str(exc))
        return _finish(result, repo, worktree, workdir_path, keep_worktree, fix_ref)
    _apply_changes(result, changes, start_commit)
    _write_change_artifact(result, worktree, workdir_path, start_commit)
    if not changes.changed:
        result.verdict = "no_changes"
        result.notes.append(
            "The agent finished without adding or changing any files (committed or uncommitted)."
        )
        if result.committed_files:
            result.notes.append(
                "Commit(s) were created after the prepared commit but their net effect on the worktree "
                "is empty (the changes were reverted): %s." % ", ".join(result.committed_files)
            )
        return _finish(result, repo, worktree, workdir_path, keep_worktree, fix_ref)

    _analyze_and_run(result, repo, worktree, start_commit,
                     effective_test_command, timeout, fix_ref, keep_worktree,
                     pass_evidence=effective_pass_evidence)
    return _finish(result, repo, worktree, workdir_path, keep_worktree, fix_ref)


def _fix_unchecked_reason(verdict):
    return {
        "prepared": "the worktree has no changes to certify yet",
        "non_test_changes": "the agent changed non-test files",
        "no_changes": "no test changes were produced",
        "agent_timeout": "the agent timed out",
        "not_reproduced": "the new test passed on this commit",
        "inconclusive": (
            "the test did not run and pass on this commit (skipped/xfailed/no tests, or it could "
            "not load)"
        ),
        "error": "the run did not produce a failing test on this commit",
    }.get(verdict, "the run did not reach the fix check")


def _finish(result, repo, worktree, workdir, keep, fix_ref=None):
    if keep:
        result.worktree = str(worktree)
        result.worktree_kept = True
    elif result.changed_files and not _patch_artifact_saved(result):
        # M-1: never delete the only copy of the work when changes.patch is missing or empty.
        result.worktree = str(worktree)
        result.worktree_kept = True
        result.notes.append(
            "Cleanup was requested, but the worktree was kept at %s because the change patch artifact "
            "could not be saved (see notes above); no changes were removed. Remove it manually with "
            "`git -C %s worktree remove --force %s` once you have copied the changes."
            % (worktree, repo, worktree)
        )
    else:
        remove_worktree(repo, worktree)
        if worktree.exists():
            result.worktree = str(worktree)
            result.worktree_kept = True
            result.notes.append(
                "Could not remove the worktree at %s; it was left in place. Remove it manually with "
                "`git -C %s worktree remove --force %s`." % (worktree, repo, worktree)
            )
        else:
            result.worktree = ""
            result.worktree_kept = False
            if result.patch_path:
                result.notes.append(
                    "The worktree was removed after the run. The complete change is saved in %s; recreate "
                    "the worktree with `git -C %s worktree add --detach <dir> %s` and `git -C <dir> "
                    "apply %s`." % (result.patch_path, repo, result.commit, result.patch_path)
                )
            else:
                result.notes.append(
                    "The worktree was removed after the run; the prompt and logs remain in %s." % workdir
                )
    if fix_ref and not result.fix_ref:
        result.notes.append(
            "Fix ref %r was requested but not checked: %s."
            % (fix_ref, _fix_unchecked_reason(result.verdict))
        )
    return result
