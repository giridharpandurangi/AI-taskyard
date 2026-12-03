from pathlib import Path

import pytest

from ai_taskyard.cli import main
from ai_taskyard.models import Task
from ai_taskyard.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


def task_file(home, task_id="T-0001") -> Task:
    return Task.from_markdown((home / "tasks" / task_id / "task.md").read_text(encoding="utf-8"))


def state_of(home, task_id="T-0001") -> str:
    with Store.open(home) as store:
        return store.get_task(task_id).state


def test_add_typed_task(run, home):
    code, out, err = run("add", "Fix the login page", "--project", "example-app")
    assert code == 0, err
    assert "Added T-0001: Fix the login page" in out
    assert "state: queued" in out
    task = task_file(home)
    assert (task.title, task.project, task.source, task.trust) == (
        "Fix the login page",
        "example-app",
        "cli",
        "trusted",
    )
    assert task.risk is None  # set later by you or the orchestrator
    assert task.what == "Fix the login page"
    source = home / "tasks" / "T-0001" / "source" / "typed.txt"
    assert source.read_text(encoding="utf-8") == "Fix the login page\n"
    assert state_of(home) == "queued"


def test_add_with_risk(run, home):
    code, out, _ = run("add", "Change deploy config", "--project", "example-app", "--risk", "high")
    assert code == 0
    assert "risk: high" in out
    assert task_file(home).risk == "high"


def test_add_with_file(run, home, tmp_path):
    details = tmp_path / "details.md"
    details.write_text(
        "---\nproject: other-app\npriority: high\n---\n"
        "## What\nThe login page breaks on long emails.\n\n## Done when\n- Long emails work.\n",
        encoding="utf-8",
    )
    code, _, err = run("add", "Fix login", "--project", "example-app", "--file", str(details))
    assert code == 0, err
    task = task_file(home)
    assert task.title == "Fix login"
    assert task.project == "example-app"  # the command line wins over the file
    assert task.priority == "high"
    assert task.what == "The login page breaks on long emails."
    assert task.done_when == "- Long emails work."
    copied = home / "tasks" / "T-0001" / "source" / "details.md"
    assert copied.read_text(encoding="utf-8") == details.read_text(encoding="utf-8")


def test_add_with_done_when_but_no_what_heading(run, home, tmp_path):
    details = tmp_path / "details.md"
    details.write_text(
        "Add a farewell function next to greet.\n\n## Done when\n- farewell works\n",
        encoding="utf-8",
    )
    assert run("add", "Farewell", "--project", "example-app", "--file", str(details))[0] == 0
    task = task_file(home)
    assert task.what == "Add a farewell function next to greet."  # not just the title
    assert task.done_when == "- farewell works"


def test_add_with_plain_text_file(run, home, tmp_path):
    details = tmp_path / "notes.txt"
    details.write_text("Users report a blank page.\nIt started on Monday.\n", encoding="utf-8")
    assert run("add", "Blank page", "--project", "example-app", "--file", str(details))[0] == 0
    assert task_file(home).what == "Users report a blank page.\nIt started on Monday."


def test_add_unknown_project(run, home):
    code, _, err = run("add", "Fix it", "--project", "nope")
    assert code == 1
    assert "project 'nope' is not in config.toml" in err
    assert "example-app" in err
    assert not (home / "tasks" / "T-0001").exists()


def test_add_missing_file(run, tmp_path):
    code, _, err = run(
        "add", "Fix it", "--project", "example-app", "--file", str(tmp_path / "x.md")
    )
    assert code == 1
    assert "no such file" in err


def test_add_unsupported_file(run, tmp_path):
    sheet = tmp_path / "plan.xls"
    sheet.write_bytes(b"\xd0\xcf")
    code, _, err = run("add", "Fix it", "--project", "example-app", "--file", str(sheet))
    assert code == 1
    assert "can't read .xls files (supported: .docx, .md, .pdf, .txt)" in err


def test_add_unreadable_file(run, tmp_path):
    pdf = tmp_path / "spec.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    code, _, err = run("add", "Fix it", "--project", "example-app", "--file", str(pdf))
    assert code == 1
    assert "can't read spec.pdf: the PDF can't be read" in err


def test_add_scanned_pdf(run):
    scanned = FIXTURES / "scanned.pdf"
    code, _, err = run("add", "Fix it", "--project", "example-app", "--file", str(scanned))
    assert code == 1
    assert "the PDF has no text in it (a scanned image?)" in err


def test_add_word_file(run, home):
    word = FIXTURES / "two-changes.docx"
    code, out, _ = run("add", "Two changes", "--project", "example-app", "--file", str(word))
    assert code == 0
    task = (home / "tasks" / "T-0001" / "task.md").read_text(encoding="utf-8")
    assert "- Add a dark mode switch to the settings page." in task
    assert (home / "tasks" / "T-0001" / "source" / "two-changes.docx").is_file()


def test_add_empty_title(run):
    code, _, err = run("add", "   ", "--project", "example-app")
    assert code == 1
    assert "title is empty" in err


def test_add_bad_risk_is_refused_by_parser(run):
    with pytest.raises(SystemExit):
        run("add", "Fix it", "--project", "example-app", "--risk", "extreme")


def test_add_untrusted_cli_waits_for_approval(run, home):
    config = home / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "[intake.cli]\ntrusted = true", "[intake.cli]\ntrusted = false"
        ),
        encoding="utf-8",
    )
    code, out, _ = run("add", "Fix it", "--project", "example-app", "--risk", "low")
    assert code == 0
    assert "waiting for your OK" in out
    task = task_file(home)
    assert task.trust == "needs-approval"
    assert task.risk == "normal"  # untrusted sources are never low risk
    assert state_of(home) == "awaiting_approval"


def test_add_long_title_is_shortened(run, home):
    assert run("add", "word " * 40, "--project", "example-app")[0] == 0
    title = task_file(home).title
    assert len(title) <= 80
    assert title.endswith("...")


def test_add_without_init(tmp_path, capsys):
    code = main(["--workspace", str(tmp_path / "empty"), "add", "x", "--project", "a"])
    assert code == 1
    assert "ai-taskyard init" in capsys.readouterr().err


def test_add_numbers_tasks(run):
    for title in ("one", "two", "three"):
        run("add", title, "--project", "example-app")
    code, out, _ = run("add", "four", "--project", "example-app")
    assert "Added T-0004: four" in out
