import tomllib

import pytest

from ai_taskyard.config import example_config
from ai_taskyard.runners import (
    RunnerConfigError,
    build_runner,
    load_runner_setup,
)
from ai_taskyard.runners.command import CommandRunner
from ai_taskyard.runners.fake import FakeRunner

ROLES_OK = """
[roles]
orchestrator = "a"
worker = "a"
verifier = "b"
librarian = "a"
splitter = "a"
"""


def setup_from(text: str):
    return load_runner_setup(tomllib.loads(text))


def test_example_config_loads_with_placeholders(tmp_path):
    setup = setup_from(example_config(tmp_path))
    assert setup.problems == []
    assert set(setup.runners) == {"strong", "standard", "other"}
    assert setup.roles["verifier"] == "other"
    assert setup.runner_for("orchestrator").name == "strong"
    assert not setup.runner_for("worker").check().ok  # placeholders not filled in yet


def test_command_and_fake_runners():
    setup = setup_from(
        """
[runners.a]
type = "command"
command = ["tool", "--model", "m"]
prompt = "file"
version_command = ["tool", "--version"]
startup_block_patterns = ["sign in"]
rate_limit_patterns = ["slow down"]
auth_error_patterns = ["expired"]
cost_pattern = 'cost: \\$([0-9.]+)'

[runners.b]
type = "fake"
output = "pretend"
"""
        + ROLES_OK
    )
    assert setup.problems == []
    a, b = setup.runners["a"], setup.runners["b"]
    assert isinstance(a, CommandRunner) and isinstance(b, FakeRunner)
    assert a.spec.prompt == "file"
    assert a.spec.rate_limit_patterns == ["slow down"]
    assert a.spec.cost_pattern == "cost: \\$([0-9.]+)"
    assert b.default.output == "pretend"


def test_an_argument_may_be_empty():
    runner = build_runner("a", {"type": "command", "command": ["tool", "--tools", ""]})
    assert runner.spec.command == ["tool", "--tools", ""]


def test_default_patterns_kept_when_not_set():
    runner = build_runner("a", {"type": "command", "command": ["tool"]})
    assert runner.spec.rate_limit_patterns  # built-in defaults
    assert runner.spec.startup_block_patterns == []


@pytest.mark.parametrize(
    "table, message",
    [
        ("type = 'cloud'", "type must be one of command, fake"),
        ("type = 'command'", "command must be a list of text"),
        ("type = 'command'\ncommand = []", "command must be a list of text"),
        ("type = 'command'\ncommand = 'tool'", "command must be a list of text"),
        ("type = 'command'\ncommand = ['', '--x']", "command must be a list of text"),
        ("type = 'command'\ncommand = ['t']\nauth_error_patterns = ['']", "must be a list of"),
        ("type = 'command'\ncommand = ['t']\nprompt = 'pipe'", "prompt must be one of"),
        ("type = 'command'\ncommand = ['t']\nmodel = 'x'", "unknown settings: model"),
        ("type = 'command'\ncommand = ['t']\nrate_limit_patterns = ['(']", "isn't a valid pattern"),
        ("type = 'command'\ncommand = ['t']\ncost_pattern = 'cost'", "needs a (group)"),
        ("type = 'fake'\nexit_code = 'one'", "exit_code a number"),
    ],
)
def test_runner_mistakes(table, message):
    setup = setup_from("[runners.a]\n" + table + "\n" + ROLES_OK.replace('"b"', '"a"'))
    assert any(message in p for p in setup.problems), setup.problems
    assert "a" not in setup.runners


def test_role_mistakes():
    setup = setup_from(
        """
[runners.a]
type = "fake"

[roles]
orchestrator = "a"
worker = "missing"
verifier = 3
reviewer = "a"
"""
    )
    problems = "\n".join(setup.problems)
    assert "worker uses runner 'missing', which isn't set up" in problems
    assert "verifier must name a runner" in problems
    assert "reviewer is not a role" in problems
    assert "has no runner for librarian" in problems
    assert "has no runner for splitter" in problems
    assert setup.roles == {"orchestrator": "a"}


def test_runner_for_unset_role():
    setup = setup_from("")
    with pytest.raises(RunnerConfigError, match="no runner set for the worker role"):
        setup.runner_for("worker")


def test_worker_fallback_is_optional():
    setup = setup_from("[runners.a]\ntype = 'fake'\n[runners.b]\ntype = 'fake'\n" + ROLES_OK)
    assert setup.problems == []
    assert "worker_fallback" not in setup.roles


def test_runners_must_be_a_table():
    assert "[runners] must be a table" in setup_from("runners = 1").problems
