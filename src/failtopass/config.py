from __future__ import annotations

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10: TOML config is optional
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None  # type: ignore

from pathlib import Path


class ConfigError(RuntimeError):
    pass


def load_config(repo):
    """Read [tool.failtopass] from pyproject.toml, or .failtopass.toml, if present."""
    repo = Path(repo)
    data = {}
    if tomllib is None:
        return data
    plain = repo / ".failtopass.toml"
    if plain.is_file():
        try:
            with plain.open("rb") as fh:
                data = tomllib.load(fh)
        except Exception as exc:  # noqa: BLE001
            raise ConfigError("could not parse %s: %s" % (plain, exc))
    else:
        project = repo / "pyproject.toml"
        if project.is_file():
            try:
                with project.open("rb") as fh:
                    data = tomllib.load(fh).get("tool", {}).get("failtopass", {}) or {}
            except Exception:  # noqa: BLE001
                data = {}
    return data


def cfg_get(data, *names, default=None):
    for name in names:
        if name in data:
            return data[name]
    return default
