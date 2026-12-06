import pytest

from ai_taskyard.store import Store


def test_list_empty(run):
    code, out, _ = run("list")
    assert code == 0
    assert "No tasks yet." in out


def test_list_shows_tasks_in_order(run):
    run("add", "Fix the login page", "--project", "example-app")
    run("add", "Change deploy config", "--project", "other-app", "--risk", "high")
    code, out, _ = run("list")
    assert code == 0
    lines = out.strip().splitlines()
    assert lines[0].split() == ["ID", "STATE", "RISK", "PROJECT", "TITLE"]
    assert lines[1].split()[:4] == ["T-0001", "queued", "-", "example-app"]
    assert lines[1].endswith("Fix the login page")
    assert lines[2].split()[:4] == ["T-0002", "queued", "high", "other-app"]


def test_list_filter_by_state(run, home):
    run("add", "one", "--project", "example-app")
    run("add", "two", "--project", "example-app")
    with Store.open(home) as store:
        store.set_state("T-0002", "preflight")
    _, out, _ = run("list", "--state", "preflight")
    assert "T-0002" in out
    assert "T-0001" not in out
    _, out, _ = run("list", "--state", "done")
    assert "No tasks in state done." in out


def test_list_rejects_unknown_state(run):
    with pytest.raises(SystemExit):
        run("list", "--state", "sleeping")


def test_show_task(run, home):
    run("add", "Fix the login page", "--project", "example-app", "--risk", "low")
    code, out, _ = run("show", "T-0001")
    assert code == 0
    assert out.startswith("T-0001  Fix the login page")
    assert "State:    queued" in out
    assert "Risk:     low" in out
    assert "Source:   cli (S-0001), trusted" in out
    assert "Original: typed.txt" in out
    assert "--- task.md ---" in out
    assert "## What" in out
    assert "new -> queued  cli is a trusted source" in out


def test_show_lists_later_files_when_present(run, home):
    run("add", "Fix it", "--project", "example-app")
    folder = home / "tasks" / "T-0001"
    (folder / "plan.md").write_text("## Goal\nFix it\n", encoding="utf-8")
    (folder / "verdict-1.json").write_text('{"pass": true}\n', encoding="utf-8")
    _, out, _ = run("show", "t-0001")
    assert "--- plan.md ---" in out
    assert "--- verdict-1.json ---" in out
    assert "--- preflight.md ---" not in out
    assert "Checks:" not in out
    assert "Branch:" not in out


def test_show_lists_checks_and_branch(run, home):
    run("add", "Fix it", "--project", "example-app")
    with Store.open(home) as store:
        store.add_check("T-0001", 1, "evidence", True, "looks right")
        store.add_check("T-0001", 1, "verifier", False, "not met: it works")
    _, out, _ = run("show", "T-0001")
    assert "Checks:\n  round 1  evidence  passed  looks right\n" in out
    assert "  round 1  verifier  FAILED  not met: it works\n" in out


def test_show_unknown_task(run):
    code, _, err = run("show", "T-0042")
    assert code == 1
    assert "no task T-0042" in err


TRICK = "\x1b]0;window title\x07\x1b[8mFix the header"


def test_titles_and_errors_from_outside_cant_control_the_terminal(run, home):
    """Security audit F-21: an email subject with escape codes reached `list` and `show`."""
    with Store.open(home) as store:
        task = store.create_task(
            title=TRICK,
            project="example-app",
            source="email",
            source_id=store.new_source("email"),
            trust="needs-approval",
            risk=None,
        )
        assert store.get_task(task.id).title == "Fix the header"
        # A title stored before this was fixed, still holding the codes:
        with store._transaction():
            store._db.execute("UPDATE tasks SET title = ? WHERE id = ?", (TRICK, task.id))
        store.record_source_check("email", f"bad name {TRICK}", unhealthy_after=1)
    for command in (["list"], ["show", task.id], ["doctor"], ["status"]):
        _, out, err = run(*command)
        assert "\x1b" not in out + err and "\x07" not in out + err, command
    _, out, _ = run("list")
    assert out.rstrip().endswith("example-app  Fix the header")


def test_the_daily_log_holds_no_control_codes():
    from ai_taskyard.dailylog import inert

    assert inert(TRICK) == "Fix the header"
