"""Runners: how AI Taskyard starts AI tools (SPEC.md 6.11). Built from `[runners.*]` and
`[roles]` in config.toml.

Problems are collected rather than raised one at a time, so `doctor` can list them all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ai_taskyard.runners.base import REQUIRED_ROLES, ROLES, Runner
from ai_taskyard.runners.command import PROMPT_MODES, CommandRunner, CommandSpec
from ai_taskyard.runners.fake import FakeReply, FakeRunner

RUNNER_TYPES = ("command", "fake")

_COMMAND_KEYS = {
    "type",
    "command",
    "prompt",
    "version_command",
    "startup_block_patterns",
    "rate_limit_patterns",
    "auth_error_patterns",
    "cost_pattern",
}
_FAKE_KEYS = {"type", "output", "exit_code"}


class RunnerConfigError(ValueError):
    """The runner or role settings in config.toml can't be used."""


@dataclass
class RunnerSetup:
    runners: dict[str, Runner] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)  # role -> runner name
    problems: list[str] = field(default_factory=list)

    def runner_for(self, role: str) -> Runner:
        name = self.roles.get(role)
        if name is None or name not in self.runners:
            raise RunnerConfigError(f"no runner set for the {role} role in [roles]")
        return self.runners[name]


def load_runner_setup(raw: dict) -> RunnerSetup:
    """Build every runner and the role map from a loaded config.toml."""
    setup = RunnerSetup()
    tables = raw.get("runners", {})
    if not isinstance(tables, dict):
        setup.problems.append("[runners] must be a table")
        tables = {}
    for name, table in tables.items():
        try:
            setup.runners[name] = build_runner(name, table)
        except RunnerConfigError as exc:
            setup.problems.append(str(exc))
    _load_roles(raw, tables, setup)
    return setup


def build_runner(name: str, table: object) -> Runner:
    label = f"[runners.{name}]"
    if not isinstance(table, dict):
        raise RunnerConfigError(f"{label} must be a table")
    kind = table.get("type")
    if kind not in RUNNER_TYPES:
        raise RunnerConfigError(f"{label} type must be one of {', '.join(RUNNER_TYPES)}")
    allowed = _COMMAND_KEYS if kind == "command" else _FAKE_KEYS
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise RunnerConfigError(f"{label} has unknown settings: {', '.join(unknown)}")

    if kind == "fake":
        output = table.get("output", "fake run: nothing was done")
        exit_code = table.get("exit_code", 0)
        if not isinstance(output, str) or not isinstance(exit_code, int):
            raise RunnerConfigError(f"{label} output must be text and exit_code a number")
        return FakeRunner(name, default=FakeReply(output=output, exit_code=exit_code))

    command = _string_list(table, "command", label, required=True, command=True)
    prompt = table.get("prompt", "stdin")
    if prompt not in PROMPT_MODES:
        raise RunnerConfigError(f"{label} prompt must be one of {', '.join(PROMPT_MODES)}")
    spec = CommandSpec(
        name=name,
        command=command,
        prompt=prompt,
        version_command=_string_list(table, "version_command", label, command=True) or None,
    )
    for key in ("startup_block_patterns", "rate_limit_patterns", "auth_error_patterns"):
        if key in table:
            patterns = _string_list(table, key, label)
            for pattern in patterns:
                _check_regex(pattern, f"{label} {key}")
            setattr(spec, key, patterns)
    if "cost_pattern" in table:
        pattern = table["cost_pattern"]
        if not isinstance(pattern, str):
            raise RunnerConfigError(f"{label} cost_pattern must be text")
        if _check_regex(pattern, f"{label} cost_pattern").groups < 1:
            raise RunnerConfigError(f"{label} cost_pattern needs a (group) around the number")
        spec.cost_pattern = pattern
    return CommandRunner(spec)


def _load_roles(raw: dict, tables: dict, setup: RunnerSetup) -> None:
    roles = raw.get("roles", {})
    if not isinstance(roles, dict):
        setup.problems.append("[roles] must be a table")
        return
    for role, runner_name in roles.items():
        if role not in ROLES:
            setup.problems.append(f"[roles] {role} is not a role (roles: {', '.join(ROLES)})")
        elif not isinstance(runner_name, str):
            setup.problems.append(f"[roles] {role} must name a runner, in quotes")
        elif runner_name not in tables:
            setup.problems.append(f"[roles] {role} uses runner {runner_name!r}, which isn't set up")
        else:
            setup.roles[role] = runner_name
    for role in REQUIRED_ROLES:
        if role not in roles:
            setup.problems.append(f"[roles] has no runner for {role}")


def _string_list(
    table: dict, key: str, label: str, required: bool = False, command: bool = False
) -> list[str]:
    """A list of non-empty text. In a command, arguments after the program may be empty, as
    in `--tools ""`."""
    value = table.get(key)
    if value is None and not required:
        return []
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(v, str) for v in value)
        or not all(value if not command else value[:1])
    ):
        raise RunnerConfigError(f'{label} {key} must be a list of text, like ["tool", "--x"]')
    return value


def _check_regex(pattern: str, label: str) -> re.Pattern:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise RunnerConfigError(f"{label}: {pattern!r} isn't a valid pattern ({exc})") from None
