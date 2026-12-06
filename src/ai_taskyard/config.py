"""Find the workspace, and load and check its `config.toml` (SPEC.md 9.2 and 9.3)."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from ai_taskyard.procs import hide_from_children
from ai_taskyard.redact import secret_env

DEFAULT_WORKSPACE = "~/ai-taskyard-home"
WORKSPACE_ENV = "AI_TASKYARD_HOME"
CONFIG_NAME = "config.toml"

PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
EMAIL_ADDRESS_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
IMAP_TLS_PORT = 993  # IMAP over TLS from the first byte


class ConfigError(Exception):
    """config.toml is missing or has a mistake in it."""


@dataclass
class Project:
    name: str
    path: Path
    base_branch: str = "main"
    test_command: str | None = None
    lint_command: str | None = None
    required_env: list[str] = field(default_factory=list)  # names only; values stay in your env
    preflight_commands: list[str] = field(default_factory=list)
    forbidden_paths: list[str] = field(default_factory=list)
    high_risk_paths: list[str] = field(default_factory=list)
    # How to spot the name of a failing test in the test output (regular expressions with one
    # (group) around the name). Empty means the built-in patterns for common test tools.
    failed_test_patterns: list[str] = field(default_factory=list)
    test_timeout_minutes: int = 30


PROJECT_KEYS = {
    "path",
    "base_branch",
    "test_command",
    "lint_command",
    "required_env",
    "preflight_commands",
    "forbidden_paths",
    "high_risk_paths",
    "failed_test_patterns",
    "test_timeout_minutes",
}


@dataclass
class Limits:
    """[limits] in config.toml, with the defaults from SPEC.md section 12."""

    max_workers: int = 2
    worker_run_minutes: int = 60
    worker_startup_seconds: int = 120
    max_worker_attempts: int = 3
    max_child_tasks: int = 3
    decision_batch: int = 5
    decision_wait_minutes: int = 60
    facts_per_lookup: int = 10
    new_facts_per_task: int = 5
    daily_max_runs: int = 100
    daily_max_runtime_hours: float = 8.0


@dataclass
class SourceSettings:
    """One intake source's settings: `[intake.NAME]` in config.toml (SPEC.md 6.1)."""

    enabled: bool = True
    trusted: bool = True
    import_existing: bool = False


@dataclass
class EmailSettings(SourceSettings):
    """`[intake.email]` (SPEC.md 6.1): one mail folder, read over TLS, from allowed senders only.
    The login details stay in environment variables; config.toml only names them."""

    enabled: bool = False
    trusted: bool = False
    host: str = ""
    port: int = IMAP_TLS_PORT
    username_env: str = "AI_TASKYARD_IMAP_USER"
    password_env: str = "AI_TASKYARD_IMAP_PASSWORD"
    folder: str = ""
    allow_senders: list[str] = field(default_factory=list)  # lower case


EMAIL_KEYS = {
    "enabled",
    "trusted",
    "import_existing",
    "host",
    "port",
    "username_env",
    "password_env",
    "folder",
    "allow_senders",
}


@dataclass
class Config:
    workspace: Path
    projects: dict[str, Project] = field(default_factory=dict)
    cli_trusted: bool = True
    folder: SourceSettings = field(default_factory=SourceSettings)
    email: EmailSettings = field(default_factory=EmailSettings)
    limits: Limits = field(default_factory=Limits)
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
        projects[name] = _parse_project(name, table)

    intake = _table(raw, "intake")
    cli = _table(intake, "cli", "intake.cli")
    folder = _table(intake, "folder", "intake.folder")
    return Config(
        workspace=workspace,
        projects=projects,
        cli_trusted=_bool(cli, "trusted", "intake.cli", True),
        folder=SourceSettings(
            enabled=_bool(folder, "enabled", "intake.folder", True),
            trusted=_bool(folder, "trusted", "intake.folder", True),
            import_existing=_bool(folder, "import_existing", "intake.folder", False),
        ),
        email=_parse_email(_table(intake, "email", "intake.email")),
        limits=_parse_limits(_table(raw, "limits")),
        raw=raw,
    )


