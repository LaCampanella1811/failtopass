from __future__ import annotations

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10: TOML config is optional
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None  # type: ignore

from pathlib import Path

from .gitops import GitError, rev_parse, show_file

TOML_AVAILABLE = tomllib is not None


class ConfigError(RuntimeError):
    pass


def _strip_bom(text):
    """Drop a leading UTF-8 BOM so TOML editors that add one are accepted."""
    return text[1:] if text.startswith("\ufeff") else text


def load_config(repo):
    """Read failtopass config from the working tree's .failtopass.toml or pyproject.toml.

    This is for local commands such as ``repro`` that operate on the user's checkout. ``verify``
    must use :func:`load_config_from_ref` with the base commit instead: a pull request controls
    its own working tree, so verification config may never come from HEAD or the worktree.
    """
    repo = Path(repo)
    data = {}
    if tomllib is None:
        return data
    plain = repo / ".failtopass.toml"
    if plain.is_file():
        try:
            data = tomllib.loads(_strip_bom(plain.read_text(encoding="utf-8-sig")))
        except Exception as exc:  # noqa: BLE001
            raise ConfigError("could not parse %s: %s" % (plain, exc))
    else:
        project = repo / "pyproject.toml"
        if project.is_file():
            try:
                parsed = tomllib.loads(_strip_bom(project.read_text(encoding="utf-8-sig")))
                data = parsed.get("tool", {}).get("failtopass", {}) or {}
            except Exception:  # noqa: BLE001
                data = {}
    return data


def load_config_from_ref(repo, ref):
    """Read failtopass config from git ref ``ref`` (normally the resolved base commit).

    The files are read with ``git show <commit>:<path>``, never from the working tree or HEAD.
    ``.failtopass.toml`` at the ref shadows ``[tool.failtopass]`` in that ref's pyproject.toml,
    matching the working-tree precedence rule. Missing files yield an empty mapping; malformed
    TOML or a ref that cannot be resolved raises ConfigError.
    """
    if tomllib is None:
        return {}
    try:
        commit = rev_parse(repo, ref)
    except GitError as exc:
        raise ConfigError("could not resolve %s to read failtopass config: %s" % (ref, exc))
    try:
        plain = show_file(repo, commit, ".failtopass.toml")
    except GitError as exc:
        raise ConfigError("could not read .failtopass.toml at %s: %s" % (ref, exc))
    if plain is not None:
        try:
            return tomllib.loads(_strip_bom(plain))
        except Exception as exc:  # noqa: BLE001
            raise ConfigError("could not parse .failtopass.toml at %s: %s" % (ref, exc))
    try:
        project = show_file(repo, commit, "pyproject.toml")
    except GitError as exc:
        raise ConfigError("could not read pyproject.toml at %s: %s" % (ref, exc))
    if project is not None:
        try:
            parsed = tomllib.loads(_strip_bom(project))
        except Exception as exc:  # noqa: BLE001
            raise ConfigError("could not parse pyproject.toml at %s: %s" % (ref, exc))
        return parsed.get("tool", {}).get("failtopass", {}) or {}
    return {}


def cfg_get(data, *names, default=None):
    for name in names:
        if name in data:
            return data[name]
    return default


def cfg_list(data, *names):
    """Return a list-of-strings config value; raise ConfigError for a malformed value."""
    value = cfg_get(data, *names, default=None)
    if value is None:
        return []
    if (
        isinstance(value, str)
        or not isinstance(value, (list, tuple))
        or not all(isinstance(item, str) for item in value)
    ):
        raise ConfigError("config value %s must be a list of strings (got %r)" % (names[0], value))
    return list(value)
