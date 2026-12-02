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
