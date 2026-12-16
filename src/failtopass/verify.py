from __future__ import annotations

import re
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import __version__
from .gitops import (
    GitError,
    add_worktree,
    apply_patch,
    build_test_command,
    diff_files,
    diff_patch,
    merge_base,
    remove_worktree,
    rev_parse,
    run,
    select_test_files,
    truncate,
)

FAIL_SUMMARY_RE = re.compile(r"\bFAILED\b|\bFAILURES\b|\b\d+ failed\b")
ENVIRONMENT_MARKERS = (
    "command not found",
    "is not recognized as an internal or external command",
    "error: file or directory not found",
    "unrecognized arguments:",
    "error: usage:",
    "missing script:",
)

VERDICT_LABELS = {
    "proven": "PROVEN (test fails on base, passes on head)",
    "not_proven": "NOT PROVEN (test also passes on base)",
    "inconclusive": "INCONCLUSIVE (test could not load on base)",
    "head_failed": "NOT PROVEN (test still fails on head)",
    "no_tests": "NO TEST CHANGES (nothing to verify)",
    "error": "ERROR (could not complete the check)",
}


@dataclass
class RunResult:
    command: str
    exit_code: int
    status: str
    failure_kind: str | None
    duration_s: float
    output_tail: str

    def to_dict(self):
        return asdict(self)


@dataclass
class VerifyResult:
    verdict: str
    base_sha: str = ""
    head_sha: str = ""
    test_files: list[str] = field(default_factory=list)
    test_command: str = ""
    red: RunResult | None = None
    green: RunResult | None = None
    notes: list[str] = field(default_factory=list)
    tool_version: str = __version__

    @property
    def proven(self) -> bool:
        return self.verdict == "proven"

    def to_dict(self):
        return {
            "tool": "failtopass",
            "tool_version": _public_version(),
            "verdict": self.verdict,
            "proven": self.proven,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "test_files": list(self.test_files),
            "test_command": self.test_command,
            "red": self.red.to_dict() if self.red else None,
            "green": self.green.to_dict() if self.green else None,
            "notes": list(self.notes),
        }

    def render_markdown(self) -> str:
        return render_markdown(self)


def _public_version():
    return __version__


def classify_failure(output: str, exit_code=None, command="") -> str:
    lower = (output or "").lower()
    failed_summary = bool(FAIL_SUMMARY_RE.search(output or ""))
    for marker in ENVIRONMENT_MARKERS:
        if marker in lower:
            return "environment_error"
    if (
        "error collecting" in lower
        or "errors during collection" in lower
        or "error during collection" in lower
        or "test suite failed to run" in lower
    ):
        return "load_error"
    if ("no module named" in lower or "modulenotfounderror" in lower) and not failed_summary:
        return "environment_error"
    if "pytest" in (command or "").lower() and exit_code in (2, 3, 4, 5):
        return "environment_error"
    return "test_failure"


