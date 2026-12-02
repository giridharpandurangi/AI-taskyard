"""Find the workspace, and load and check its `config.toml` (SPEC.md 9.2 and 9.3)."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

DEFAULT_WORKSPACE = "~/ai-taskyard-home"
WORKSPACE_ENV = "AI_TASKYARD_HOME"
CONFIG_NAME = "config.toml"

PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ConfigError(Exception):
    """config.toml is missing or has a mistake in it."""


@dataclass
class Project:
    name: str
    path: Path
    base_branch: str = "main"


@dataclass
class FolderIntake:
    enabled: bool = True
    trusted: bool = True
    import_existing: bool = False


@dataclass
class Config:
    workspace: Path
    projects: dict[str, Project] = field(default_factory=dict)
    cli_trusted: bool = True
    folder: FolderIntake = field(default_factory=FolderIntake)
    raw: dict = field(default_factory=dict)  # everything, including sections for later milestones


def resolve_workspace(cli_value: str | None, env: Mapping[str, str] | None = None) -> Path:
    """The workspace folder: `--workspace`, else $AI_TASKYARD_HOME, else ~/ai-taskyard-home."""
    env = os.environ if env is None else env
    value = cli_value or env.get(WORKSPACE_ENV) or DEFAULT_WORKSPACE
    return Path(value).expanduser().resolve()


def config_path(workspace: Path) -> Path:
    return workspace / CONFIG_NAME


def example_config(workspace: Path) -> str:
    """The example config, pointing at this workspace."""
    text = resources.files("ai_taskyard").joinpath("data/config.example.toml").read_text("utf-8")
    workspace_line = f"workspace = {_toml_string(_display_path(workspace))}"
    return text.replace(f'workspace = "{DEFAULT_WORKSPACE}"', workspace_line, 1)


def write_example_config(workspace: Path) -> bool:
    """Write config.toml if there isn't one. Returns True if it was written."""
    path = config_path(workspace)
    if path.exists():
        return False
    path.write_text(example_config(workspace), encoding="utf-8", newline="\n")
    return True


def load_config(workspace: Path) -> Config:
    path = config_path(workspace)
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"{path} is missing. Run `ai-taskyard init` to create it.") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    try:
        return _parse(workspace, raw)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from None


def _parse(workspace: Path, raw: dict) -> Config:
    projects: dict[str, Project] = {}
    for name, table in _table(raw, "projects").items():
        if not PROJECT_NAME_RE.match(name):
            raise ConfigError(
                f"project name {name!r} may only use letters, digits, '.', '_' and '-'"
            )
        if not isinstance(table, dict):
            raise ConfigError(f"[projects.{name}] must be a table")
        project_path = table.get("path")
        if not isinstance(project_path, str) or not project_path.strip():
            raise ConfigError(f"[projects.{name}] needs a path")
        projects[name] = Project(
            name=name,
            path=Path(project_path).expanduser(),
            base_branch=_string(table, "base_branch", f"projects.{name}", "main"),
        )

    intake = _table(raw, "intake")
    cli = _table(intake, "cli", "intake.cli")
    folder = _table(intake, "folder", "intake.folder")
    return Config(
        workspace=workspace,
        projects=projects,
        cli_trusted=_bool(cli, "trusted", "intake.cli", True),
        folder=FolderIntake(
            enabled=_bool(folder, "enabled", "intake.folder", True),
            trusted=_bool(folder, "trusted", "intake.folder", True),
            import_existing=_bool(folder, "import_existing", "intake.folder", False),
        ),
        raw=raw,
    )


def _table(parent: dict, key: str, label: str | None = None) -> dict:
    value = parent.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{label or key}] must be a table")
    return value


def _bool(table: dict, key: str, label: str, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"[{label}] {key} must be true or false")
    return value


def _string(table: dict, key: str, label: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"[{label}] {key} must be text in quotes")
    return value


def _display_path(path: Path) -> str:
    """Show a path under the home folder as ~/..., so the config reads the same on any OS."""
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return path.as_posix()


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
