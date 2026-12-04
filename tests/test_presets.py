"""The runner presets in presets/ (SPEC.md 6.11, 6.12): valid config blocks, safe to use."""

import tomllib
from pathlib import Path

import pytest

from ai_taskyard.runners import load_runner_setup
from ai_taskyard.runners.base import REQUIRED_ROLES
from ai_taskyard.runners.command import CommandRunner

PRESETS = Path(__file__).resolve().parent.parent / "presets"
FILES = sorted(PRESETS.glob("*.toml"))


def suggested_roles(text: str) -> dict:
    """The commented-out [roles] block at the end of a preset, as TOML."""
    block = text.split("# [roles]\n", 1)[1]
    lines = [line.removeprefix("# ") for line in block.splitlines() if line.startswith("# ")]
    return tomllib.loads("\n".join(lines))


def test_there_are_presets_for_the_common_tools():
    assert [path.name for path in FILES] == ["claude-code.toml", "codex.toml", "gemini-cli.toml"]


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_a_preset_is_a_working_runner_setup(path):
    text = path.read_text(encoding="utf-8")
    raw = tomllib.loads(text)
    assert set(raw) == {"runners"}  # nothing else to merge into your config
    roles = suggested_roles(text)
    assert set(roles) == set(REQUIRED_ROLES)
    setup = load_runner_setup({**raw, "roles": roles})
    assert setup.problems == []
    tool = raw["runners"][roles["worker"]]["command"][0]
    for name, runner in setup.runners.items():
        assert isinstance(runner, CommandRunner)
        assert name.startswith(tool)
        spec = runner.spec
        assert spec.placeholders() == []  # usable as it is; the tool picks its default model
        assert spec.prompt == "stdin"  # never an argument (SPEC.md 6.12, Windows .cmd files)
        assert spec.version_command == [tool, "--version"]
        assert spec.command[0] == tool
    assert roles["splitter"] == f"{tool}-no-tools"
    assert all(roles[role] == tool for role in REQUIRED_ROLES if role != "splitter")


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_every_preset_is_listed_in_the_readme(path):
    readme = (PRESETS / "README.md").read_text(encoding="utf-8")
    runners = tomllib.loads(path.read_text(encoding="utf-8"))["runners"]
    row = next(line for line in readme.splitlines() if line.startswith(f"| `{path.name}`"))
    assert all(f"`{name}`" in row for name in runners)


def test_the_tools_are_limited_to_the_working_folder():
    """Each preset sets the tool's own permission mode (SPEC.md 6.12)."""
    runners = {
        name: runner["command"]
        for path in FILES
        for name, runner in tomllib.loads(path.read_text(encoding="utf-8"))["runners"].items()
    }
    claude = runners["claude"]
    assert claude[claude.index("--permission-mode") + 1] == "acceptEdits"
    settings = claude[claude.index("--settings") + 1]
    assert '"enabled": true' in settings and '"failIfUnavailable": true' in settings
    assert '"allowUnsandboxedCommands": false' in settings
    for name in ("claude", "claude-no-tools"):  # nothing a worker planted in the folder runs
        assert "--strict-mcp-config" in runners[name]
        assert runners[name][runners[name].index("--setting-sources") + 1] == "user"
        assert '"disableAllHooks": true' in runners[name][runners[name].index("--settings") + 1]
    assert runners["claude-no-tools"][runners["claude-no-tools"].index("--tools") + 1] == ""
    assert runners["codex"][:4] == ["codex", "exec", "--sandbox", "workspace-write"]
    assert runners["codex-no-tools"][:4] == ["codex", "exec", "--sandbox", "read-only"]
    assert "--sandbox" in runners["gemini"]
    assert runners["gemini-no-tools"][runners["gemini-no-tools"].index("--approval-mode") + 1] == (
        "plan"
    )
    everything = " ".join(" ".join(command) for command in runners.values())
    for unsafe in ("bypassPermissions", "dangerously", "danger-full-access", "skip-trust"):
        assert unsafe not in everything
