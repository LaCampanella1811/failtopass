from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, cfg_get, cfg_list, load_config
from .gitops import TestPathError
from .repro import ReproError, reproduce
from .verify import verify


def build_parser():
    parser = argparse.ArgumentParser(
        prog="failtopass",
        description="Evidence for bug-fix PRs: the changed tests must fail on base and pass on head.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = parser.add_subparsers(dest="command")

    v = sub.add_parser("verify", help="check changed tests: red on base, green on head")
    v.add_argument("--repo", default=".", help="repository path (default: current directory)")
    v.add_argument(
        "--base", required=True,
        help="base git ref (branch, tag or SHA); failtopass config is read from this commit",
    )
    v.add_argument("--head", default="HEAD", help="head git ref (default: HEAD)")
    v.add_argument(
        "--test-cmd", default=None,
        help="test command; overrides test-command from the base ref's config; {tests} is replaced by the changed test files",
    )
    v.add_argument(
        "--test-file", action="append", default=[],
        help="limit to a changed test file (repeatable; overrides config test-files)",
    )
    v.add_argument(
        "--test-glob", action="append", default=[],
        help="glob selecting changed test files (repeatable; overrides config test-globs)",
    )
    v.add_argument(
        "--timeout", type=int, default=None,
        help="seconds per test run (default: 900, or timeout from the base ref's config)",
    )
    v.add_argument(
        "--pass-evidence", choices=("summary", "exit-code", "summary-allow-skipped"), default=None,
        help="how an exit-0 run proves tests passed: a recognised runner summary with at least "
             "one passed and no skipped/xfailed tests (default: summary), the same with skipped/"
             "xfailed tests allowed when at least one real test passed (summary-allow-skipped), or "
             "the exit code alone for custom runners (exit-code)",
    )
    v.add_argument("--json", dest="json_path", default=None, help="write the machine-readable report here")
    v.add_argument("--markdown", dest="md_path", default=None, help="write the Markdown report here")
    v.add_argument("--fail-on-no-tests", action="store_true", help="exit 1 when no test files changed")

    p = sub.add_parser("repro", help="ask a coding agent to write a failing test for an issue")
    p.add_argument("issue_url", nargs="?", help="GitHub issue URL")
    p.add_argument("--issue-json", default=None, help="read issue JSON from a local file instead of the GitHub API")
    p.add_argument("--repo", default=".", help="local clone of the repository (default: current directory)")
    p.add_argument("--ref", default="HEAD", help="commit to reproduce on (default: HEAD)")
    p.add_argument("--agent-cmd", default=None,
                   help="agent command; {prompt_file} and {worktree} are replaced by paths")
    p.add_argument(
        "--test-cmd", default=None,
        help="test command; {tests} is replaced by the changed test files (default: test-command from the "
             "working tree's failtopass config; when resuming a --workdir, falls back to the command recorded in state)",
    )
    p.add_argument(
        "--test-glob", action="append", default=[],
        help="glob selecting test paths (repeatable; replaces built-in patterns; when resuming a --workdir, "
             "falls back to the globs recorded in state)",
    )
    p.add_argument(
        "--fix-ref", default=None,
        help="optional fix git ref: replay the fix ref's test/harness changes on the red side so it stays "
             "comparable, require the reproduced test to keep failing there, and check that it passes at "
             "the fix ref (green half)",
    )
    p.add_argument(
        "--pass-evidence", choices=("summary", "exit-code"), default=None,
        help="how an exit-0 test run proves tests passed: a recognised runner summary with at least one "
             "passed and no skipped/xfailed tests (default: summary) or the exit code alone for custom "
             "runners (exit-code); overrides pass-evidence from the working tree config",
    )
    p.add_argument("--timeout", type=int, default=None, help="seconds for the agent and each test run (default: 1800)")
    p.add_argument(
        "--workdir", default=None,
        help="directory for the worktree and artifacts (prompt.md, agent.log, changes.patch, state); default: temp dir",
    )
    p.add_argument(
        "--cleanup", action="store_true",
        help="remove the worktree after saving artifacts (default: keep the worktree)",
    )
    p.add_argument(
        "--keep", action="store_true",
        help="deprecated no-op; worktrees are kept by default (use --cleanup to remove after saving artifacts)",
    )
    p.add_argument("--json", dest="json_path", default=None, help="write the machine-readable report here")
    p.add_argument("--markdown", dest="md_path", default=None, help="write the Markdown report here")

    sub.add_parser("version", help="print the version")
    return parser


def _write_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _configure_console():
    """Make stdout/stderr replace characters the console encoding cannot represent.

    Legacy Windows consoles (for example GBK) raise UnicodeEncodeError when a report contains
    non-ASCII runner output (node prints check/cross marks). Keep the console's encoding and
    replace unrepresentable characters instead of crashing; UTF-8 consoles are unaffected.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _echo(text="", *, file=None):
    """Print to a console stream without failing on an unrepresentable character.

    Report files are written before this is called, so an unprintable console must not lose
    artifacts or change the verdict exit code: a UnicodeEncodeError falls back to the stream's
    encoding with replacement characters; a closed/broken stream is ignored.
    """
    stream = sys.stdout if file is None else file
    try:
        print(text, file=stream)
        return
    except UnicodeError:
        pass
    except (OSError, ValueError):
        return
    data = text + "\n"
    encoding = getattr(stream, "encoding", None) or "utf-8"
    for candidate in (encoding, "ascii"):
        try:
            safe = data.encode(candidate, errors="replace").decode(candidate, errors="replace")
            stream.write(safe)
            return
        except (UnicodeError, OSError, ValueError, LookupError):
            continue


def _load_issue_json(path):
    # utf-8-sig accepts a UTF-8 BOM (common on Windows) as well as plain UTF-8.
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("issue JSON must be a JSON object (got %s)" % type(data).__name__)
    return data


def _write_reports(args, markdown, data):
    """Write --json/--markdown outputs; return an exit code (0 ok, 2 on OSError)."""
    targets = []
    if args.json_path:
        targets.append((args.json_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n"))
    if args.md_path:
        targets.append((args.md_path, markdown))
    for path, text in targets:
        try:
            _write_text(path, text)
        except OSError as exc:
            _echo("failtopass: could not write report %s: %s" % (path, exc), file=sys.stderr)
            return 2
    return 0


def _cmd_verify(args):
    # verify() resolves all configuration from the base ref (or explicit CLI flags): a pull
    # request's head/worktree config is never used to choose the command that grades it.
    result = verify(
        args.repo,
        args.base,
        head=args.head,
        test_command=args.test_cmd,
        test_files=args.test_file or None,
        test_globs=args.test_glob or None,
        timeout=args.timeout,
        pass_evidence=args.pass_evidence,
    )
    markdown = result.render_markdown()
    # Write report files first: stdout may be an unrepresentable console encoding, and the
    # artifacts must survive whatever happens while printing.
    write_code = _write_reports(args, markdown, result.to_dict())
    _echo(markdown)
    if write_code:
        return write_code
    if result.verdict == "proven":
        return 0
    if result.verdict == "no_tests":
        return 1 if args.fail_on_no_tests else 0
    return 1


def _cmd_repro(args):
    # A --workdir run may resume a prepared worktree, so an issue is not required for it.
    if not args.issue_url and not args.issue_json and not args.workdir:
        _echo("failtopass: provide a GitHub issue URL, --issue-json FILE, or --workdir DIR.", file=sys.stderr)
        return 2
    # Explicit arguments win: an unreadable/malformed working-tree config is tolerated when
    # --test-cmd is given (the command that would have come from config is explicit), mirroring
    # verify's relaxations for the base config. Config values not needed from config fall back to
    # explicit flags/defaults; reproduce() tolerates the same config error when resolving
    # pass-evidence from state/summary.
    cfg = {}
    config_globs = []
    try:
        cfg = load_config(args.repo)
    except ConfigError as exc:
        if not args.test_cmd:
            _echo("failtopass: " + str(exc), file=sys.stderr)
            return 2
        _echo(
            "failtopass: ignoring unreadable working-tree config because --test-cmd was given: %s"
            % exc,
            file=sys.stderr,
        )
        cfg = {}
    else:
        try:
            config_globs = cfg_list(cfg, "test-globs", "test_globs")
        except ConfigError as exc:
            if not (args.test_cmd or args.test_glob):
                _echo("failtopass: " + str(exc), file=sys.stderr)
                return 2
            _echo(
                "failtopass: ignoring malformed test-globs in the working-tree config because "
                "explicit arguments were given: %s" % exc,
                file=sys.stderr,
            )
            config_globs = []
    test_cmd = args.test_cmd or cfg_get(cfg, "test-command", "test_cmd", default=None)
    test_globs = args.test_glob or config_globs
    timeout = args.timeout if args.timeout is not None else cfg_get(cfg, "timeout", default=1800)
    try:
        issue = _load_issue_json(args.issue_json) if args.issue_json else None
    except (OSError, ValueError) as exc:
        _echo("failtopass: could not read issue JSON %s: %s" % (args.issue_json, exc), file=sys.stderr)
        return 2
    try:
        result = reproduce(
            args.repo, issue_url=args.issue_url, issue=issue, ref=args.ref,
            agent_cmd=args.agent_cmd, test_command=test_cmd, timeout=timeout,
            workdir=args.workdir, test_globs=test_globs, keep=not args.cleanup,
            fix_ref=args.fix_ref, pass_evidence=args.pass_evidence,
        )
    except (ReproError, TestPathError) as exc:
        _echo("failtopass: " + str(exc), file=sys.stderr)
        return 2
    markdown = result.render_markdown()
    # Write report files before printing (same reason as verify).
    write_code = _write_reports(args, markdown, result.to_dict())
    _echo(markdown)
    if write_code:
        return write_code
    if not args.agent_cmd and result.verdict == "prepared":
        _echo("Worktree: " + result.worktree)
        _echo("Prompt:   " + result.prompt_path)
        return 0
    return 0 if result.verdict == "reproduced" else 1


def main(argv=None):
    _configure_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "version":
        _echo(__version__)
        return 0
    if args.command == "verify":
        return _cmd_verify(args)
    if args.command == "repro":
        return _cmd_repro(args)
    parser.print_help()
    return 2
