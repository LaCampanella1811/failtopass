from __future__ import annotations

import fnmatch
import os
import shlex
import subprocess
from pathlib import Path

TEST_PATTERNS = (
    "**/test_*.py",
    "**/*_test.py",
    "**/test/**",
    "**/tests/**",
    "**/__tests__/**",
    "**/*.test.js",
    "**/*.spec.js",
    "**/*.test.ts",
    "**/*.spec.ts",
    "**/*.test.mjs",
    "**/*.spec.mjs",
    "**/*.test.cjs",
    "**/*.spec.cjs",
    "**/*Test.java",
    "**/*Tests.java",
    "**/*_test.go",
)
TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs"}
TEST_BASENAME_PATTERNS = (
    "test_*.py",
    "*_test.py",
    "*.test.*",
    "*.spec.*",
    "*Test.java",
    "*Tests.java",
    "*_test.go",
)


class GitError(RuntimeError):
    """A git command failed."""


def run(cmd, *, cwd=None, timeout=None, env=None, input=None, shell=False):
    if isinstance(cmd, str):
        shell = True
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        timeout=timeout,
        env=full_env,
        input=input,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=shell,
    )


def git(repo, *args, check=True, input=None, timeout=180):
    proc = run(["git", "-C", str(repo), *args], input=input, timeout=timeout)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise GitError("git %s failed (exit %s)\n%s" % (" ".join(str(a) for a in args), proc.returncode, detail))
    return proc


def rev_parse(repo, ref):
    return git(repo, "rev-parse", "--verify", str(ref) + "^{commit}").stdout.strip()


def merge_base(repo, a, b):
    proc = git(repo, "merge-base", a, b, check=False)
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise GitError("no merge-base between %s and %s" % (a, b))
    return sha


def diff_files(repo, base, head):
    proc = git(repo, "diff", "--name-only", "-z", base + "..." + head)
    return [item for item in proc.stdout.split("\0") if item]


def is_test_path(path):
    p = path.replace("\\", "/")
    parts = p.split("/")
    if any(part.lower() in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1]
    if any(fnmatch.fnmatch(name, pattern) for pattern in TEST_BASENAME_PATTERNS):
        return True
    return any(fnmatch.fnmatch(p, pattern) for pattern in TEST_PATTERNS)


def select_test_files(changed, explicit=None, globs=None):
    changed_list = list(changed)
    if explicit:
        wanted = [x.replace("\\", "/") for x in explicit]
        mapped = {x.replace("\\", "/"): x for x in changed_list}
        selected = [mapped[w] for w in wanted if w in mapped]
        missing = [w for w in wanted if w not in mapped]
        return selected, missing
    if globs:
        selected = [c for c in changed_list if any(fnmatch.fnmatch(c, g) for g in globs)]
        return selected, []
    return [c for c in changed_list if is_test_path(c)], []


def add_worktree(repo, commit, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--detach", "--force", str(dest), commit)


def remove_worktree(repo, dest):
    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(dest)], capture_output=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True)


def diff_patch(repo, base, head, files):
    proc = git(repo, "diff", "--binary", "--no-color", base, head, "--", *files)
    return proc.stdout


def apply_patch(worktree, patch):
    return run(["git", "-C", str(worktree), "apply", "--whitespace=nowarn", "--recount"], input=patch)


def quote_tests(tests):
    tests = [str(t) for t in tests]
    if os.name == "nt":
        return subprocess.list2cmdline(tests)
    return " ".join(shlex.quote(t) for t in tests)


def build_test_command(template, tests):
    quoted = quote_tests([str(t) for t in tests])
    if "{tests}" in template:
        return template.replace("{tests}", quoted)
    return (template.rstrip() + " " + quoted).strip()


def truncate(text, limit):
    text = text or ""
    if len(text) <= limit:
        return text
    return text[-limit:]


def list_worktree_changes(worktree):
    proc = git(worktree, "status", "--porcelain", "-uall")
    files = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        files.append(path)
    return files
