"""doctor tests. They use fake runners, the stand-in tool and throwaway git repositories."""

import subprocess
import sys
from pathlib import Path

import pytest

from ai_taskyard.doctor import FAIL, WARN, count, run_doctor
from ai_taskyard.intake import email_imap
from ai_taskyard.intake.read.pdf import PDF_ADD_ON
from fakeimap import LOGIN_ENV, FakeMailServer, make_email

STUB = (Path(__file__).parent / "fixtures" / "agent_stub.py").as_posix()
PYTHON = Path(sys.executable).as_posix()


def git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path) -> Path:
    """A throwaway git repository with one commit on main."""
    path = tmp_path / "repo"
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    git("commit", "-q", "--allow-empty", "-m", "start", cwd=path)
    return path


def good_config(repo: Path, verifier: str = "other") -> str:
    return f"""
[projects.example-app]
path = "{repo.as_posix()}"
base_branch = "main"

[runners.strong]
type = "command"
command = ["{PYTHON}", "{STUB}", "--model", "big"]
version_command = ["{PYTHON}", "{STUB}", "--version"]

[runners.standard]
type = "command"
command = ["{PYTHON}", "{STUB}", "--model", "small"]

[runners.other]
type = "fake"

[roles]
orchestrator = "strong"
worker = "standard"
verifier = "{verifier}"
librarian = "standard"
splitter = "standard"
"""


def findings(sections, title):
    [section] = [s for s in sections if s.title == title]
    return [(f.level, f.message) for f in section.findings]


def messages(sections, level):
    return [f.message for s in sections for f in s.findings if f.level == level]


def test_all_good(home, repo, run):
    (home / "config.toml").write_text(good_config(repo), encoding="utf-8")
    sections = run_doctor(home)
    assert count(sections, FAIL) == 0, messages(sections, FAIL)
    assert count(sections, WARN) == 0, messages(sections, WARN)
    runner_lines = [m for _, m in findings(sections, "Runners")]
    assert "strong: agent-stub 1.2.3" in runner_lines
    assert len(runner_lines) == 3  # every runner checked
    assert ("ok", "worker -> standard") in findings(sections, "Roles")

    code, out, _ = run("doctor")
    assert code == 0
    assert "All good." in out
    assert "strong: agent-stub 1.2.3" in out


def test_example_config_needs_work(home, run):
    (home / "config.toml").unlink()
    run("init")  # writes the example config again
    code, out, _ = run("doctor")
    assert code == 1
    assert "FAIL  example-app: folder" in out
    assert "FAIL  strong: replace the placeholders <agent-cli>, <strongest-model>" in out
    assert "problems" in out


def test_same_model_for_worker_and_verifier_is_a_warning(home, repo):
    (home / "config.toml").write_text(good_config(repo, verifier="standard"), encoding="utf-8")
    warnings = messages(run_doctor(home), WARN)
    assert any("worker and verifier use the same model" in w for w in warnings)


def test_same_command_under_two_names_is_the_same_model(home, repo):
    copy = f'[runners.copy]\ntype = "command"\ncommand = ["{PYTHON}", "{STUB}", "--model", "small"]'
    text = good_config(repo) + "\n" + copy + "\n"
    text = text.replace('verifier = "other"', 'verifier = "copy"')
    (home / "config.toml").write_text(text, encoding="utf-8")
    assert any("same model" in w for w in messages(run_doctor(home), WARN))


def test_fallback_same_as_worker(home, repo):
    text = good_config(repo).replace("[roles]\n", '[roles]\nworker_fallback = "standard"\n')
    (home / "config.toml").write_text(text, encoding="utf-8")
    assert any("worker_fallback" in w for w in messages(run_doctor(home), WARN))


def test_project_problems(home, repo, tmp_path):
    not_repo = tmp_path / "plain"
    not_repo.mkdir()
    text = good_config(repo).replace('base_branch = "main"', 'base_branch = "develop"')
    text += f'\n[projects.plain]\npath = "{not_repo.as_posix()}"\n'
    (home / "config.toml").write_text(text, encoding="utf-8")
    problems = messages(run_doctor(home), FAIL)
    assert any("base branch 'develop' not found" in p for p in problems)
    assert any("plain:" in p and "is not a git repository" in p for p in problems)


