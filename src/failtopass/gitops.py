from __future__ import annotations

import fnmatch
import os
import posixpath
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

# Test-runner configuration and harness files. These are not test cases, but changing one can
# change how the selected tests execute (fixtures, monkeypatches, plugins, addopts, module
# search paths, Jest/Mocha setup, ...). verify() applies changed harness files to the base
# worktree together with the test patch so the red and green runs execute under the same
# harness; otherwise a PR could add a root conftest.py that only exists on the head side and
# use it to fake a green run.
#
# Trust assumption: harness files are PR-controlled code, exactly like the test files. Applying
# them to both sides removes the base/head asymmetry, but a malicious harness can still inspect
# the checkout (git HEAD/SHA, source files) and behave differently on base vs head. failtopass
# trusts the repository's test harness; run untrusted pull requests in a sandbox.
HARNESS_PATTERNS = (
    "conftest.py",
    "pytest.ini",
    # pytest 9 recognises these alternate config names (and they override pyproject.toml).
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "tox.ini",
    "setup.cfg",
    "pyproject.toml",
    ".coveragerc",
    "jest.config.*",
    "jest.setup.*",
    "vitest.config.*",
    "vite.config.*",
    ".mocharc.*",
    "package.json",
    "tsconfig.json",
    "babel.config.*",
    ".babelrc*",
    # Matched case-insensitively against the lowercased basename (see is_harness_path), so these
    # must be lowercase: 'gnumakefile' covers GNUmakefile on POSIX as well as Windows.
    "makefile",
    "gnumakefile",
    "justfile",
    "noxfile.py",
)


class GitError(RuntimeError):
    """A git command failed."""


class TestPathError(RuntimeError):
    """A selected test path cannot be passed safely through the platform shell."""

    __test__ = False  # imported into test modules; not a pytest test class


def run(cmd, *, cwd=None, timeout=None, env=None, input=None, shell=False):
    if isinstance(cmd, str):
        shell = True
    full_env = os.environ.copy()
    if env:
        for key, value in env.items():
            if value is None:
                full_env.pop(key, None)
            else:
                full_env[key] = value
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


def file_mode(repo, commit, path):
    """Return the git mode of ``path`` at ``commit`` ("100644", "120000", ...), or None.

    Symlinks are stored as mode ``120000``; their blob content is the link target.
    """
    proc = run(["git", "-C", str(repo), "ls-tree", "-z", str(commit), "--", str(path)])
    record = proc.stdout.split("\0", 1)[0] if proc.stdout else ""
    if not record:
        return None
    meta = record.split("\t", 1)[0]
    parts = meta.split()
    return parts[0] if parts else None


def show_file(repo, commit, path):
    """Return the text of ``path`` at ``commit``, or None when the path is not present there.

    ``commit`` must be resolvable (normally a SHA returned by rev_parse). Read-only: the
    working tree and HEAD are never consulted. Symlink entries (mode 120000) are followed inside
    the same commit, so a symlinked config file is read like git/POSIX would read it; a loop or a
    target outside the repository raises GitError.
    """
    current = str(path).replace("\\", "/")
    for _ in range(8):
        proc = run(["git", "-C", str(repo), "show", "%s:%s" % (commit, current)])
        if proc.returncode != 0:
            return None
        if file_mode(repo, commit, current) != "120000":
            return proc.stdout
        target = proc.stdout.strip()
        if not target or target.startswith("/"):
            raise GitError("symlink %s at %s points outside the repository" % (current, commit))
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(current), target))
        if resolved == ".." or resolved.startswith("../"):
            raise GitError("symlink %s at %s points outside the repository" % (current, commit))
        current = resolved
    raise GitError("symlink loop while reading %s at %s" % (path, commit))


def merge_base(repo, a, b):
    proc = git(repo, "merge-base", a, b, check=False)
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise GitError("no merge-base between %s and %s" % (a, b))
    return sha


def diff_files(repo, base, head):
    proc = git(repo, "diff", "--name-only", "-z", base + "..." + head)
    return [item for item in proc.stdout.split("\0") if item]