def _decode(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def run_tests(cwd, command, timeout, output_limit=8000) -> RunResult:
    started = time.monotonic()
    try:
        proc = run(command, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        output = _decode(exc.stdout) + _decode(exc.stderr)
        return RunResult(
            command=command,
            exit_code=124,
            status="timeout",
            failure_kind=None,
            duration_s=round(elapsed, 2),
            output_tail=truncate(output, output_limit),
        )
    elapsed = time.monotonic() - started
    output = _decode(proc.stdout) + _decode(proc.stderr)
    if proc.returncode == 0:
        return RunResult(
            command=command,
            exit_code=0,
            status="passed",
            failure_kind=None,
            duration_s=round(elapsed, 2),
            output_tail=truncate(output, output_limit),
        )
    return RunResult(
        command=command,
        exit_code=proc.returncode,
        status="failed",
        failure_kind=classify_failure(output, exit_code=proc.returncode, command=command),
        duration_s=round(elapsed, 2),
        output_tail=truncate(output, output_limit),
    )


def verify(
    repo,
    base,
    head="HEAD",
    test_command=None,
    test_files=None,
    test_globs=None,
    timeout=900,
) -> VerifyResult:
    """Check that the tests changed between base and head fail on base and pass on head."""
    repo = Path(repo).resolve()
    result = VerifyResult(verdict="error")
    try:
        base_sha = rev_parse(repo, base)
        head_sha = rev_parse(repo, head)
    except GitError as exc:
        result.notes.append(str(exc))
        return result

    result.base_sha = base_sha
    result.head_sha = head_sha
    if not test_command:
        result.verdict = "error"
        result.notes.append(
            "No test command configured. Add test-command to .failtopass.toml or pass --test-cmd "
            "(for example: pytest -q {tests})."
        )
        return result

    try:
        changed = diff_files(repo, base_sha, head_sha)
    except GitError as exc:
        result.notes.append(str(exc))
        return result
    tests, missing = select_test_files(changed, explicit=test_files, globs=test_globs)
    if missing:
        result.notes.append(
            "These --test-file paths are not changed between base and head: " + ", ".join(missing)
        )
    if not tests:
        result.verdict = "no_tests"
        result.notes.append(
            "No test files were changed between base and head. Pass --test-file / --test-cmd globs "
            "or configure test-globs if the project uses a different naming convention."
        )
        return result

    result.test_files = tests
    command = build_test_command(test_command, tests)
    result.test_command = command

    tmp = Path(tempfile.mkdtemp(prefix="failtopass-"))
    base_wt = tmp / "base"
    head_wt = tmp / "head"
    try:
        try:
            add_worktree(repo, base_sha, base_wt)
            add_worktree(repo, head_sha, head_wt)
            common = merge_base(repo, base_sha, head_sha)
            patch = diff_patch(repo, common, head_sha, tests)
            applied = apply_patch(base_wt, patch)
            if applied.returncode != 0:
                result.notes.append(
                    "Could not apply the test-only patch to base: " + (applied.stderr or applied.stdout).strip()[:800]
                )
                return result
        except GitError as exc:
            result.notes.append(str(exc))
            return result

        red = run_tests(base_wt, command, timeout)
        green = run_tests(head_wt, command, timeout)
        result.red = red
        result.green = green

        red_env = red.failure_kind == "environment_error"
        green_env = green.failure_kind == "environment_error"
        if red_env or green_env:
            result.verdict = "error"
            result.notes.append(
                "The test command could not run properly (environment error), so no evidence was produced."
            )
        elif red.status == "timeout" or green.status == "timeout":
            result.verdict = "error"
            result.notes.append("A test run timed out.")
        elif red.status == "passed":
            if green.status == "passed":
                result.verdict = "not_proven"
                result.notes.append("The changed tests also pass on base, so they do not demonstrate the fix.")
            else:
                result.verdict = "head_failed"
                result.notes.append(
                    "The changed tests pass on base but fail on head (regression or environment difference)."
                )
        elif green.status == "passed":
            if red.failure_kind == "load_error":
                result.verdict = "inconclusive"
                result.notes.append(
                    "The tests could not load on base (import/collection error), so a failure there does not "
                    "by itself demonstrate the bug. Consider a self-contained regression test."
                )
            else:
                result.verdict = "proven"
        else:
            result.verdict = "head_failed"
            result.notes.append("The tests fail on head as well, so the change is not verified.")
        return result
    finally:
        remove_worktree(repo, base_wt)
        remove_worktree(repo, head_wt)
        try:
            tmp.rmdir()
        except OSError:
            pass


def _render_run(label, run_result):
    lines = []
    lines.append("### " + label)
    lines.append("")
    if run_result is None:
        lines.append("Not run.")
        lines.append("")
        return lines
    lines.append("- command: " + run_result.command)
    lines.append("- exit code: %s" % run_result.exit_code)
    lines.append("- status: " + run_result.status)
    if run_result.failure_kind:
        lines.append("- failure kind: " + run_result.failure_kind)
    lines.append("- duration: %.2fs" % run_result.duration_s)
    lines.append("")
    if run_result.output_tail.strip():
        lines.append("~~~")
        lines.append(run_result.output_tail.rstrip())
        lines.append("~~~")
    else:
        lines.append("(no output)")
    lines.append("")
    return lines


def render_markdown(result: VerifyResult) -> str:
    lines = []
    lines.append("# failtopass evidence report")
    lines.append("")
    lines.append("**Verdict: %s**" % VERDICT_LABELS.get(result.verdict, result.verdict))
    lines.append("")
    lines.append("- base: %s" % (result.base_sha or "?"))
    lines.append("- head: %s" % (result.head_sha or "?"))
    lines.append("- test files: " + (", ".join(result.test_files) if result.test_files else "(none)"))
    if result.test_command:
        lines.append("- test command: " + result.test_command)
    lines.append("")
    lines.append("## Red: test changes applied to base")
    lines.append("")
    lines.extend(_render_run("Run on base", result.red))
    lines.append("## Green: full change at head")
    lines.append("")
    lines.extend(_render_run("Run on head", result.green))
    if result.notes:
        lines.append("## Notes")
        lines.append("")
        for note in result.notes:
            lines.append("- " + note)
        lines.append("")
    lines.append("---")
    lines.append("Generated by failtopass %s. No red, no green." % _public_version())
    lines.append("")
    return "\n".join(lines)
