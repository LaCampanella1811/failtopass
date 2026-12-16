from __future__ import annotations

import re
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import __version__
from .config import TOML_AVAILABLE, ConfigError, cfg_get, cfg_list, load_config_from_ref
from .gitops import (
    GitError,
    TestPathError,
    add_worktree,
    apply_patch,
    build_test_command,
    diff_changes,
    diff_patch,
    file_mode,
    is_harness_path,
    is_test_path,
    matches_test_selection,
    merge_base,
    remove_worktree,
    rev_parse,
    run,
    select_test_files,
    truncate,
)

VERDICT_LABELS = {
    "proven": "PROVEN (test fails on base, passes on head)",
    "not_proven": "NOT PROVEN (test also passes on base)",
    "inconclusive": "INCONCLUSIVE (no passing evidence on base and/or head)",
    "head_failed": "NOT PROVEN (test still fails on head)",
    "no_tests": "NO TEST CHANGES (nothing to verify)",
    "error": "ERROR (could not complete the check)",
}

# Environment variables that point at GitHub Actions workflow command files or hold workflow
# tokens. PR test code runs as a child of failtopass; it must not be able to append to the
# step summary / GITHUB_ENV / GITHUB_OUTPUT / GITHUB_PATH or read workflow tokens.
CHILD_ENV_VARS_TO_SCRUB = (
    "GITHUB_STEP_SUMMARY",
    "GITHUB_ENV",
    "GITHUB_OUTPUT",
    "GITHUB_PATH",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_RUNTIME_URL",
    "ACTIONS_CACHE_URL",
    "ACTIONS_RESULTS_URL",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
)

PASS_EVIDENCE_MODES = ("summary", "exit-code", "summary-allow-skipped")

# --- Failure classification -------------------------------------------------
#
# Classification is structural: it uses the runner's own banners, summary lines, exit codes
# and exception-line forms rather than searching the whole log for words such as
# "command not found" or "unrecognized arguments:". A failing test may assert on exactly
# those words, and a test may print arbitrary text; that must stay a test failure.
#
# Layout handling: pytest prints captured test output inside `--- Captured ... ---` blocks and
# test output can contain anything, including fake section headers. The helpers below strip
# captured blocks (ending them only at real post-failure sections or the next failure block),
# restrict failure/import scanning to the last real FAILURES/ERRORS section (so `-s` output
# printed before the real section cannot spoof markers), and strip ANSI colour codes.
#
# Order of decisions:
#   1. collection / startup load failures (pytest ERROR collecting/Interrupted, plugin or
#      conftest import crash, Jest/JS/Mocha/Go/Cargo/Ruby/TS load or build failures, a Node
#      test runner whose test file cannot resolve a module);
#   2. runner-level environment failures, only when the runner never ran any test (so output
#      printed by a test body cannot be mistaken for a runner diagnostic);
#   3. import errors raised while tests ran (a lazy import of a new module on base);
#   4. pytest's non-test exit codes (2/3/4/5), unless the output shows failing tests (wrappers
#      such as make can exit 2 when pytest reports test failures);
#   5. an unconfirmed pytest failure with no failure detail (output-suppressing flags such as
#      --no-summary or --tb=no -rN) is treated conservatively as a load error;
#   6. a recognised runner that exits non-zero although its own summary reports no failed tests
#      (coverage threshold, lint step, wrapper) is an environment/tooling error, never a
#      behavioural test failure;
#   7. shell 126/127; otherwise test_failure.

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