def test_unused_runner_noted(home, repo):
    text = good_config(repo) + '\n[runners.spare]\ntype = "fake"\n'
    (home / "config.toml").write_text(text, encoding="utf-8")
    runner_lines = [m for _, m in findings(run_doctor(home), "Runners")]
    assert "spare: fake runner (not used by any role)" in runner_lines


def test_missing_tool_and_role_problems(home, repo):
    text = good_config(repo).replace(
        '[runners.other]\ntype = "fake"',
        '[runners.other]\ntype = "command"\ncommand = ["nope-xyz"]',
    )
    text = text.replace('splitter = "standard"\n', "")
    (home / "config.toml").write_text(text, encoding="utf-8")
    sections = run_doctor(home)
    assert any("other: 'nope-xyz' is not installed" in p for p in messages(sections, FAIL))
    assert ("fail", "[roles] has no runner for splitter") in findings(sections, "Roles")


EMAIL = """
[intake.email]
enabled = true
host = "imap.example.com"
folder = "agent-tasks"
allow_senders = ["you@example.com"]
"""


def test_email_checked_by_logging_in(home, repo, monkeypatch):
    server = FakeMailServer()
    server.deliver(make_email())
    monkeypatch.setattr(email_imap, "connect_imap", server.connect)
    for name, value in LOGIN_ENV.items():
        monkeypatch.setenv(name, value)
    (home / "config.toml").write_text(good_config(repo) + EMAIL, encoding="utf-8")
    assert (
        "ok",
        "email: logged in to imap.example.com; folder 'agent-tasks' opened read-only (1 email); "
        "needs your approval; taken only from you@example.com",
    ) in findings(run_doctor(home), "Intake")
    assert not server.changed_anything()

    server.logins.clear()
    assert (
        "fail",
        "email: imap.example.com:993 refused the login in AI_TASKYARD_IMAP_USER / "
        "AI_TASKYARD_IMAP_PASSWORD: [AUTHENTICATIONFAILED] Invalid credentials (Failure)",
    ) in findings(run_doctor(home), "Intake")


def test_trusted_email_warns(home, repo, monkeypatch):
    monkeypatch.setattr(email_imap, "connect_imap", FakeMailServer().connect)
    for name, value in LOGIN_ENV.items():
        monkeypatch.setenv(name, value)
    text = good_config(repo) + EMAIL + "trusted = true\n"
    (home / "config.toml").write_text(text, encoding="utf-8")
    assert any("email is trusted" in w for w in messages(run_doctor(home), WARN))


def test_file_types_read(home, repo, monkeypatch):
    (home / "config.toml").write_text(good_config(repo), encoding="utf-8")
    assert ("ok", "files read: .docx, .md, .pdf, .txt") in findings(run_doctor(home), "Intake")
    monkeypatch.setitem(sys.modules, "pypdf", None)  # the PDF add-on isn't installed
    intake = findings(run_doctor(home), "Intake")
    assert ("ok", "files read: .docx, .md, .txt") in intake
    assert (
        "warn",
        ".pdf files can't be read until you add the add-on: " + PDF_ADD_ON,
    ) in intake


def test_bad_config_stops_early(home):
    (home / "config.toml").write_text("not = [valid", encoding="utf-8")
    sections = run_doctor(home)
    assert [s.title for s in sections] == ["Workspace", "Config"]
    assert count(sections, FAIL) == 1


def test_no_workspace(tmp_path, capsys):
    from ai_taskyard.cli import main

    code = main(["--workspace", str(tmp_path / "none"), "doctor"])
    out = capsys.readouterr().out
    assert code == 1
    assert "ai-taskyard init" in out


def test_missing_workspace_folder(home, repo):
    (home / "config.toml").write_text(good_config(repo), encoding="utf-8")
    (home / "daily").rmdir()
    assert any("missing folders: daily" in p for p in messages(run_doctor(home), FAIL))