def diff_changes(repo, base, head):
    """Return ``(status, old_path, new_path)`` changes for ``base...head`` (merge-base diff).

    ``status`` is the git status letter (``A``, ``M``, ``D``, ``R``, ...). ``new_path`` is None
    for non-rename entries; for renames/copies ``old_path`` is the source and ``new_path`` the
    destination. Deletions are the entries whose status starts with ``D`` or ``R`` (the source
    path no longer exists at head).
    """
    proc = git(repo, "diff", "--name-status", "-z", base + "..." + head)
    tokens = proc.stdout.split("\0")
    changes = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        if not status:
            continue
        if status[:1] in ("R", "C"):
            old_path = tokens[index] if index < len(tokens) else ""
            new_path = tokens[index + 1] if index + 1 < len(tokens) else ""
            index += 2
            changes.append((status, old_path, new_path))
        else:
            path = tokens[index] if index < len(tokens) else ""
            index += 1
            changes.append((status, path, None))
    return changes


def is_test_path(path):
    p = path.replace("\\", "/")
    parts = p.split("/")
    if any(part.lower() in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1]
    if any(fnmatch.fnmatch(name, pattern) for pattern in TEST_BASENAME_PATTERNS):
        return True
    return any(fnmatch.fnmatch(p, pattern) for pattern in TEST_PATTERNS)


def is_harness_path(path):
    """Return True for test-runner configuration/harness files (not test cases).

    Matching is case-insensitive and POSIX-safe: the basename is lowercased and matched with
    fnmatchcase against lowercased patterns, so Makefile/GNUmakefile work identically on Linux
    (where fnmatch.fnmatch is case-sensitive) and Windows.
    """
    p = str(path).replace("\\", "/")
    name = p.rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatchcase(name, pattern.lower()) for pattern in HARNESS_PATTERNS)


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


def matches_test_selection(path, explicit=None, globs=None):
    """Return True when ``path`` would be selected by the same rules as select_test_files()."""
    if explicit:
        wanted = {x.replace("\\", "/") for x in explicit}
        return path.replace("\\", "/") in wanted
    if globs:
        return any(fnmatch.fnmatch(path, g) for g in globs)
    return is_test_path(path)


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


WINDOWS_UNSAFE_PATH_CHARS = ('"', "%", "!")


def quote_tests(tests, *, platform=None):
    """Quote test paths for the platform shell used by ``run(shell=True)``.

    POSIX uses shlex.quote. Windows wraps every argument in double quotes, which makes cmd.exe
    treat ``& | < > ^ ( ) ; , = $ ` ~`` and spaces literally. ``%`` (expanded even inside double
    quotes), ``!`` (delayed expansion) and ``"`` cannot be quoted safely, so those paths are
    rejected with TestPathError instead of being injected into the shell command.
    """
    tests = [str(t) for t in tests]
    platform = os.name if platform is None else platform
    if platform == "nt":
        for test in tests:
            unsafe = sorted(
                {ch for ch in test if ch in WINDOWS_UNSAFE_PATH_CHARS or ord(ch) < 32}
            )
            if unsafe:
                raise TestPathError(
                    "Refusing to run: test path %r contains characters that cannot be quoted "
                    "safely for the Windows shell (%s). Rename the file or narrow the test "
                    "selection with --test-file / --test-glob."
                    % (test, ", ".join(repr(ch) for ch in unsafe))
                )
        return " ".join('"' + test + '"' for test in tests)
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
    """Return changed paths from `git status --porcelain=v1 -z -uall` (NUL-separated).

    Both sides of renames/copies are returned; non-ASCII and metacharacter paths are never
    quoted/escaped because ``-z`` disables core.quotepath.
    """
    proc = git(worktree, "status", "--porcelain=v1", "-z", "-uall")
    entries = proc.stdout.split("\0")
    files = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry or len(entry) < 4:
            continue
        status = entry[:2]
        files.append(entry[3:])
        if "R" in status or "C" in status:
            if index < len(entries) and entries[index]:
                files.append(entries[index])
            index += 1
    return files