PYTEST_CMD_RE = re.compile(
    r"(?:^|[\s;&|(\"'/\\])(?:pytest|py\.test)(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE
)
UNITTEST_CMD_RE = re.compile(
    r"(?:^|[\s;&|(\"'/\\])unittest(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE
)
KNOWN_RUNNER_CMD_RE = {
    "jest": re.compile(r"(?:^|[\s;&|(\"'/\\])jest(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE),
    "vitest": re.compile(r"(?:^|[\s;&|(\"'/\\])vitest(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE),
    "mocha": re.compile(r"(?:^|[\s;&|(\"'/\\])mocha(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE),
    "cargo": re.compile(r"(?:^|[\s;&|(\"'/\\])cargo(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE),
    "go": re.compile(r"(?:^|[\s;&|(\"'/\\])go(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE),
    "node": re.compile(r"(?:^|[\s;&|(\"'/\\])node(?:\.exe)?(?=$|[\s;&|)\"'])", re.IGNORECASE),
}
PYTEST_SECTION_RE = re.compile(r"^=+\s+(?P<name>.+?)\s+=+\s*$")
PYTEST_BLOCK_HEADER_RE = re.compile(r"^_+\s+.+\s+_+\s*$")
PYTEST_CAPTURED_RE = re.compile(r"^-{3,}\s+Captured (?:stdout|stderr|log)\b.*-{3,}\s*$")
PYTEST_IMPORT_EXC_RE = re.compile(r"^(?:ModuleNotFoundError|ImportError)\b")
# A pytest short-summary entry names a nodeid (`path::test`, parametrisation allowed) or a file
# (`path.py`), optionally followed by ` - reason`. A bare column-0 `FAILED lint ...` line from a
# wrapper/lint step/test print is not a pytest entry.
_PYTEST_ENTRY_SHAPE = r"(?:\S+::\S+|\S+\.py(?:::| - |\s|$))"
PYTEST_SHORT_SUMMARY_ENTRY_RE = re.compile(
    r"^(?P<kind>FAILED|ERROR|XFAIL|XPASS|SKIPPED)\s+" + _PYTEST_ENTRY_SHAPE
)
PYTEST_SUMMARY_IMPORT_RE = re.compile(
    r"^(?:FAILED|ERROR)\s+.+\s+-\s+(?:ModuleNotFoundError|ImportError)\b"
)
PYTEST_TERMINAL_SUMMARY_RE = re.compile(r"^\d+\s+.*\bin\s+\d+(?:\.\d+)?s\b")
PYTEST_COLLECTED_RE = re.compile(r"^\d+\s+tests?\s+collected in\s+\d+(?:\.\d+)?s\b")
PYTEST_PROGRESS_RE = re.compile(r"^\s*[.FEsxXpu]+\s*(?:\[\s*\d+%\])?\s*$")
_SUBTEST_TOKEN = r"subtests\s+(?:passed|failed|skipped|xfailed|xpassed)"
_COUNT_TOKEN = r"(?:" + _SUBTEST_TOKEN + r"|passed|failed|skipped|xfailed|xpassed|errors?|deselected|warnings?)"
PYTEST_SUMMARY_COUNTS_RE = re.compile(
    r"^(?P<counts>(?:\d+\s+" + _COUNT_TOKEN + r"(?:,\s*)?)+)\s+in\s+\d+(?:\.\d+)?s\b"
)
PYTEST_COUNT_RE = re.compile(r"(\d+)\s+(" + _COUNT_TOKEN + r")")
UNITTEST_HEADER_RE = re.compile(r"^(ERROR|FAIL): .+ \(.+\)")
UNITTEST_EXC_RE = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit)):")
UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in ")
UNITTEST_RESULT_RE = re.compile(r"^(OK(?: \(.*\))?|FAILED \(.*\))$")

PYTEST_COLLECTION_BANNER_RE = re.compile(r"^_+\s+ERROR collecting\b.*_+\s*$")
PYTEST_INTERRUPTED_RE = re.compile(r"^!*\s*Interrupted:.*\bduring collection\b")
PYTEST_STARTUP_LOAD_PATTERNS = (
    # pytest could not import a plugin (pytest.ini/pyproject addopts -p X, pytest_plugins, ...).
    re.compile(r"^ImportError: Error importing plugin\b"),
    re.compile(r"^ERROR: Error importing plugin\b"),
    # conftest / test module import crash: exit 4 with a bare traceback, or collection error.
    re.compile(r"^ImportError while loading conftest\b"),
    re.compile(r"^ImportError while importing test module\b"),
)
OTHER_LOAD_PATTERNS = (
    # Jest: a test file/suite could not be loaded.
    re.compile(r"^[\s●]*Test suite failed to run\b"),
    # A JS test that could not resolve a module (stack frames are indented, unlike a
    # column-0 "Error: Cannot find module" which means the runner/script itself failed).
    re.compile(r"^\s+Error(?: \[ERR_MODULE_NOT_FOUND\])?: Cannot find (?:module|package)\b"),
    # Go build failure: `FAIL\tpkg [build failed]` (and `# pkg` compile errors above it).
    re.compile(r"^FAIL\s+\S+\s+\[build failed\]\s*$"),
    # Cargo compile failure.
    re.compile(r"^error\[E\d+\]:"),
    re.compile(r"^error: could not compile\b"),
    # Ruby LoadError (top-level or inside a test).
    re.compile(r"^.*cannot load such file -- .*"),
    # TypeScript compiler errors (tsc).
    re.compile(r"^.*\berror TS\d+:"),
    # Generic build failure banners.
    re.compile(r"^(?:Build|Compilation) failed\b"),
)

ENVIRONMENT_LINE_PATTERNS = (
    # POSIX shells: dash/sh "sh: 1: cmd: not found", bash "bash: line 1: cmd: command not found",
    # zsh "zsh: command not found: cmd", fish.
    re.compile(r"^(?:/bin/|/usr/bin/)?(?:sh|dash|bash|zsh|ksh):\s+\d+:\s+.*(?:command )?not found\s*$"),
    re.compile(
        r"^(?:/bin/|/usr/bin/)?(?:sh|dash|bash|zsh|ksh):\s+(?:line\s+\d+:\s+)?[^\n]+:\s*(?:command )?not found\s*$"
    ),
    re.compile(r"^(?:/bin/|/usr/bin/)?zsh:\s*command not found:\s*\S+"),
    re.compile(r"^fish: Unknown command:?\s*\S+"),
    re.compile(r"^(?:/usr/bin/)?env:\s+.*(?:No such file or directory|not found)\s*$"),
    # Windows cmd.exe and PowerShell.
    re.compile(r"^'?[^'\r\n]+'? is not recognized as an internal or external command\b"),
    re.compile(r"^The term '.*' is not recognized as the name of a cmdlet\b"),
    # `python -m missing_runner` / `python missing_script.py`: sys.executable is the prefix.
    re.compile(
        r"^(?:.*[/\\])?(?:python[\d.]*|py)(?:\.exe)?: (?:No module named\b|can't open file\b)",
        re.IGNORECASE,
    ),
    re.compile(r"^No module named \S+"),
    # Node/Mocha entry point or runner itself failed (column 0, not an indented test stack).
    re.compile(r"^Error(?: \[ERR_MODULE_NOT_FOUND\])?: Cannot find (?:module|package)\b"),
    # npm / npx invocation failures.
    re.compile(r"^npm (?:ERR!|error) (?:missing|Missing) script:"),
    re.compile(r"^npm (?:ERR!|error) (?:code ENOENT|could not determine executable to run)\b"),
    # Go / Cargo runner or dependency-resolution failures.
    re.compile(r"^go: .*(?:no required module provides package|missing go\.sum entry|cannot find module)\b"),
    re.compile(
        r"^error: (?:no matching package named|failed to load manifest for dependency|no test target named)\b"
    ),
    # make: no rule/target (e.g. base config says `make test` but the PR adds the Makefile).
    re.compile(r"^make(?:\[\d+\])?: \*\*\* .*(?:No rule to make target|No targets specified)"),
    # Runner usage errors: the command never started tests.
    re.compile(r"^ERROR: (?:file or directory not found|usage:)\b"),
    re.compile(
        r"^\S.*: error: (?:unrecognized arguments|the following arguments are required|unrecognized parameter)\b"
    ),
)


@dataclass
class RunResult:
    command: str
    exit_code: int
    status: str
    failure_kind: str | None
    duration_s: float
    output_tail: str
    # Positive-evidence details for exit-0 runs. Optional and defaulted so RunResult stays
    # backward compatible for repro.py and other callers.
    evidence: str | None = None
    passed: int | None = None
    skipped: int | None = None
    failed: int | None = None
    xfailed: int | None = None
    xpassed: int | None = None
    note: str | None = None

    def to_dict(self):
        return asdict(self)


@dataclass
class VerifyResult:
    verdict: str
    base_sha: str = ""
    head_sha: str = ""
    test_files: list[str] = field(default_factory=list)
    harness_files: list[str] = field(default_factory=list)
    non_test_files: list[str] = field(default_factory=list)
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
            "harness_files": list(self.harness_files),
            "non_test_files": list(self.non_test_files),
            "test_command": self.test_command,
            "red": self.red.to_dict() if self.red else None,
            "green": self.green.to_dict() if self.green else None,
            "notes": list(self.notes),
        }

    def render_markdown(self) -> str:
        return render_markdown(self)


def _public_version():
    return __version__


def _strip_ansi(text):
    return ANSI_ESCAPE_RE.sub("", text or "")


def _section_name(line):
    match = PYTEST_SECTION_RE.match(line)
    return match.group("name") if match else None


def _useful_sections(lines):
    """Map section name -> last index, for real pytest `=== name ===` section headers."""
    last = {}
    for index, line in enumerate(lines):
        name = _section_name(line)
        if name is not None:
            last[name] = index
    return last


def _is_block_header(line):
    return bool(PYTEST_BLOCK_HEADER_RE.match(line))


def _is_banner(line):
    return bool(PYTEST_COLLECTION_BANNER_RE.match(line))


def _pytest_suppresses_short_summary(command):
    """True when pytest flags suppress the short test summary section (-rN / --no-summary)."""
    cmd = command or ""
    if re.search(r"(?:^|\s)--no-summary(?:\s|$)", cmd):
        return True
    for match in re.finditer(r"(?:^|\s)-r\s*([^\s]*)", cmd):
        chars = match.group(1)
        if chars and set(chars) == {"N"}:
            return True
    return False


def _pytest_is_terminal_line(line):
    stripped = line.strip()
    return bool(
        PYTEST_TERMINAL_SUMMARY_RE.match(stripped)
        or re.match(r"^no tests ran in \d", stripped)
        or PYTEST_COLLECTED_RE.match(stripped)
    )


def _pytest_core_scan(scan):
    """Pytest's own output without text printed after its terminal summary.

    Pytest's terminal summary is its last summary-like line (progress output and test prints from
    `-s` come before it); output after it (atexit handlers, wrapper postambles) is dropped.
    """
    end = len(scan)
    for index, line in enumerate(scan):
        if _pytest_is_terminal_line(line):
            end = index + 1
    return scan[:end]


def _pytest_short_summary_bounds(scan):
    """(start, end) of the real `short test summary info` section, or None.

    A real short summary appears after the last FAILURES/ERRORS section and before pytest's
    terminal summary. That excludes `-s` test output printing a fake section before the real
    failures, and post-summary/atexit output.
    """
    core = _pytest_core_scan(scan)
    summaries = [i for i, line in enumerate(core) if _section_name(line) == "short test summary info"]
    if not summaries:
        return None
    start = summaries[-1]
    last_failure = max(
        [i for i, line in enumerate(core) if _section_name(line) in ("FAILURES", "ERRORS")],
        default=-1,
    )
    if start < last_failure:
        return None
    for index in range(start + 1, len(core)):
        if _pytest_is_terminal_line(core[index]):
            return start, index
    return None


def _pytest_short_summary_entries(scan):
    """Pytest-shaped short-summary entries (FAILED/ERROR/...) from the real summary, or None."""
    bounds = _pytest_short_summary_bounds(scan)
    if bounds is None:
        return None
    start, end = bounds
    entries = []
    for line in scan[start + 1:end]:
        stripped = line.strip()
        if PYTEST_SHORT_SUMMARY_ENTRY_RE.match(stripped):
            entries.append(stripped)
    return entries


def _pytest_failed_entries(scan):
    entries = _pytest_short_summary_entries(scan)
    if not entries:
        return []
    return [entry for entry in entries if entry.startswith("FAILED ")]


def _strip_pytest_captured(lines, command=""):
    """Return pytest output with captured stdout/stderr/log blocks removed.

    Captured output is printed by the test under inspection; it must never be read as a runner
    diagnostic. A capture ends only at:
      * the last real `short test summary info` section, unless the command suppresses it
        (-rN / --no-summary),
      * a pytest terminal summary line that is the last non-empty line of output,
      * a next-test block header that is followed by failure context (source lines, `>`, or a
        `--tb=native` traceback). A fake block header printed by a test and followed by e.g.
        `E   ModuleNotFoundError` or `=== ERRORS ===` stays captured.
    Fake section headers and fake terminal lines inside captured output stay captured.
    """
    last_sections = _useful_sections(lines)
    allow_short_summary = not _pytest_suppresses_short_summary(command)
    out = []
    in_capture = False
    for index, line in enumerate(lines):
        if PYTEST_CAPTURED_RE.match(line):
            in_capture = True
            continue
        if in_capture:
            if _pytest_capture_ends(lines, index, line, last_sections, allow_short_summary):
                in_capture = False
                out.append(line)
            continue
        out.append(line)
    return out


def _pytest_capture_ends(lines, index, line, last_sections, allow_short_summary=True):
    """True when a line inside a captured block is real pytest output and ends the capture."""
    if _pytest_is_terminal_line(line):
        return all(not following.strip() for following in lines[index + 1:])
    name = _section_name(line)
    if name is not None:
        return (
            allow_short_summary
            and name == "short test summary info"
            and index == last_sections.get(name, -1)
        )
    if _is_block_header(line) and "ERROR collecting" not in line:
        for following in lines[index + 1:]:
            if not following.strip():
                continue
            return bool(
                following.startswith(">")
                or following.startswith("Traceback (most recent call last):")
                or re.match(r"^    \S", following)
            )
    return False


def _strip_unittest_blocks(lines):
    """Return output with unittest FAIL/ERROR blocks (tracebacks, assertion text) removed."""
    out = []
    in_block = False
    seen_separator = False
    for line in lines:
        if UNITTEST_HEADER_RE.match(line):
            in_block = True
            seen_separator = False
            continue
        if in_block:
            if re.match(r"^={10,}\s*$", line) or UNITTEST_RAN_RE.match(line):
                in_block = False
                continue
            if re.match(r"^-{10,}\s*$", line):
                if seen_separator:
                    in_block = False
                else:
                    seen_separator = True
                continue
            continue
        out.append(line)
    return out


def _looks_like_pytest(lines, command):
    if PYTEST_CMD_RE.search(command or ""):
        return True
    if UNITTEST_CMD_RE.search(command or ""):
        return False
    # A known non-pytest runner command (go/cargo/jest/vitest/mocha/node) must not be
    # output-detected as pytest just because a test prints a line that looks like a pytest section.
    if any(pattern.search(command or "") for pattern in KNOWN_RUNNER_CMD_RE.values()):
        return False
    cleaned = _strip_unittest_blocks(_strip_pytest_captured(lines, command))
    for line in cleaned:
        name = _section_name(line)
        if name in (
            "test session starts", "FAILURES", "ERRORS", "short test summary info", "warnings summary",
        ):
            return True
        if _is_banner(line):
            return True
        stripped = line.strip()
        if (
            PYTEST_SUMMARY_COUNTS_RE.match(stripped)
            or PYTEST_COLLECTED_RE.match(stripped)
            or re.match(r"^no tests ran in \d", stripped)
        ):
            return True
    return False


def _looks_like_unittest(lines, command):
    if UNITTEST_CMD_RE.search(command or ""):
        return True
    return any(
        UNITTEST_HEADER_RE.match(line)
        or UNITTEST_RAN_RE.match(line)
        or re.match(r"^FAILED \((?:failures|errors)=", line)
        for line in lines
    )


def _useful_lines(lines, command):
    """Strip captured blocks (pytest) or unittest blocks according to the detected runner."""
    if UNITTEST_CMD_RE.search(command or ""):
        return _strip_unittest_blocks(lines)
    return _strip_pytest_captured(lines, command)


def _pytest_ran(lines, command=""):
    """Return True when pytest's output shows it started running tests."""
    scan = _strip_pytest_captured(lines, command)
    core = _pytest_core_scan(scan)
    for line in core:
        name = _section_name(line)
        if name in ("test session starts", "FAILURES", "ERRORS", "short test summary info"):
            return True
        if _is_block_header(line) and "ERROR collecting" not in line:
            return True
        if _pytest_is_terminal_line(line):
            return True
    return bool(_pytest_short_summary_entries(scan))


def _unittest_ran(lines):
    for line in lines:
        if UNITTEST_HEADER_RE.match(line) or UNITTEST_RAN_RE.match(line):
            return True
        if re.match(r"^FAILED \((?:failures|errors)=", line):
            return True
    return False


def _pytest_failure_region(lines):
    """Lines from the last real FAILURES/ERRORS section onwards, for a core (trimmed) scan."""
    start = 0
    for index, line in enumerate(lines):
        if _section_name(line) in ("FAILURES", "ERRORS"):
            start = index
    return lines[start:]


def _pytest_collection_error(lines, command=""):
    """True for a real pytest collection failure (banner in ERRORS section, or Interrupted).

    A collection banner is trusted inside an ERRORS section only when pytest's own summary also
    claims a collection error (terminal `N error in ...` after the last failure section, or a real
    short-summary `ERROR path` entry). `-s` test output printing `=== ERRORS ===`, a banner or
    `1 error in ...` before the real failure section therefore cannot flip a failing run into a
    load error. Interrupted is only trusted after the last section and before the terminal summary.
    """
    scan = _strip_pytest_captured(lines, command)
    core = _pytest_core_scan(scan)
    claimed_collection_error = _pytest_claimed_collection_error(lines, command)
    last_failure = max(
        [i for i, line in enumerate(core) if _section_name(line) in ("FAILURES", "ERRORS")], default=-1
    )
    last_summary = max(
        [i for i, line in enumerate(core) if _section_name(line) == "short test summary info"], default=-1
    )
    anchor = max(last_failure, last_summary)
    terminal = len(core)
    for index in range(anchor + 1, len(core)):
        if _pytest_is_terminal_line(core[index]):
            terminal = index
            break
    in_errors = False
    for index, line in enumerate(core):
        name = _section_name(line)
        if name is not None:
            in_errors = name == "ERRORS"
            continue
        if in_errors and _is_banner(line) and claimed_collection_error:
            return True
        if PYTEST_INTERRUPTED_RE.match(line):
            if index > last_failure and index > last_summary and index < terminal:
                return True
    return False


def _pytest_reports_import_error(lines, command=""):
    """True when pytest output reports an import exception during tests.

    When pytest printed a real short-summary section, its own FAILED/ERROR entries are
    authoritative: a non-import failure entry means the red run is a test failure, so a fake
    `E ModuleNotFoundError` printed inside captured output (or by a wrapper) cannot turn it into
    a load error. E-line/block scanning is the fallback for summary-suppressed output
    (`-rN`/`--no-summary`) or a summary section without structured entries.
    """
    scan = _strip_pytest_captured(lines, command)
    entries = _pytest_short_summary_entries(scan)
    if entries:
        return any(PYTEST_SUMMARY_IMPORT_RE.match(entry) for entry in entries)
    core = _pytest_core_scan(scan)
    region = _pytest_failure_region(core)
    in_block = False
    first_e = None
    native_exc = None
    in_traceback = False

    def block_is_import():
        return (first_e is not None and bool(PYTEST_IMPORT_EXC_RE.match(first_e))) or (
            native_exc in ("ModuleNotFoundError", "ImportError")
        )

    for line in region:
        section = _section_name(line)
        if section is not None:
            if in_block and block_is_import():
                return True
            first_e = None
            native_exc = None
            in_traceback = False
            in_block = section in ("FAILURES", "ERRORS")
            continue
        if _is_block_header(line):
            if in_block and block_is_import():
                return True
            first_e = None
            native_exc = None
            in_traceback = False
            in_block = True
            continue
        if not in_block:
            continue
        if line.startswith("Traceback (most recent call last):"):
            native_exc = None
            in_traceback = True
            continue
        if first_e is None:
            match = re.match(r"^E\s+(.*)$", line)
            if match:
                first_e = match.group(1).strip()
        if in_traceback and native_exc is None:
            match = UNITTEST_EXC_RE.match(line)
            if match:
                native_exc = match.group(1).rsplit(".", 1)[-1]
    return in_block and block_is_import()


def _pytest_reported_failures(lines, command=""):
    """True when pytest output shows failing tests (not just a collection/usage error).

    Terminal summary counts are trusted only when exactly one summary line exists (multiple
    summaries are ambiguous: a test or atexit handler printed one). `FAILED ...` lines count only
    as pytest-shaped entries inside the real `short test summary info` section, so a wrapper/lint
    line such as `FAILED lint check: ...` or `-s` test output is not a failing test.
    """
    scan = _strip_pytest_captured(lines, command)
    core = _pytest_core_scan(scan)
    candidates = _pytest_summary_candidates(core)
    if len(candidates) == 1:
        kind, counts = candidates[0]
        if kind == "summary" and (
            counts.get("failed", 0) + counts.get("errors", 0) + counts.get("subtests_failed", 0)
        ) > 0:
            return True
    return bool(_pytest_failed_entries(scan))


def _pytest_has_failure_detail(lines, command=""):
    """True when the failing pytest run includes per-test failure detail.

    A real short-summary entry counts as detail (`--tb=no` keeps it), as do E lines, native
    tracebacks and native exception lines inside the real FAILURES/ERRORS region. Text printed by
    a test before the failure section (`-s`) or after pytest's summary is not failure detail.
    """
    scan = _strip_pytest_captured(lines, command)
    if _pytest_short_summary_entries(scan):
        return True
    core = _pytest_core_scan(scan)
    if not any(_section_name(line) in ("FAILURES", "ERRORS") for line in core):
        return False
    for line in _pytest_failure_region(core):
        if re.match(r"^E\s+\S", line):
            return True
        if line.startswith("Traceback (most recent call last):"):
            return True
        if UNITTEST_EXC_RE.match(line):
            return True
    return False

def _unittest_reports_import_error(lines):
    """True when a unittest ERROR block contains an ImportError/ModuleNotFoundError."""
    in_block = False
    kind = None
    exceptions = []
    seen_separator = False

    def block_is_import():
        if kind != "ERROR" or not exceptions:
            return False
        return any(
            cls.rsplit(".", 1)[-1] in ("ModuleNotFoundError", "ImportError") for cls in exceptions
        )

    for line in lines:
        header = UNITTEST_HEADER_RE.match(line)
        if header:
            if in_block and block_is_import():
                return True
            in_block = True
            kind = header.group(1)
            exceptions = []
            seen_separator = False
            continue
        if not in_block:
            continue
        if re.match(r"^={10,}\s*$", line) or UNITTEST_RAN_RE.match(line):
            if block_is_import():
                return True
            in_block = False
            kind = None
            exceptions = []
            continue
        if re.match(r"^-{10,}\s*$", line):
            if seen_separator:
                if block_is_import():
                    return True
                in_block = False
                kind = None
                exceptions = []
            else:
                seen_separator = True
            continue
        match = UNITTEST_EXC_RE.match(line)
        if match:
            exceptions.append(match.group(1))
    return in_block and block_is_import()


def _plain_import_traceback(lines):
    """Best-effort import-error detection for unstructured Python test scripts."""
    current = None
    for line in lines:
        if line.startswith("Traceback (most recent call last):"):
            current = None
            continue
        match = UNITTEST_EXC_RE.match(line)
        if match and current is None:
            current = match.group(1).rsplit(".", 1)[-1]
    return current in ("ModuleNotFoundError", "ImportError")


def _node_test_context(lines, command):
    cmd = command or ""
    if re.search(r"(?:^|\s)--test(?:\s|$)", cmd):
        return True
    return any(
        re.match(r"^(?:#|ℹ)\s+(?:tests|pass|fail)\s+\d+\s*$", line.strip()) for line in lines
    )


NODE_MODULE_NOT_FOUND_PATTERNS = (
    # Normal spec output, TAP `# Error: ...` lines (older Node default / --test-reporter=tap), and
    # indented YAML/error blocks (`    Cannot find module '...'`).
    re.compile(r"^(?:Error(?: \[ERR_MODULE_NOT_FOUND\])?:\s*)?Cannot find (?:module|package) '([^']+)'"),
    # TAP YAML single-line error field, including ESM's `... imported from ...` wording.
    re.compile(r"^error:\s*[\"']?(?:Error:\s*)?Cannot find (?:module|package) '([^']+)'"),
)
NODE_MODULE_NOT_FOUND_CODE_RE = re.compile(
    r"^code:\s*[\"']?(?:MODULE_NOT_FOUND|ERR_MODULE_NOT_FOUND)\b"
)


def _node_error_text(line):
    """Strip TAP's `# ` comment prefix and surrounding whitespace from a Node output line."""
    stripped = line.strip()
    if stripped.startswith("#"):
        stripped = stripped[1:].strip()
    return stripped


def _node_error_target(lines):
    """Return the missing module name from a Node module-not-found error (TAP or spec)."""
    for line in lines:
        text = _node_error_text(line)
        for pattern in NODE_MODULE_NOT_FOUND_PATTERNS:
            match = pattern.match(text)
            if match:
                return match.group(1)
    return None


def _node_test_stack_paths(lines):
    """Candidate test paths from Node Require stack / TAP requireStack / TAP Subtest / stacks."""
    candidates = []
    in_stack = False
    in_require_stack = False
    for line in lines:
        text = _node_error_text(line)
        if text == "Require stack:":
            in_stack = True
            in_require_stack = False
            continue
        if in_stack:
            item = re.match(r"^-\s+(\S.*?)\s*$", text)
            if item:
                candidates.append(item.group(1))
                continue
            if text:
                in_stack = False
        if re.match(r"^requireStack:\s*\[\s*$", text):
            in_require_stack = True
            continue
        if in_require_stack:
            if text.startswith("]"):
                in_require_stack = False
                continue
            item = re.match(r"^[\"'](.+?)[\"'],?$", text)
            if item:
                candidates.append(item.group(1))
            continue
        subtest = re.match(r"^Subtest:\s+(.+?)\s*$", text)
        if subtest:
            candidates.append(subtest.group(1))
        frame = re.search(r"\((.+?):\d+:\d+\)\s*$", text) or re.match(
            r"^at\s+(.+?):\d+:\d+\s*$", text
        )
        if frame:
            candidates.append(frame.group(1))
    paths = []
    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate or candidate == "[eval]":
            continue
        if candidate.endswith("/[eval]") or candidate.endswith("\\[eval]"):
            continue
        paths.append(candidate)
    return paths


def _node_test_load_error(lines, command):
    """A Node test file that cannot resolve a required module is a load error, not a missing runner.

    Handles both Node's spec output and its TAP reporter (older Node default / `--test-reporter=tap`):
    TAP prefixes error lines with `# ` (`# Error: Cannot find module '...'`, `# Require stack:`) and
    nests lazy/missing-module errors in indented YAML error blocks (`Cannot find module '...'`,
    `code: 'MODULE_NOT_FOUND'`). `node -e "require('mocha')"` and `node missing.js` stay environment
    errors; `node --test` / TAP test context or a test file in the Require stack is a load error (a
    test dependency is missing on base).
    """
    target = _node_error_target(lines)
    module_not_found_code = any(
        NODE_MODULE_NOT_FOUND_CODE_RE.match(_node_error_text(line)) for line in lines
    )
    if target is None and not module_not_found_code:
        return False
    if target is not None:
        # The entry script itself is missing (e.g. `node --test missing.test.cjs`): invocation error.
        args = [a.strip("\"'") for a in re.findall(r'"[^"]*"|\'[^\']*\'|\S+', command or "")]
        target_norm = target.replace("\\", "/")
        for arg in args:
            if not arg or arg in ("node", "node.exe", "--test") or arg.startswith("-"):
                continue
            arg_norm = arg.replace("\\", "/")
            if target_norm == arg_norm or target_norm.endswith("/" + arg_norm) or target_norm.endswith(arg_norm):
                return False
    if _node_test_context(lines, command):
        return True
    for candidate in _node_test_stack_paths(lines):
        norm = candidate.replace("\\", "/")
        parts = [part for part in norm.split("/") if part]
        for start in range(len(parts)):
            if is_test_path("/".join(parts[start:])):
                return True
    return False


def _normalize_pytest_counts(raw):
    counts = {}
    for number, name in PYTEST_COUNT_RE.findall(raw or ""):
        name = re.sub(r"\s+", " ", name).strip()
        key = {"error": "errors", "warning": "warnings"}.get(name, name)
        key = key.replace(" ", "_")
        counts[key] = counts.get(key, 0) + int(number)
    return counts


def _format_counts(counts):
    keys = (
        "passed", "failed", "errors", "skipped", "pending", "todo",
        "xfailed", "xpassed", "ignored", "cancelled", "deselected", "warnings",
        "subtests_passed", "subtests_failed", "subtests_skipped", "subtests_xfailed",
        "subtests_xpassed",
    )
    return ", ".join("%d %s" % (counts[key], key) for key in keys if counts.get(key))


def _evidence_from_counts(counts, runner, allow_skipped=False):
    counts = {k: int(v) for k, v in counts.items() if isinstance(v, int)}
    out = {k: counts[k] for k in (
        "passed", "failed", "errors", "skipped", "pending", "todo",
        "xfailed", "xpassed", "ignored", "cancelled",
        "subtests_passed", "subtests_failed", "subtests_skipped", "subtests_xfailed",
        "subtests_xpassed",
    ) if counts.get(k)}
    # Subtests never count as top-level passed tests: at least one real test must pass.
    passed = counts.get("passed", 0)
    failed = (
        counts.get("failed", 0)
        + counts.get("errors", 0)
        + counts.get("subtests_failed", 0)
    )
    skipped = counts.get("skipped", 0) + counts.get("pending", 0) + counts.get("todo", 0)
    skipped += counts.get("ignored", 0) + counts.get("cancelled", 0)
    skipped += counts.get("subtests_skipped", 0) + counts.get("subtests_xfailed", 0)
    skipped += counts.get("subtests_xpassed", 0)
    xfailed = counts.get("xfailed", 0)
    xpassed = counts.get("xpassed", 0)
    if failed > 0:
        return {"evidence": "failed", "counts": out, "note": "%s reported failed tests (%s) but exited 0." % (runner, _format_counts(out))}
    if passed >= 1 and (allow_skipped or (skipped == 0 and xfailed == 0 and xpassed == 0)):
        note = None
        if allow_skipped and (skipped or xfailed or xpassed):
            note = (
                "%s exited 0 with passed tests alongside skipped/xfailed/xpassed results (%s); accepted because "
                "pass-evidence = 'summary-allow-skipped'." % (runner, _format_counts(out))
            )
        return {"evidence": "passed", "counts": out, "note": note}
    if skipped > 0:
        return {
            "evidence": "skipped",
            "counts": out,
            "note": "%s exited 0 but did not pass all tests (%s); skipped/pending/subtest-skipped tests do not count as passing evidence (pass-evidence = 'summary-allow-skipped' allows skips when at least one real test passed)." % (runner, _format_counts(out)),
        }
    if xfailed > 0:
        return {
            "evidence": "xfailed",
            "counts": out,
            "note": "%s exited 0 but not all tests passed (%s); xfailed tests do not count as passing evidence." % (runner, _format_counts(out)),
        }
    if xpassed > 0:
        return {
            "evidence": "xpassed",
            "counts": out,
            "note": "%s exited 0 but only reported xpassed tests (%s); xpassed tests do not count as passing evidence." % (runner, _format_counts(out)),
        }
    return {
        "evidence": "no_tests",
        "counts": out,
        "note": "%s exited 0 but reported no passed tests (%s); subtests alone do not count as a passed test." % (runner, _format_counts(out) or "no tests"),
    }


def _pytest_summary_candidates_indexed(lines):
    """Return [(line_index, kind, counts)] for every pytest terminal summary line."""
    candidates = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        match = PYTEST_SUMMARY_COUNTS_RE.match(stripped)
        if match:
            candidates.append((index, "summary", _normalize_pytest_counts(match.group("counts"))))
        elif re.match(r"^no tests ran in \d", stripped) or PYTEST_COLLECTED_RE.match(stripped):
            candidates.append((index, "no_tests", {}))
    return candidates


def _pytest_summary_candidates(lines):
    """Return [(kind, counts)] for every pytest terminal summary line in the output."""
    return [(kind, counts) for _, kind, counts in _pytest_summary_candidates_indexed(lines)]


def _pytest_claimed_collection_error(lines, command=""):
    """True when pytest's own summary claims a collection error (not just test output).

    Only summary lines after the last real FAILURES/ERRORS section count: with `-s`, a test can
    print `=== ERRORS ===`, a banner and even `1 error in ...` before pytest's real failure section
    and terminal summary. A real collection error has its ERRORS section (or Interrupted) followed
    by a terminal `N error(s) in ...` and/or a real short-summary `ERROR path` entry.
    """
    scan = _strip_pytest_captured(lines, command)
    core = _pytest_core_scan(scan)
    last_failure = max(
        [i for i, line in enumerate(core) if _section_name(line) in ("FAILURES", "ERRORS")],
        default=-1,
    )
    for index in range(last_failure + 1, len(core)):
        match = PYTEST_SUMMARY_COUNTS_RE.match(core[index].strip())
        if match and _normalize_pytest_counts(match.group("counts")).get("errors", 0) > 0:
            return True
    entries = _pytest_short_summary_entries(scan)
    if entries:
        for entry in entries:
            if entry.startswith("ERROR "):
                return True
    return False


def _unittest_summary(lines):
    """Return (list of Ran counts, list of OK/FAILED result lines)."""
    runs = []
    results = []
    for line in lines:
        stripped = line.strip()
        match = UNITTEST_RAN_RE.match(stripped)
        if match:
            runs.append(int(match.group(1)))
        if UNITTEST_RESULT_RE.match(stripped):
            results.append(stripped)
    return runs, results


def _pytest_pass_evidence(lines, allow_skipped=False):
    candidates = _pytest_summary_candidates_indexed(lines)
    if len(candidates) > 1:
        # Test output printed with -s can look like a summary line, but it appears before pytest's
        # progress output; a real terminal summary is printed after it. Post-summary text (atexit,
        # a wrapper running pytest twice) appears after the first progress line too, so it still
        # leaves multiple candidates and is rejected as ambiguous.
        first_progress = next(
            (index for index, line in enumerate(lines) if PYTEST_PROGRESS_RE.match(line)),
            None,
        )
        if first_progress is not None:
            candidates = [item for item in candidates if item[0] > first_progress]
    if len(candidates) > 1:
        return {
            "evidence": "summary_missing",
            "note": (
                "multiple pytest summary lines were found in the output (for example output printed "
                "by a test after pytest's summary, such as atexit output, or a wrapper running pytest "
                "more than once); pass evidence is ambiguous and is not accepted."
            ),
        }
    if candidates:
        _, kind, counts = candidates[0]
        if kind == "summary":
            return _evidence_from_counts(counts, "pytest", allow_skipped=allow_skipped)
        return {
            "evidence": "no_tests",
            "note": "exited 0 but pytest ran no tests (no tests ran / collect-only).",
        }
    if any(_section_name(line) == "test session starts" for line in lines):
        return {
            "evidence": "summary_missing",
            "note": "exited 0 but no pytest pass summary was found in its output (for example -p no:terminal or a wrapper that hides pytest output).",
        }
    return None


def _unittest_pass_evidence(lines, allow_skipped=False):
    runs, results = _unittest_summary(lines)
    if not runs:
        return None
    if len(runs) != 1 or len(results) != 1:
        return {
            "evidence": "summary_missing",
            "note": (
                "unittest printed multiple or ambiguous Ran/OK summary lines (for example output "
                "printed by tests after unittest's summary); pass evidence is ambiguous and is not accepted."
            ),
        }
    ran = runs[0]
    result = results[0]
    if result.startswith("FAILED"):
        return {"evidence": "failed", "note": "unittest reported FAILED but exited 0."}
    counts = {"passed": ran, "skipped": 0, "xfailed": 0, "xpassed": 0}
    inner = result[len("OK"):].strip()
    if inner.startswith("(") and inner.endswith(")"):
        body = inner[1:-1]
        for key, needle in (("skipped", "skipped"), ("xfailed", "expected failures"), ("xpassed", "unexpected successes")):
            found = re.search(r"%s=(\d+)" % needle, body)
            if found:
                counts[key] = int(found.group(1))
    if ran == 0 and counts["skipped"] == 0 and counts["xfailed"] == 0 and counts["xpassed"] == 0:
        return {"evidence": "no_tests", "note": "exited 0 but unittest ran 0 tests."}
    if counts["skipped"] == 0 and counts["xfailed"] == 0 and counts["xpassed"] == 0 and ran >= 1:
        return {"evidence": "passed", "counts": {"passed": ran}}
    counts["passed"] = max(0, ran - counts["skipped"] - counts["xfailed"] - counts["xpassed"])
    out = {k: v for k, v in counts.items() if v}
    if allow_skipped and counts["passed"] >= 1:
        return {
            "evidence": "passed",
            "counts": out,
            "note": (
                "unittest exited 0 with passed tests alongside skipped/expected-failure/unexpected-success "
                "results (%s); accepted "
                "because pass-evidence = 'summary-allow-skipped'." % _format_counts(out)
            ),
        }
    if counts["skipped"] > 0:
        return {"evidence": "skipped", "counts": out, "note": "unittest exited 0 but did not pass all tests (%s); skipped tests do not count as passing evidence (pass-evidence = 'summary-allow-skipped' allows skips when at least one real test passed)." % _format_counts(out)}
    if counts["xfailed"] > 0:
        return {"evidence": "xfailed", "counts": out, "note": "unittest exited 0 but had expected failures (%s); xfailed tests do not count as passing evidence." % _format_counts(out)}
    return {"evidence": "xpassed", "counts": out, "note": "unittest exited 0 but had unexpected successes (%s); these do not count as passing evidence." % _format_counts(out)}


def _jest_pass_evidence(lines, allow_skipped=False):
    body = None
    for line in lines:
        match = re.match(r"^Tests:\s*(.+)$", line.strip())
        if match:
            body = match.group(1)
    if body is None:
        return None
    counts = {}
    for number, name in re.findall(r"(\d+)\s+(passed|failed|skipped|pending|todo|total)", body):
        if name != "total":
            counts[name] = counts.get(name, 0) + int(number)
    return _evidence_from_counts(counts, "jest", allow_skipped=allow_skipped)


def _mocha_pass_evidence(lines, allow_skipped=False):
    counts = {}
    for line in lines:
        stripped = line.strip()
        for pattern, key in (("passing", "passed"), ("pending", "skipped"), ("failing", "failed")):
            match = re.match(r"^(\d+)\s+%s\b" % pattern, stripped)
            if match:
                counts[key] = int(match.group(1))
    if not counts:
        return None
    return _evidence_from_counts(counts, "mocha", allow_skipped=allow_skipped)


def _node_test_pass_evidence(lines, allow_skipped=False):
    counts = {}
    for line in lines:
        match = re.match(
            r"^(?:#|ℹ)\s+(tests|suites|pass|fail|cancelled|skipped|todo)\s+(\d+)\s*$", line.strip()
        )
        if match:
            key = {"pass": "passed", "fail": "failed"}.get(match.group(1), match.group(1))
            counts[key] = int(match.group(2))
    if "tests" not in counts:
        return None
    counts.pop("tests", None)
    counts.pop("suites", None)
    return _evidence_from_counts(counts, "node --test", allow_skipped=allow_skipped)


def _cargo_pass_evidence(lines, allow_skipped=False):
    counts = {"passed": 0, "failed": 0, "ignored": 0}
    found = False
    for line in lines:
        match = re.match(
            r"^test result:\s+(\w+)\.\s+(\d+) passed;\s+(\d+) failed;\s+(\d+) ignored;", line.strip()
        )
        if match:
            found = True
            counts["passed"] += int(match.group(2))
            counts["failed"] += int(match.group(3))
            counts["ignored"] += int(match.group(4))
            if match.group(1) != "ok":
                counts["failed"] += 1
    if not found:
        return None
    return _evidence_from_counts(counts, "cargo test", allow_skipped=allow_skipped)


def _go_pass_evidence(lines, allow_skipped=False):
    ok = False
    no_test_files = False
    passed = 0
    skipped = 0
    failed = 0
    for line in lines:
        stripped = line.strip()
        if re.match(r"^ok\s+\S+", stripped):
            ok = True
        elif re.match(r"^\?\s+\S+\s+\[no test files\]", stripped):
            no_test_files = True
        if stripped.startswith("--- PASS:"):
            passed += 1
        elif stripped.startswith("--- SKIP:"):
            skipped += 1
        elif stripped.startswith("--- FAIL:"):
            failed += 1
    if not ok and not no_test_files:
        return None
    if not ok:
        return {"evidence": "no_tests", "note": "exited 0 but Go reported no test files."}
    counts = {"passed": passed, "skipped": skipped, "failed": failed}
    if failed > 0:
        return {"evidence": "failed", "counts": {k: v for k, v in counts.items() if v}, "note": "go test reported failing tests but exited 0."}
    if passed == 0 and skipped == 0:
        return {
            "evidence": "summary_missing",
            "note": (
                "go test exited 0 with 'ok' but printed no per-test '--- PASS' lines (-v output); "
                "without -v a skipped test (t.Skip) looks the same as a passing test, so non-verbose "
                "go output is not positive pass evidence. Run 'go test -v' or set "
                "pass-evidence = \"exit-code\" to accept the exit code alone."
            ),
        }
    if skipped > 0:
        if allow_skipped and passed >= 1:
            return {
                "evidence": "passed",
                "counts": {"passed": passed, "skipped": skipped},
                "note": (
                    "go test exited 0 with passed tests alongside skipped tests (%d passed, %d skipped); accepted "
                    "because pass-evidence = 'summary-allow-skipped'." % (passed, skipped)
                ),
            }
        return {"evidence": "skipped", "counts": {k: v for k, v in counts.items() if v}, "note": "go test exited 0 but showed skipped tests (--- SKIP); skipped tests do not count as passing evidence (run with -v; pass-evidence = 'summary-allow-skipped' allows skips when at least one test passed)."}
    return {"evidence": "passed", "counts": {"passed": passed}}


def _pass_evidence(output, command, allow_skipped=False):
    """Classify how an exit-0 run earned its exit code (positive pass evidence or not)."""
    text = _strip_ansi(output or "")
    lines = text.splitlines()
    command = command or ""
    if PYTEST_CMD_RE.search(command) or _looks_like_pytest(lines, command):
        result = _pytest_pass_evidence(lines, allow_skipped=allow_skipped)
        if result is not None:
            return result
        return {
            "evidence": "summary_missing",
            "note": "exited 0 but no pytest pass summary was found in its output (for example -p no:terminal or a wrapper that hides pytest output).",
        }
    if UNITTEST_CMD_RE.search(command) or _looks_like_unittest(lines, command):
        result = _unittest_pass_evidence(lines, allow_skipped=allow_skipped)
        if result is not None:
            return result
        return {"evidence": "summary_missing", "note": "exited 0 but no unittest summary (Ran N tests / OK) was found in its output."}
    for parser in (_jest_pass_evidence, _mocha_pass_evidence, _node_test_pass_evidence, _cargo_pass_evidence, _go_pass_evidence):
        result = parser(lines, allow_skipped=allow_skipped)
        if result is not None:
            return result
    for name, pattern in KNOWN_RUNNER_CMD_RE.items():
        if pattern.search(command):
            return {
                "evidence": "summary_missing",
                "note": "exited 0 but no recognised %s pass summary was found in its output." % name,
            }
    return {
        "evidence": "exit_code_only",
        "note": "exited 0 but its output contains no recognised test-pass summary (custom runner). Pass evidence is required by default; set pass-evidence = \"exit-code\" to accept exit code 0 alone.",
    }


def _classify_failure_detail(output, exit_code=None, command=""):
    text = _strip_ansi(output or "")
    lines = text.splitlines()
    command = command or ""
    pytest_runner = _looks_like_pytest(lines, command)
    unittest_runner = not pytest_runner and _looks_like_unittest(lines, command)

    # 1. Collection / startup load failures.
    if pytest_runner:
        scan = _pytest_core_scan(_strip_pytest_captured(lines, command))
        if any(pattern.match(line) for line in scan for pattern in PYTEST_STARTUP_LOAD_PATTERNS):
            return "load_error", "pytest could not start because a plugin, conftest or test module failed to import; this is a load error, not a failing test."
        if _pytest_collection_error(lines, command):
            return "load_error", None
    elif unittest_runner:
        pass  # unittest import failures are reported by ERROR blocks (step 3).
    else:
        if any(pattern.match(line) for line in lines for pattern in OTHER_LOAD_PATTERNS):
            return "load_error", None
        if _node_test_load_error(lines, command):
            return "load_error", None

    # 2. Runner-level environment failures. Only when the runner never ran tests: once tests
    #    ran, arbitrary text printed by a test must not be mistaken for a runner diagnostic.
    pytest_ran = pytest_runner and _pytest_ran(lines, command)
    unittest_ran = unittest_runner and _unittest_ran(lines)
    if not pytest_ran and not unittest_ran:
        if any(pattern.match(line) for line in lines for pattern in ENVIRONMENT_LINE_PATTERNS):
            return "environment_error", None

    # 3. Import failures raised while tests ran (e.g. a lazy import of a module that only
    #    exists on head). pytest prints the raised exception as the first "E" line of a
    #    failure block; an assertion whose message mentions an exception is preceded by an
    #    "E   AssertionError:" line, so it stays a test failure. --tb=native tracebacks are
    #    handled by tracking the first exception line of the final traceback.
    if pytest_runner:
        if _pytest_reports_import_error(lines, command):
            return "load_error", None
    elif unittest_runner:
        if _unittest_reports_import_error(lines):
            return "load_error", None
    elif _plain_import_traceback(lines):
        return "load_error", None

    # 4. Pytest exit codes that mean tests did not run properly, unless the output shows
    #    failing tests (wrappers such as make exit 2 even when pytest reported failures).
    reported_failures = pytest_runner and _pytest_reported_failures(lines, command)
    if pytest_runner and exit_code in (2, 3, 4, 5) and not reported_failures:
        return "environment_error", None

    # 5. A pytest command that never ran tests and printed no failure summary is an
    #    environment/startup problem, never a behavioural test failure.
    if pytest_runner and not pytest_ran and not reported_failures:
        return "environment_error", "pytest exited without running tests and without a test-failure summary; treating the run as an environment/startup error."

    # 6. Pytest reported failing tests but printed no failure detail (for example
    #    --no-summary, --tb=no -rN): an assertion failure and a lazy import cannot be told
    #    apart, so do not certify a behavioural failure.
    if pytest_runner and reported_failures and not _pytest_has_failure_detail(lines, command):
        return "load_error", (
            "pytest reported failed test(s) but printed no failure detail (output-suppressing flags such as "
            "--no-summary or --tb=no -rN?); treating the failure as an unconfirmed load error rather than "
            "a behavioural failure."
        )

    # 7. A recognised runner that exits non-zero although its own summary reports no failed
    #    tests (pytest-cov --cov-fail-under, `pytest && lint`, wrapper scripts) is a tooling or
    #    wrapper failure, not a behavioural test failure. Treating it as test_failure could turn
    #    a test that also passed on base into a false PROVEN.
    if pytest_runner and not reported_failures and exit_code not in (0, None):
        candidates = _pytest_summary_candidates(
            _pytest_core_scan(_strip_pytest_captured(lines, command))
        )
        if candidates:
            if len(candidates) == 1:
                kind, counts = candidates[0]
                detail = ": " + _format_counts(counts) if kind == "summary" and counts else ""
                return "environment_error", (
                    "pytest exited non-zero although its summary reports no failed tests%s; treating "
                    "this as an environment/tooling failure (for example a coverage threshold, lint "
                    "step or wrapper script) rather than a behavioural test failure." % detail
                )
            return "environment_error", (
                "pytest exited non-zero with multiple/ambiguous summary lines and no confirmed "
                "failing-test entry; treating this as an environment/tooling failure rather than a "
                "behavioural test failure."
            )
    if unittest_runner and exit_code not in (0, None):
        runs, results = _unittest_summary(lines)
        # Multiple Ran/OK pairs (a wrapper running unittest more than once) with no FAILED result
        # are still all-passed output: never a behavioural test failure.
        if results and all(result.startswith("OK") for result in results):
            if not _unittest_reports_import_error(lines):
                return "environment_error", (
                    "unittest exited non-zero although its summary reports %s; treating this as "
                    "an environment/tooling failure (for example a wrapper script or coverage "
                    "step) rather than a behavioural test failure." % results[-1]
                )

    if exit_code in (126, 127):
        return "environment_error", None
    return "test_failure", None


def classify_failure(output: str, exit_code=None, command="") -> str:
    """Classify a failed test run as ``load_error``, ``environment_error`` or ``test_failure``."""
    return _classify_failure_detail(output, exit_code=exit_code, command=command)[0]


def _test_child_env():
    """Env overrides that remove GitHub workflow command files/tokens from test children."""
    return {name: None for name in CHILD_ENV_VARS_TO_SCRUB}


def _decode(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def run_tests(cwd, command, timeout, output_limit=8000, env=None, pass_evidence="summary") -> RunResult:
    started = time.monotonic()
    try:
        proc = run(command, cwd=cwd, timeout=timeout, env=env)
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
        info = _pass_evidence(
            output, command, allow_skipped=(pass_evidence == "summary-allow-skipped")
        )
        counts = info.get("counts") or {}
        return RunResult(
            command=command,
            exit_code=0,
            status="passed",
            failure_kind=None,
            duration_s=round(elapsed, 2),
            output_tail=truncate(output, output_limit),
            evidence=info.get("evidence"),
            passed=counts.get("passed"),
            skipped=counts.get("skipped"),
            failed=counts.get("failed"),
            xfailed=counts.get("xfailed"),
            xpassed=counts.get("xpassed"),
            note=info.get("note"),
        )
    kind, note = _classify_failure_detail(output, exit_code=proc.returncode, command=command)
    return RunResult(
        command=command,
        exit_code=proc.returncode,
        status="failed",
        failure_kind=kind,
        duration_s=round(elapsed, 2),
        output_tail=truncate(output, output_limit),
        note=note,
    )


def _resolve_selection(test_files, test_globs, config_files, config_globs):
    """Explicit CLI/API files/globs win over base-ref config (files win over globs)."""
    if test_files:
        return list(test_files), None, False
    if test_globs:
        return None, list(test_globs), False
    if config_files:
        return list(config_files), None, True
    return None, (list(config_globs) or None), bool(config_globs)


def _positive_pass(run, pass_evidence):
    if run is None or run.status != "passed":
        return False
    if run.evidence == "passed":
        return True
    if pass_evidence == "exit-code" and run.evidence in ("exit_code_only", "summary_missing"):
        return True
    return False


def _run_note(run, pass_evidence):
    if run is None or not run.note:
        return None
    if (
        pass_evidence == "exit-code"
        and run.status == "passed"
        and run.evidence in ("exit_code_only", "summary_missing")
    ):
        return (
            "exited 0 without a recognised test-pass summary; accepted from the exit code alone "
            "because pass-evidence = 'exit-code'."
        )
    return run.note


def _non_test_note(paths):
    return (
        "Changed files NOT applied to the base worktree: " + ", ".join(paths) + ". "
        "Only selected changed tests and recognised test-harness files are applied to base, so the "
        "red run judges base code against head tests. Unselected test-path files (fixtures/helpers), "
        "changed source text and data files are not reverted on base; tests that read them or inspect "
        "the checkout can pass at head for reasons unrelated to a behavioural fix; review the "
        "non-test diff."
    )


def verify(
    repo,
    base,
    head="HEAD",
    test_command=None,
    test_files=None,
    test_globs=None,
    timeout=None,
    pass_evidence=None,
) -> VerifyResult:
    """Check that the tests changed between base and head fail on base and pass on head.

    The test command, test selection, timeout and pass-evidence mode come from the failtopass
    config at the base ref (``.failtopass.toml`` or ``[tool.failtopass]`` in ``pyproject.toml``),
    never from the working tree or the head commit: a pull request controls head, so it must not
    be able to choose the command that grades it. Explicit arguments (``--test-cmd`` from a
    trusted workflow, ``--test-file``, ``--test-glob``, ``--timeout``, ``--pass-evidence``)
    override the base config.

    Changed test-harness files (``conftest.py``, ``pytest.ini``, ``pytest.toml``, ``pyproject.toml``,
    ``package.json``, ``Makefile``, ...) are applied to the base worktree together with the
    changed tests so both runs execute under the same harness. They are trusted, PR-controlled
    code, like the tests themselves; see gitops.py for the residual trust assumption.

    An exit-0 run only counts as passed when the runner's output shows at least one real test
    passed and no test was skipped/xfailed (pass-evidence = 'summary', the default).
    pass-evidence = 'summary-allow-skipped' accepts passed >= 1 with skipped/xfailed tests (all-
    skipped runs are still rejected); pass-evidence = 'exit-code' accepts custom runners without a
    recognised summary from the exit code alone (recognised skip/xfail summaries are still rejected).
    """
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

    explicit_command = test_command is not None
    try:
        config = load_config_from_ref(repo, base_sha)
    except ConfigError as exc:
        if explicit_command:
            config = {}
            result.notes.append(
                "Could not read failtopass config at base (%s); continuing with explicit arguments "
                "only (config test-files/test-globs/timeout/pass-evidence were not applied)." % exc
            )
        else:
            result.notes.append(str(exc))
            return result

    explicit_selection = bool(test_files or test_globs)
    try:
        config_files = cfg_list(config, "test-files", "test_files")
        config_globs = cfg_list(config, "test-globs", "test_globs")
    except ConfigError as exc:
        if explicit_selection or explicit_command:
            config_files, config_globs = [], []
            if explicit_selection:
                result.notes.append(
                    "Ignoring malformed test selection in the base config because explicit "
                    "--test-file/--test-glob arguments were given: %s" % exc
                )
            else:
                result.notes.append(
                    "Ignoring malformed test selection in the base config because an explicit "
                    "--test-cmd was given; built-in test selection will be used: %s" % exc
                )
        else:
            result.notes.append(str(exc))
            return result

    selected_files, selected_globs, selection_from_config = _resolve_selection(
        test_files, test_globs, config_files, config_globs
    )

    try:
        changes = diff_changes(repo, base_sha, head_sha)
    except GitError as exc:
        result.notes.append(str(exc))
        return result

    changed_all = []
    head_paths = []
    deleted_paths = []
    for status, old_path, new_path in changes:
        letter = status[:1]
        if new_path is not None:
            changed_all.extend(path for path in (old_path, new_path) if path)
            if new_path:
                head_paths.append(new_path)
            if old_path and letter == "R":
                deleted_paths.append(old_path)
        elif old_path:
            changed_all.append(old_path)
            if letter == "D":
                deleted_paths.append(old_path)
            else:
                head_paths.append(old_path)
    changed_all = list(dict.fromkeys(changed_all))

    tests, missing = select_test_files(head_paths, explicit=selected_files, globs=selected_globs)
    # Harness files are never passed to the test runner as test arguments; they travel in the
    # base-side patch instead. Explicitly selected harness paths are ignored as test cases.
    selected_harness = [path for path in tests if is_harness_path(path)]
    tests = [path for path in tests if not is_harness_path(path)]
    deleted_tests = [
        path for path in deleted_paths
        if not is_harness_path(path)
        and matches_test_selection(path, explicit=selected_files, globs=selected_globs)
    ]
    deleted_tests = list(dict.fromkeys(deleted_tests))
    result.harness_files = [path for path in changed_all if is_harness_path(path)]
    applied = set(tests) | set(deleted_tests) | set(result.harness_files)
    # Everything changed in the PR that is not applied to the base worktree: changed source/data
    # files AND test-path files that were not selected (fixtures, helpers, unselected tests).
    # The JSON key keeps its historical name for compatibility; the note/report wording reflects
    # the broader meaning.
    result.non_test_files = [path for path in changed_all if path not in applied]
    non_test_note = _non_test_note(result.non_test_files) if result.non_test_files else None

    if missing:
        prefix = (
            "Configured test-files are not changed between base and head: "
            if selection_from_config
            else "These --test-file paths are not changed between base and head: "
        )
        result.notes.append(prefix + ", ".join(missing))
    if not tests:
        result.verdict = "no_tests"
        if deleted_tests:
            result.notes.append(
                "No test files were added or modified between base and head; these test files were "
                "deleted or renamed away: " + ", ".join(deleted_tests)
                + ". A deletion alone cannot demonstrate a fix, so there is nothing to run."
            )
            if selected_harness:
                result.notes.append(
                    "Only test-harness files were selected (" + ", ".join(selected_harness)
                    + "); harness files are applied to the base patch with test changes, not run as tests."
                )
        elif selected_harness:
            result.notes.append(
                "No test files were changed between base and head. Pass --test-file / --test-glob "
                "or configure test-files/test-globs if the project uses a different naming convention."
            )
            result.notes.append(
                "Only test-harness files were selected (" + ", ".join(selected_harness)
                + "); harness files are applied to the base patch with test changes, not run as tests."
            )
        elif result.harness_files:
            result.notes.append(
                "No test files were changed; only test-harness files changed ("
                + ", ".join(result.harness_files)
                + "). Harness files are applied to the base patch together with tests and are not run "
                "as tests, so there is nothing to verify."
            )
        else:
            result.notes.append(
                "No test files were changed between base and head. Pass --test-file / --test-glob "
                "or configure test-files/test-globs if the project uses a different naming convention."
            )
        if non_test_note:
            result.notes.append(non_test_note)
        return result

    # From here on we need a runnable command; no_tests above deliberately wins over a missing
    # or broken test command so --fail-on-no-tests works in repos without base config.
    result.test_files = tests
    if test_command is None:
        test_command = cfg_get(config, "test-command", "test_cmd", default=None)
    if test_command is not None and not isinstance(test_command, str):
        result.notes.append("Config value test-command must be a string (got %r)." % (test_command,))
        return result
    if test_command is None or not test_command.strip():
        if test_command is not None:
            result.notes.append(
                "The test command is empty. Pass a non-empty --test-cmd or set test-command in the "
                "base config."
            )
        elif not TOML_AVAILABLE:
            result.notes.append(
                "No test command configured at base %s, and TOML config is unavailable on this "
                "Python (3.10 without tomli), so base config files were not read. Pass --test-cmd "
                "(and --test-file/--test-glob/--timeout as needed)." % base_sha
            )
        else:
            result.notes.append(
                "No test command configured at base %s. Add test-command to .failtopass.toml or "
                "[tool.failtopass] in pyproject.toml on the base ref, or pass --test-cmd "
                "(for example: pytest -q {tests})." % base_sha
            )
        return result

    if timeout is None:
        timeout = cfg_get(config, "timeout", default=900)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        result.notes.append("timeout must be a positive integer number of seconds (got %r)." % (timeout,))
        return result
    if pass_evidence is None:
        pass_evidence = cfg_get(config, "pass-evidence", "pass_evidence", default="summary")
    if pass_evidence is None:
        pass_evidence = "summary"
    if pass_evidence not in PASS_EVIDENCE_MODES:
        result.notes.append(
            "pass-evidence must be one of %s (got %r)." % (", ".join(PASS_EVIDENCE_MODES), pass_evidence)
        )
        return result

    # Symlinked harness files cannot be applied symmetrically: the base worktree would get a
    # link whose target resolves (or dangles) differently on base vs head (POSIX). Reject them.
    symlinked_harness = []
    for path in result.harness_files:
        try:
            mode = file_mode(repo, head_sha, path)
        except GitError:
            mode = None
        if mode == "120000":
            symlinked_harness.append(path)
    if symlinked_harness:
        result.notes.append(
            "Refusing to verify: these changed test-harness files are symlinks at head: "
            + ", ".join(symlinked_harness)
            + ". A symlinked harness file would be applied to the base worktree as a link that can "
            "resolve differently (or dangle) on base vs head. Commit the content as a regular file "
            "or narrow the selection."
        )
        return result

    try:
        command = build_test_command(test_command, tests)
    except TestPathError as exc:
        result.notes.append(str(exc))
        return result
    result.test_command = command
    patch_paths = list(dict.fromkeys(tests + deleted_tests + result.harness_files))

    if non_test_note:
        result.notes.append(non_test_note)
    if result.harness_files:
        result.notes.append(
            "Test-harness files from the change were applied to the base worktree as well: "
            + ", ".join(result.harness_files)
        )

    tmp = Path(tempfile.mkdtemp(prefix="failtopass-"))
    base_wt = tmp / "base"
    head_wt = tmp / "head"
    try:
        try:
            add_worktree(repo, base_sha, base_wt)
            add_worktree(repo, head_sha, head_wt)
            common = merge_base(repo, base_sha, head_sha)
            patch = diff_patch(repo, common, head_sha, patch_paths)
            applied_patch = apply_patch(base_wt, patch)
            if applied_patch.returncode != 0:
                result.notes.append(
                    "Could not apply the test and harness patch to base: "
                    + (applied_patch.stderr or applied_patch.stdout).strip()[:800]
                )
                return result
        except GitError as exc:
            result.notes.append(str(exc))
            return result

        child_env = _test_child_env()
        red = run_tests(base_wt, command, timeout, env=child_env, pass_evidence=pass_evidence)
        green = run_tests(head_wt, command, timeout, env=child_env, pass_evidence=pass_evidence)
        result.red = red
        result.green = green

        red_env = red.failure_kind == "environment_error"
        green_env = green.failure_kind == "environment_error"
        red_pass = _positive_pass(red, pass_evidence)
        green_pass = _positive_pass(green, pass_evidence)
        for label, run_result in (("Base run", red), ("Head run", green)):
            note = _run_note(run_result, pass_evidence)
            if note:
                result.notes.append("%s: %s" % (label, note))

        if red_env or green_env:
            result.verdict = "error"
            result.notes.append(
                "The test command could not run properly (environment error), so no evidence was produced."
            )
        elif red.status == "timeout" or green.status == "timeout":
            result.verdict = "error"
            result.notes.append("A test run timed out.")
        elif green.status == "failed":
            if red.status == "failed":
                if red.failure_kind == "load_error" and green.failure_kind == "load_error":
                    result.verdict = "inconclusive"
                    result.notes.append(
                        "The tests could not load on base or head (import/collection/startup error), so no "
                        "evidence was produced."
                    )
                elif green.failure_kind == "load_error":
                    result.verdict = "head_failed"
                    result.notes.append(
                        "The tests fail on base and could not load on head (import/collection/startup error), "
                        "so the change is not verified."
                    )
                else:
                    result.verdict = "head_failed"
                    result.notes.append("The tests fail on head as well, so the change is not verified.")
            elif red.status == "passed":
                if red_pass:
                    result.verdict = "head_failed"
                    if green.failure_kind == "load_error":
                        result.notes.append(
                            "The changed tests pass on base but could not load on head (import/collection/startup error)."
                        )
                    else:
                        result.notes.append(
                            "The changed tests pass on base but fail on head (regression or environment difference)."
                        )
                else:
                    result.verdict = "head_failed"
                    result.notes.append(
                        "The changed tests fail on head, and the base run exited 0 without positive pass "
                        "evidence; the change is not verified."
                    )
            else:
                result.verdict = "error"
                result.notes.append("Unexpected run state; no evidence was produced.")
        else:  # green.status == "passed" (exit 0)
            if not green_pass:
                result.verdict = "inconclusive"
                result.notes.append(
                    "The changed tests did not produce a passing run on head (pass evidence: %s); skipped, "
                    "xfailed, empty or unverified runs are not evidence of a fix."
                    % (green.evidence or "unknown")
                )
            elif red_pass:
                result.verdict = "not_proven"
                result.notes.append("The changed tests also pass on base, so they do not demonstrate the fix.")
            elif red.status == "failed":
                if red.failure_kind == "load_error":
                    result.verdict = "inconclusive"
                    result.notes.append(
                        "The tests could not load on base (import/collection/startup error), so a failure there "
                        "does not by itself demonstrate the bug. Consider a self-contained regression test."
                    )
                else:
                    result.verdict = "proven"
            else:
                result.verdict = "inconclusive"
                result.notes.append(
                    "The base run exited 0 but did not produce positive evidence that the changed tests passed "
                    "(pass evidence: %s); the gate cannot show the tests fail without the fix."
                    % (red.evidence or "unknown")
                )
        return result
    finally:
        remove_worktree(repo, base_wt)
        remove_worktree(repo, head_wt)
        try:
            tmp.rmdir()
        except OSError:
            pass


# --- Markdown rendering -----------------------------------------------------
#
# Test output, test filenames and the formatted command are pull-request controlled. The
# report is written to GITHUB_STEP_SUMMARY in the Action, so untrusted text is placed in code
# spans / code blocks whose delimiters are computed from the content, and tool notes are
# Markdown-escaped. The verdict, SHAs and section headings are trusted and stay outside.

_MARKDOWN_SPECIAL_RE = re.compile(r"([\\`*_\[\]<>#|~])")


def _single_line(text):
    return re.sub(r"[\r\n\t]+", " ", str(text))


def inline_code(text):
    """Render untrusted inline text as a Markdown code span (no links/HTML/emphasis)."""
    value = _single_line(text)
    runs = [len(match) for match in re.findall(r"`+", value)]
    ticks = "`" * (max(runs, default=0) + 1)
    if not value:
        return ticks + ticks
    if value[0] in "` " or value[-1] in "` ":
        # CommonMark strips one leading/trailing space when both are present; the padding keeps
        # leading/trailing backticks and spaces inside the span from merging with the delimiter.
        return ticks + " " + value + " " + ticks
    return ticks + value + ticks


def fenced_code(text):
    """Return a fenced code block whose fence cannot be closed by its content."""
    content = (text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    runs = {
        char: [len(match) for match in re.findall(re.escape(char) + "+", content)]
        for char in ("~", "`")
    }
    char = "~" if max(runs["~"], default=0) <= max(runs["`"], default=0) else "`"
    fence = char * max(3, max(runs[char], default=0) + 1)
    return "\n".join([fence, content, fence])


def escape_markdown_text(text):
    """Escape untrusted text rendered outside code spans/blocks (e.g. bullet notes)."""
    return _MARKDOWN_SPECIAL_RE.sub(r"\\\1", _single_line(text))


def _render_run(label, run_result):
    lines = []
    lines.append("### " + label)
    lines.append("")
    if run_result is None:
        lines.append("Not run.")
        lines.append("")
        return lines
    lines.append("- command: " + inline_code(run_result.command))
    lines.append("- exit code: %s" % run_result.exit_code)
    lines.append("- status: " + run_result.status)
    if run_result.failure_kind:
        lines.append("- failure kind: " + run_result.failure_kind)
    if run_result.evidence:
        lines.append("- pass evidence: " + run_result.evidence)
    lines.append("- duration: %.2fs" % run_result.duration_s)
    lines.append("")
    if run_result.output_tail.strip():
        lines.extend(fenced_code(run_result.output_tail).split("\n"))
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
    if result.test_files:
        lines.append("- test files: " + ", ".join(inline_code(path) for path in result.test_files))
    else:
        lines.append("- test files: (none)")
    if result.harness_files:
        lines.append(
            "- test harness files: " + ", ".join(inline_code(path) for path in result.harness_files)
        )
    if result.non_test_files:
        lines.append(
            "- non-test files (not applied to base): "
            + ", ".join(inline_code(path) for path in result.non_test_files)
        )
    if result.test_command:
        lines.append("- test command: " + inline_code(result.test_command))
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
            lines.append("- " + escape_markdown_text(note))
        lines.append("")
    lines.append("---")
    lines.append("Generated by failtopass %s. No red, no green." % _public_version())
    lines.append("")
    return "\n".join(lines)
