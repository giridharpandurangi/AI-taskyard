import os
import time

import pytest

from ai_taskyard.store import Store


def state(home, task_id: str) -> str:
    with Store.open(home) as store:
        return store.get_task(task_id).state


def last_event(home, task_id: str) -> str:
    with Store.open(home) as store:
        return store.events(task_id)[-1].message


def untrusted_cli(home) -> None:
    config = home / "config.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("[intake.cli]\ntrusted = true", "[intake.cli]\ntrusted = false"))


def test_approve(run, home):
    untrusted_cli(home)
    _, out, _ = run("add", "Fix the header", "--project", "example-app")
    assert "decide with: ai-taskyard approve T-0001" in out
    code, out, _ = run("approve", "T-0001")
    assert code == 0
    assert "Approved T-0001. It's queued" in out
    assert state(home, "T-0001") == "queued"
    assert last_event(home, "T-0001") == "approved by you"


def test_reject(run, home):
    untrusted_cli(home)
    run("add", "Fix the header", "--project", "example-app")
    code, out, _ = run("reject", "T-0001")
    assert code == 0
    assert "Rejected T-0001" in out
    assert state(home, "T-0001") == "cancelled"


@pytest.mark.parametrize("command", ["approve", "reject", "retry", "stop"])
def test_wrong_state_is_explained(run, home, command):
    run("add", "Fix the header", "--project", "example-app")  # trusted: queued
    code, _, err = run(command, "T-0001")
    assert code == 1
    assert f"T-0001 is queued; `{command}` only works on" in err
    assert state(home, "T-0001") == "queued"


def test_approve_refuses_a_task_without_a_project(run, home):
    note = home / "inbox" / "note.txt"
    note.write_text("Fix the header\n", encoding="utf-8")
    os.utime(note, (time.time() - 60, time.time() - 60))  # settled: written a minute ago
    run("run", "--once")
    assert state(home, "T-0001") == "awaiting_approval"
    code, _, err = run("approve", "T-0001")
    assert code == 1
    assert "has no project" in err
    assert state(home, "T-0001") == "awaiting_approval"


def test_approve_refuses_a_project_no_longer_in_config(run, home):
    untrusted_cli(home)
    run("add", "Fix the header", "--project", "example-app")
    config = home / "config.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("[projects.example-app]", "[projects.renamed-app]"))
    code, _, err = run("approve", "T-0001")
    assert code == 1
    assert "project 'example-app' isn't in config.toml" in err


def test_retry_a_task_that_needs_you(run, home):
    run("add", "Fix the header", "--project", "example-app")
    _, out, _ = run("run", "--once")  # the test config's repo doesn't exist
    assert state(home, "T-0001") == "needs_you"
    assert "fix what it needs, then retry T-0001" in out
    code, out, _ = run("retry", "T-0001")
    assert code == 0
    assert "T-0001 is back in the queue" in out
    assert state(home, "T-0001") == "queued"


def test_retry_a_failed_task(run, home):
    run("add", "Fix the header", "--project", "example-app")
    with Store.open(home) as store:
        for step in ("preflight", "planning", "working", "failed"):
            store.set_state("T-0001", step)
    assert run("retry", "T-0001")[0] == 0
    assert state(home, "T-0001") == "queued"


def test_cancel(run, home):
    run("add", "Fix the header", "--project", "example-app")
    code, out, _ = run("cancel", "T-0001")
    assert code == 0
    assert "Cancelled T-0001" in out
    assert state(home, "T-0001") == "cancelled"
    code, _, err = run("cancel", "T-0001")
    assert code == 1
    assert "T-0001 is cancelled; `cancel` only works on a task that isn't finished" in err


def family(home, children: int = 2) -> tuple[str, list[str]]:
    """A task split into child tasks, as the engine leaves it: the parent working, its first
    child queued and the others waiting their turn (new)."""
    with Store.open(home) as store:

        def make(title: str, parent: str | None = None) -> str:
            return store.create_task(
                title=title,
                project="example-app",
                source="cli",
                source_id=store.new_source("cli"),
                trust="trusted",
                risk=None,
                parent_id=parent,
            ).id

        parent = make("Big job")
        for step in ("queued", "preflight", "planning", "working"):
            store.set_state(parent, step)
        kids = [make(f"Part {number}", parent) for number in range(1, children + 1)]
        store.set_state(kids[0], "queued", "child task 1: it goes first")
    return parent, kids


def walk(home, task_id: str, *steps: str) -> None:
    with Store.open(home) as store:
        for step in steps:
            store.set_state(task_id, step)


def test_retry_brings_back_children_stopped_with_it_after_a_note(run, home):
    parent, (first, second) = family(home)
    walk(home, first, "preflight", "planning", "working")
    assert run("stop", parent)[0] == 0
    assert state(home, first) == "needs_you"
    with Store.open(home) as store:  # the librarian, say, writes to its history meanwhile
        store.add_note(first, "librarian: nothing new to learn")
    code, out, _ = run("retry", parent)
    assert code == 0
    assert f"Its child tasks too: {first}." in out
    assert [state(home, t) for t in (parent, first, second)] == ["queued", "queued", "new"]


def test_unknown_task(run):
    code, _, err = run("approve", "T-0099")
    assert code == 1
    assert "no task T-0099" in err