def _parse_project(name: str, table: dict) -> Project:
    label = f"projects.{name}"
    unknown = sorted(set(table) - PROJECT_KEYS)
    if unknown:
        raise ConfigError(f"[{label}] has unknown settings: {', '.join(unknown)}")
    project_path = table.get("path")
    if not isinstance(project_path, str) or not project_path.strip():
        raise ConfigError(f"[{label}] needs a path")
    patterns = _string_list(table, "failed_test_patterns", label)
    for pattern in patterns:
        try:
            groups = re.compile(pattern).groups
        except re.error as exc:
            raise ConfigError(f"[{label}] failed_test_patterns: {pattern!r} ({exc})") from None
        if groups < 1:
            raise ConfigError(f"[{label}] failed_test_patterns need a (group) around the name")
    return Project(
        name=name,
        path=Path(project_path).expanduser(),
        base_branch=_string(table, "base_branch", label, "main"),
        test_command=_optional_string(table, "test_command", label),
        lint_command=_optional_string(table, "lint_command", label),
        required_env=secret_names(_string_list(table, "required_env", label)),
        preflight_commands=_string_list(table, "preflight_commands", label),
        forbidden_paths=_string_list(table, "forbidden_paths", label),
        high_risk_paths=_string_list(table, "high_risk_paths", label),
        failed_test_patterns=patterns,
        test_timeout_minutes=int(_number(table, "test_timeout_minutes", label, 30)),
    )


def _parse_email(table: dict) -> EmailSettings:
    label = "intake.email"
    unknown = sorted(set(table) - EMAIL_KEYS)
    if unknown:
        raise ConfigError(f"[{label}] has unknown settings: {', '.join(unknown)}")
    defaults = EmailSettings()
    port = table.get("port", defaults.port)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ConfigError(f"[{label}] port must be a whole number from 1 to 65535")
    settings = EmailSettings(
        enabled=_bool(table, "enabled", label, defaults.enabled),
        trusted=_bool(table, "trusted", label, defaults.trusted),
        import_existing=_bool(table, "import_existing", label, defaults.import_existing),
        host=_string(table, "host", label, "").strip(),
        port=port,
        username_env=_env_name(table, "username_env", label, defaults.username_env),
        password_env=_env_name(table, "password_env", label, defaults.password_env),
        folder=_string(table, "folder", label, "").strip(),
        allow_senders=[s.lower() for s in _string_list(table, "allow_senders", label)],
    )
    hide_from_children(settings.username_env, settings.password_env)
    secret_env(settings.password_env)
    for sender in settings.allow_senders:
        if not EMAIL_ADDRESS_RE.match(sender):
            raise ConfigError(f"[{label}] allow_senders: {sender!r} isn't an email address")
    if settings.enabled:
        missing = [key for key in ("host", "folder", "allow_senders") if not getattr(settings, key)]
        if missing:
            raise ConfigError(
                f"[{label}] is switched on but has no {', '.join(missing)}: email is only "
                "taken from one mail folder, and only from the senders you list"
            )
    return settings


def _env_name(table: dict, key: str, label: str, default: str) -> str:
    value = _string(table, key, label, default).strip()
    if not ENV_NAME_RE.match(value):
        raise ConfigError(
            f"[{label}] {key} must be the name of an environment variable, like {default!r}; "
            "the value itself never goes in config.toml"
        )
    return value


def _parse_limits(table: dict) -> Limits:
    defaults = Limits()
    known = set(vars(defaults))
    unknown = sorted(set(table) - known)
    if unknown:
        raise ConfigError(f"[limits] has unknown settings: {', '.join(unknown)}")
    values = {}
    for key in known:
        default = getattr(defaults, key)
        value = _number(table, key, "limits", default)
        values[key] = value if isinstance(default, float) else int(value)
    return Limits(**values)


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


def _optional_string(table: dict, key: str, label: str) -> str | None:
    value = table.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"[{label}] {key} must be text in quotes")
    return value.strip() or None


def _string_list(table: dict, key: str, label: str) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f'[{label}] {key} must be a list of text, like ["a", "b"]')
    return [v.strip() for v in value]


def _number(table: dict, key: str, label: str, default: float) -> float:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ConfigError(f"[{label}] {key} must be a number above 0")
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


def secret_names(names: list[str]) -> list[str]:
    """A project's required_env: their values are hidden in logs and reports (redact.py)."""
    secret_env(*names)
    return names
