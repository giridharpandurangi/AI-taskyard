import re
import tomllib
from pathlib import Path

import pytest

from ai_taskyard.cli import main
from ai_taskyard.config import (
    ConfigError,
    example_config,
    load_config,
    resolve_workspace,
    write_example_config,
)
from ai_taskyard.store import WORKSPACE_DIRS


def test_resolve_workspace_order(tmp_path):
    env = {"AI_TASKYARD_HOME": str(tmp_path / "from-env")}
    assert resolve_workspace(str(tmp_path / "flag"), env) == (tmp_path / "flag").resolve()
    assert resolve_workspace(None, env) == (tmp_path / "from-env").resolve()
    assert resolve_workspace(None, {}) == (Path.home() / "ai-taskyard-home").resolve()


def test_init_creates_workspace_and_config(tmp_path, capsys):
    home = tmp_path / "home"
    assert main(["init", "--workspace", str(home)]) == 0
    for name in WORKSPACE_DIRS:
        assert (home / name).is_dir()
    assert (home / "state.db").is_file()
    assert (home / "config.toml").is_file()
    assert "Created workspace" in capsys.readouterr().out


def test_init_uses_env_when_no_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_TASKYARD_HOME", str(tmp_path / "env-home"))
    assert main(["init"]) == 0
    assert (tmp_path / "env-home" / "config.toml").is_file()


def test_init_twice_keeps_config(tmp_path, capsys):
    home = tmp_path / "home"
    main(["--workspace", str(home), "init"])
    (home / "config.toml").write_text("# mine\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["--workspace", str(home), "init"]) == 0
    assert (home / "config.toml").read_text(encoding="utf-8") == "# mine\n"
    out = capsys.readouterr().out
    assert "Workspace ready" in out
    assert "Kept your existing config" in out


def test_example_config_is_valid_and_points_at_workspace(tmp_path):
    text = example_config(tmp_path / "home")
    raw = tomllib.loads(text)
    assert Path(raw["workspace"]).expanduser() == (tmp_path / "home")
    assert raw["intake"]["folder"]["trusted"] is True
    assert raw["limits"]["max_workers"] == 2


def test_example_config_loads(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    assert write_example_config(home)
    config = load_config(home)
    assert list(config.projects) == ["example-app"]
    assert config.projects["example-app"].base_branch == "main"
    assert config.cli_trusted and config.folder.enabled and config.folder.trusted
    assert not config.folder.import_existing
    assert "runners" in config.raw  # kept for later milestones
    project = config.projects["example-app"]
    assert (project.test_timeout_minutes, project.failed_test_patterns) == (30, [])


def test_examples_folder_has_the_same_config_init_writes():
    root = Path(__file__).parents[1]
    examples = (root / "examples" / "config.example.toml").read_bytes()
    packaged = (root / "src" / "ai_taskyard" / "data" / "config.example.toml").read_bytes()
    assert examples == packaged, "copy src/ai_taskyard/data/config.example.toml to examples/"


def test_spec_example_config_loads(tmp_path):
    """SPEC.md 9.3 and the code agree on the config's shape."""
    spec = (Path(__file__).parents[1] / "SPEC.md").read_text(encoding="utf-8")
    block = spec.split("### 9.3", 1)[1].split("```toml", 1)[1].split("```", 1)[0]
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(block, encoding="utf-8")
    config = load_config(home)
    assert config.projects["example-app"].test_timeout_minutes == 30


def test_missing_config(tmp_path):
    with pytest.raises(ConfigError, match="ai-taskyard init"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "text, message",
    [
        ("projects = 3", "must be a table"),
        ("[projects.app]\nbase_branch = 'main'", "needs a path"),
        ("[projects.'bad name']\npath = '/x'", "may only use"),
        ("[intake.folder]\ntrusted = 'yes'", "true or false"),
        ("not toml at all [", "config.toml"),
    ],
)
def test_config_mistakes_are_explained(tmp_path, text, message):
    (tmp_path / "config.toml").write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(tmp_path)


def test_defaults_when_sections_missing(tmp_path):
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    config = load_config(tmp_path)
    assert config.projects == {}
    assert config.cli_trusted is True
    assert config.folder.trusted is True


def test_project_settings(tmp_path):
    (tmp_path / "config.toml").write_text(
        r"""
[projects.app]
path = "~/code/app"
base_branch = "develop"
test_command = "make test"
lint_command = "make lint"
required_env = ["APP_URL", "APP_KEY"]
preflight_commands = ["make deps-check"]
forbidden_paths = [".env"]
high_risk_paths = ["deploy/"]
failed_test_patterns = ['^BROKEN: (\S+)']
test_timeout_minutes = 10
""",
        encoding="utf-8",
    )
    project = load_config(tmp_path).projects["app"]
    assert project.path == Path("~/code/app").expanduser()
    assert project.base_branch == "develop"
    assert project.test_command == "make test"
    assert project.required_env == ["APP_URL", "APP_KEY"]
    assert project.preflight_commands == ["make deps-check"]
    assert project.failed_test_patterns == [r"^BROKEN: (\S+)"]
    assert project.test_timeout_minutes == 10


def test_project_defaults(tmp_path):
    (tmp_path / "config.toml").write_text("[projects.app]\npath = '/x'\n", encoding="utf-8")
    project = load_config(tmp_path).projects["app"]
    assert project.test_command is None
    assert project.required_env == []
    assert project.test_timeout_minutes == 30


def test_limits(tmp_path):
    (tmp_path / "config.toml").write_text(
        "[limits]\nmax_workers = 4\ndaily_max_runtime_hours = 2.5\n", encoding="utf-8"
    )
    limits = load_config(tmp_path).limits
    assert limits.max_workers == 4
    assert limits.daily_max_runtime_hours == 2.5
    assert limits.daily_max_runs == 100  # default kept


def test_example_config_limits_match_defaults(tmp_path):
    from ai_taskyard.config import Limits

    write_example_config(tmp_path)
    assert load_config(tmp_path).limits == Limits()


@pytest.mark.parametrize(
    "text, message",
    [
        ("[projects.app]\npath = '/x'\ntest_cmd = 'x'", "unknown settings: test_cmd"),
        ("[projects.app]\npath = '/x'\nrequired_env = 'A'", "must be a list of text"),
        ("[projects.app]\npath = '/x'\ntest_command = 3", "must be text in quotes"),
        ("[projects.app]\npath = '/x'\nfailed_test_patterns = ['x']", "need a (group)"),
        ("[projects.app]\npath = '/x'\nfailed_test_patterns = ['(']", "failed_test_patterns"),
        ("[limits]\nmax_workers = 0", "must be a number above 0"),
        ("[limits]\nmax_workers = true", "must be a number above 0"),
        ("[limits]\nworkers = 2", "unknown settings: workers"),
    ],
)
def test_project_and_limit_mistakes(tmp_path, text, message):
    (tmp_path / "config.toml").write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=re.escape(message)):
        load_config(tmp_path)
