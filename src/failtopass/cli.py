from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, cfg_get, load_config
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
    v.add_argument("--base", required=True, help="base git ref (branch, tag or SHA)")
    v.add_argument("--head", default="HEAD", help="head git ref (default: HEAD)")
    v.add_argument("--test-cmd", default=None, help="test command; {tests} is replaced by the changed test files")
    v.add_argument("--test-file", action="append", default=[], help="limit to a changed test file (repeatable)")
    v.add_argument("--test-glob", action="append", default=[], help="glob selecting changed test files (repeatable)")
    v.add_argument("--timeout", type=int, default=None, help="seconds per test run (default: 900)")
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
    p.add_argument("--test-cmd", default=None, help="test command; {tests} is replaced by the changed test files")
    p.add_argument("--test-glob", action="append", default=[], help="extra glob for test paths (repeatable)")
    p.add_argument("--timeout", type=int, default=None, help="seconds for the agent and each test run (default: 1800)")
    p.add_argument("--workdir", default=None, help="directory for the worktree and artifacts")
    p.add_argument("--keep", action="store_true", help="keep the worktree after the run")
    p.add_argument("--json", dest="json_path", default=None, help="write the machine-readable report here")
    p.add_argument("--markdown", dest="md_path", default=None, help="write the Markdown report here")

    sub.add_parser("version", help="print the version")
    return parser


def _write_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _load_issue_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _cmd_verify(args):
    try:
        cfg = load_config(args.repo)
    except ConfigError as exc:
        print("failtopass: " + str(exc), file=sys.stderr)
        return 2
    test_cmd = args.test_cmd or cfg_get(cfg, "test-command", "test_cmd", "test_cmd", default=None)
    test_files = args.test_file or cfg_get(cfg, "test-files", "test_files", default=[]) or []
    test_globs = args.test_glob or cfg_get(cfg, "test-globs", "test_globs", default=[]) or []
    timeout = args.timeout or cfg_get(cfg, "timeout", default=900)
    if not test_cmd:
        print(
            "failtopass: no test command. Pass --test-cmd (e.g. 'pytest -q {tests}') or add "
            "[tool.failtopass] test-command = \"...\" to pyproject.toml.",
            file=sys.stderr,
        )
        return 2
    result = verify(
        args.repo, args.base, head=args.head, test_command=test_cmd,
        test_files=test_files, test_globs=test_globs, timeout=timeout,
    )
    markdown = result.render_markdown()
    print(markdown)
    if args.json_path:
        _write_text(args.json_path, json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n")
    if args.md_path:
        _write_text(args.md_path, markdown)
    if result.verdict == "proven":
        return 0
    if result.verdict == "no_tests":
        return 1 if args.fail_on_no_tests else 0
    return 1


def _cmd_repro(args):
    if not args.issue_url and not args.issue_json:
        print("failtopass: provide a GitHub issue URL or --issue-json FILE.", file=sys.stderr)
        return 2
    try:
        cfg = load_config(args.repo)
    except ConfigError as exc:
        print("failtopass: " + str(exc), file=sys.stderr)
        return 2
    test_cmd = args.test_cmd or cfg_get(cfg, "test-command", "test_cmd", default=None)
    timeout = args.timeout or cfg_get(cfg, "timeout", default=1800)
    issue = _load_issue_json(args.issue_json) if args.issue_json else None
    try:
        result = reproduce(
            args.repo, issue_url=args.issue_url, issue=issue, ref=args.ref,
            agent_cmd=args.agent_cmd, test_command=test_cmd, timeout=timeout,
            workdir=args.workdir, test_globs=args.test_glob, keep=args.keep,
        )
    except ReproError as exc:
        print("failtopass: " + str(exc), file=sys.stderr)
        return 2
    markdown = result.render_markdown()
    print(markdown)
    if args.json_path:
        _write_text(args.json_path, json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n")
    if args.md_path:
        _write_text(args.md_path, markdown)
    if not args.agent_cmd and result.verdict == "prepared":
        print("Worktree: " + result.worktree)
        print("Prompt:   " + result.prompt_path)
        return 0
    return 0 if result.verdict == "reproduced" else 1


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "version":
        print(__version__)
        return 0
    if args.command == "verify":
        return _cmd_verify(args)
    if args.command == "repro":
        return _cmd_repro(args)
    parser.print_help()
    return 2
