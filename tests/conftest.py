from pathlib import Path

import pytest

from ai_taskyard.cli import main

PROJECTS_CONFIG = """\
[projects.example-app]
path = "{repo}"

[projects.other-app]
path = "{repo}"

[intake.cli]
trusted = true

[intake.folder]
enabled = true
trusted = true
"""


@pytest.fixture(autouse=True)
def no_real_workspace(monkeypatch, tmp_path):
    """Never touch ~/ai-taskyard-home: point the default at a temporary folder."""
    monkeypatch.setenv("AI_TASKYARD_HOME", str(tmp_path / "default-home"))


@pytest.fixture
def home(tmp_path) -> Path:
    """An initialised workspace with two projects in its config."""
    workspace = tmp_path / "home"
    assert main(["--workspace", str(workspace), "init"]) == 0
    repo = (tmp_path / "repo").as_posix()
    (workspace / "config.toml").write_text(PROJECTS_CONFIG.format(repo=repo), encoding="utf-8")
    return workspace


@pytest.fixture
def run(home, capsys):
    """Run the CLI against the `home` workspace; returns (exit code, stdout, stderr)."""

    def _run(*args: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = main(["--workspace", str(home), *args])
        out, err = capsys.readouterr()
        return code, out, err

    return _run
