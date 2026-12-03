import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

from ai_taskyard.models import Task
from ai_taskyard.store import (
    SCHEMA_VERSION,
    WORKSPACE_DIRS,
    Baseline,
    InvalidMove,
    Store,
    TaskNotFound,
    TaskWork,
    WorkspaceError,
    now,
)


@pytest.fixture
def store(tmp_path):
    with Store.create(tmp_path / "home") as s:
        yield s


def add(store: Store, title: str = "Fix the login page", **extra) -> Task:
    source_id = store.new_source("cli")
    fields = dict(
        title=title,
        project="example-app",
        source="cli",
        source_id=source_id,
        trust="trusted",
        risk=None,
    )
    fields.update(extra)
    return store.create_task(**fields)


def test_create_makes_workspace_layout(tmp_path):
    home = tmp_path / "home"
    Store.create(home).close()
    for name in WORKSPACE_DIRS:
        assert (home / name).is_dir()
    assert (home / "state.db").is_file()


def test_create_is_safe_to_run_twice(tmp_path):
    home = tmp_path / "home"
    with Store.create(home) as s:
        add(s)
    with Store.create(home) as s:
        assert len(s.list_tasks()) == 1


def test_open_missing_workspace(tmp_path):
    with pytest.raises(WorkspaceError, match="ai-taskyard init"):
        Store.open(tmp_path / "nowhere")


def test_open_rejects_other_schema_version(tmp_path):
    home = tmp_path / "home"
    Store.create(home).close()
    db = sqlite3.connect(home / "state.db")
    db.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    db.commit()
    db.close()
    with pytest.raises(WorkspaceError, match="newer version"):
        Store.open(home)


def test_ids_count_up(store):
    assert [add(store).id for _ in range(3)] == ["T-0001", "T-0002", "T-0003"]
    assert store.new_source("folder") == "S-0004"


def test_task_folder_and_file(store):
    task = add(store, what="Details here", source_texts={"typed.txt": "Fix the login page\n"})
    folder = store.task_dir(task.id)
    assert (folder / "source" / "typed.txt").read_text(encoding="utf-8") == "Fix the login page\n"
    on_disk = Task.from_markdown(store.task_file(task.id).read_text(encoding="utf-8"))
    assert on_disk == task
    assert on_disk.what == "Details here"


def test_source_files_are_copied(store, tmp_path):
    original = tmp_path / "request.txt"
    original.write_text("please fix", encoding="utf-8")
    task = add(store, source_files={"request.txt": original})
    assert (store.task_dir(task.id) / "source" / "request.txt").read_text() == "please fix"
    assert original.exists()


def test_new_task_state_and_event(store):
    task = add(store)
    row = store.get_task(task.id)
    assert row.state == "new"
    assert row.title == "Fix the login page"
    events = store.events(task.id)
    assert [(e.kind, e.to_state) for e in events] == [("created", "new")]


def test_set_state_records_event(store):
    task = add(store)
    store.set_state(task.id, "queued", "trusted source")
    assert store.get_task(task.id).state == "queued"
    last = store.events(task.id)[-1]
    assert (last.from_state, last.to_state, last.message) == ("new", "queued", "trusted source")


def test_set_state_blocks_moves_not_in_the_table(store):
    task = add(store)
    with pytest.raises(InvalidMove):
        store.set_state(task.id, "done")
    with pytest.raises(InvalidMove):
        store.set_state(task.id, "sleeping")
    assert store.get_task(task.id).state == "new"
    assert len(store.events(task.id)) == 1


def test_unknown_task(store):
    with pytest.raises(TaskNotFound):
        store.get_task("T-9999")
    with pytest.raises(TaskNotFound):
        store.set_state("T-9999", "queued")


def test_get_task_accepts_lower_case_id(store):
    task = add(store)
    assert store.get_task(task.id.lower()).id == task.id


def test_list_filters_by_state(store):
    first, second = add(store, "one"), add(store, "two")
    store.set_state(second.id, "awaiting_approval")
    assert [t.id for t in store.list_tasks()] == [first.id, second.id]
    assert [t.id for t in store.list_tasks("awaiting_approval")] == [second.id]
    assert store.list_tasks("done") == []


def test_failed_create_records_nothing(store):
    with pytest.raises(ValueError):
        add(store, risk="extreme")
    assert store.list_tasks() == []
    # the next task still gets the first ID
    assert add(store).id == "T-0001"


def test_sources_finish(store):
    source_id = store.new_source("folder", "a.txt", "inbox/processed/S-0001-a.txt")
    assert [s.id for s in store.unfinished_sources("folder")] == [source_id]
    assert store.unfinished_sources("cli") == []
    store.finish_source(source_id)
    assert store.unfinished_sources("folder") == []


def test_two_connections_share_state(tmp_path):
    home = tmp_path / "home"
    Store.create(home).close()
    with Store.open(home) as a, Store.open(home) as b:
        add(a, "from a")
        add(b, "from b")
        assert [t.title for t in a.list_tasks()] == ["from a", "from b"]
        assert [t.id for t in b.list_tasks()] == ["T-0001", "T-0002"]


def test_workspace_path_kept(tmp_path):
    with Store.create(tmp_path / "home") as s:
        assert s.workspace == Path(tmp_path / "home")
        assert s.task_file("T-0001") == tmp_path / "home" / "tasks" / "T-0001" / "task.md"


def test_upgrades_a_version_1_workspace(tmp_path):
    """A state.db from M1 (schema version 1) is upgraded in place, keeping its tasks."""
    from ai_taskyard.store import _SCHEMA

    home = tmp_path / "home"
    home.mkdir()
    db = sqlite3.connect(home / "state.db")
    db.executescript(_SCHEMA)
    db.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
    db.execute(
        "INSERT INTO sources VALUES (1, 'S-0001', 'cli', '', '', 'done', '2026-12-01T10:00:00')"
    )
    db.execute(
        "INSERT INTO tasks VALUES (1, 'T-0001', 'Old task', 'app', 'cli', 'S-0001', 'trusted',"
        " NULL, 'normal', 'queued', '2026-12-01T10:00:00', '2026-12-01T10:00:00')"
    )
    db.commit()
    db.close()
    with Store.open(home) as store:
        assert store.get_task("T-0001").title == "Old task"
        assert store.bump_preflight_tries("T-0001") == 1
        assert store.usage_on(date(2026, 12, 1)).runs == 0
        assert store.worker_attempts("T-0001") == 0  # version 4's columns are in place
        assert store.paused_runners() == {}
        assert store.decisions() == []  # version 5's
        assert store.children("T-0001") == []
        assert store.get_task("T-0001").parent_id is None
    raw = sqlite3.connect(home / "state.db")
    assert raw.execute("SELECT value FROM meta").fetchone()[0] == str(SCHEMA_VERSION)
    raw.close()


def test_not_a_taskyard_database(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "state.db").write_bytes(b"")
    with pytest.raises(WorkspaceError, match="not an AI Taskyard database"):
        Store.open(home)


def test_preflight_tries(store):
    task = add(store)
    assert store.bump_preflight_tries(task.id) == 1
    assert store.bump_preflight_tries(task.id) == 2
    store.reset_preflight_tries(task.id)
    assert store.bump_preflight_tries(task.id) == 1
    with pytest.raises(TaskNotFound):
        store.bump_preflight_tries("T-9999")


def test_runs_and_usage(store):
    task = add(store)
    day = datetime(2026, 12, 2, 9, 0).astimezone()
    for minutes, cost in ((10, 0.5), (20, None)):
        store.record_run(
            task_id=task.id,
            role="worker",
            runner="standard",
            started=day,
            duration_s=minutes * 60,
            exit_code=0,
            failure_kind=None,
            cost=cost,
        )
    usage = store.usage_on(date(2026, 12, 2))
    assert (usage.runs, usage.runtime_s, usage.cost) == (2, 1800.0, 0.5)
    assert store.usage_on(date(2026, 12, 3)).runs == 0


def test_baselines(store):
    assert store.get_baseline("app", "abc", "make test") is None
    baseline = Baseline(
        project="app",
        commit_sha="abc",
        test_command="make test",
        ran_at="2026-12-02T09:00:00+05:30",
        status="failed",
        exit_code=1,
        failing=["tests/test_a.py::test_one"],
        duration_s=12.5,
        output_tail="1 failed",
    )
    store.save_baseline(baseline)
    assert store.get_baseline("app", "abc", "make test") == baseline
    assert store.get_baseline("app", "abc", "pytest") is None  # a changed command reruns
    assert store.get_baseline("app", "def", "make test") is None  # so does a new commit


def test_task_work(store, tmp_path):
    task = add(store)
    assert store.get_work(task.id) is None
    work = TaskWork(task.id, "example-app", "abc123", "ai-taskyard/T-0001", tmp_path / "wt", "now")
    store.save_work(work)
    assert store.get_work(task.id) == work
    store.delete_work(task.id)
    assert store.get_work(task.id) is None


def test_checks_by_round(store):
    task = add(store)
    assert store.latest_round(task.id) == 0
    store.add_check(task.id, 1, "evidence", True, "ok")
    store.add_check(task.id, 1, "verifier", False, "criterion 2 not met")
    store.add_check(task.id, 2, "evidence", True, "ok")
    assert store.latest_round(task.id) == 2
    assert [(c.kind, c.passed) for c in store.checks_for(task.id, 1)] == [
        ("evidence", True),
        ("verifier", False),
    ]
    assert len(store.checks_for(task.id)) == 3


def test_jobs(store):
    task = add(store)
    store.start_job(task.id, "worker", "standard")
    assert [(j.task_id, j.kind, j.runner) for j in store.jobs()] == [
        (task.id, "worker", "standard")
    ]
    store.end_job(task.id)
    assert store.jobs() == []


def test_set_risk_updates_the_task_file(store):
    task = add(store)
    store.set_risk(task.id, "high", "touches deploy/")
    assert store.get_task(task.id).risk == "high"
    assert Task.from_markdown(store.task_file(task.id).read_text(encoding="utf-8")).risk == "high"
    assert store.events(task.id)[-1].message == "risk set to high: touches deploy/"
    with pytest.raises(ValueError):
        store.set_risk(task.id, "extreme", "no")


def test_record_run_returns_its_number(store):
    task = add(store)
    fields = dict(
        task_id=task.id,
        role="worker",
        runner="fake",
        started=datetime(2026, 12, 2, 9, 0).astimezone(),
        duration_s=1.0,
        exit_code=0,
        failure_kind=None,
        cost=None,
    )
    assert store.record_run(**fields) == 1
    assert store.record_run(**fields) == 2
    assert store.worker_runs(task.id) == 2


def record(store, task_id, role="worker", failure_kind=None):
    store.record_run(
        task_id=task_id,
        role=role,
        runner="standard",
        started=now(),
        duration_s=1.0,
        exit_code=0 if failure_kind is None else 1,
        failure_kind=failure_kind,
        cost=None,
    )


def test_worker_attempts_count_from_your_last_retry(store):
    task = add(store)
    record(store, task.id)
    record(store, task.id, failure_kind="crash")
    record(store, task.id, failure_kind="rate_limit")  # the tool never got to work
    record(store, task.id, role="verifier")
    assert store.worker_attempts(task.id) == 3
    assert store.worker_attempts(task.id, not_counted=("rate_limit", "auth")) == 2
    store.reset_retries(task.id)
    assert store.worker_attempts(task.id) == 0
    record(store, task.id)
    assert store.worker_attempts(task.id, not_counted=("rate_limit",)) == 1


def test_failed_checks_count_rounds_from_your_last_retry(store):
    task = add(store)
    store.add_check(task.id, 1, "evidence", False, "no report")
    store.add_check(task.id, 2, "evidence", True, "")
    store.add_check(task.id, 2, "verifier", False, "not met")
    store.add_check(task.id, 3, "evidence", False, "no commits")
    assert store.failed_checks(task.id, "evidence") == 2
    assert store.failed_checks(task.id, "verifier") == 1
    assert store.failed_checks(task.id, "tests") == 0
    store.reset_retries(task.id)
    assert store.failed_checks(task.id, "evidence") == 0
    store.add_check(task.id, 4, "evidence", False, "no report")
    assert store.failed_checks(task.id, "evidence") == 1


def test_paused_runners(store):
    assert store.paused_runners() == {}
    store.pause_runner("standard", "it asked to sign in")
    store.pause_runner("other", "not installed")
    store.pause_runner("standard", "its login expired")  # the latest reason wins
    paused = store.paused_runners()
    assert sorted(paused) == ["other", "standard"]
    assert paused["standard"].reason == "its login expired"
    assert store.unpause_runner("standard")
    assert not store.unpause_runner("standard")
    assert sorted(store.paused_runners()) == ["other"]


def test_history_is_stored_as_plain_text(store):
    task = add(store)
    store.add_note(task.id, "\x1b[1mbold\x1b[0m and a NUL\x00 here")
    assert store.events(task.id)[-1].message == "bold and a NUL here"


def test_child_tasks_record_their_parent(store):
    parent = add(store)
    first = add(store, "First part", parent_id=parent.id)
    second = add(store, "Second part", parent_id=parent.id)
    assert [row.id for row in store.children(parent.id)] == [first.id, second.id]
    assert store.get_task(first.id).parent_id == parent.id
    assert "parent: T-0001" in store.task_file(first.id).read_text(encoding="utf-8")
    assert store.start_commit(first.id) is None
    store.set_start_commit(second.id, "abc123")
    assert store.start_commit(second.id) == "abc123"


def test_worker_runner_override(store):
    task = add(store)
    assert store.worker_runner(task.id) is None
    store.set_worker_runner(task.id, "other")
    assert store.worker_runner(task.id) == "other"


def set_state(store: Store, task_id: str, state: str) -> None:
    """Put a task straight into a state (the moves themselves are tested elsewhere)."""
    store._db.execute("UPDATE tasks SET state = ? WHERE id = ?", (state, task_id))
    store._db.commit()


def test_the_librarians_queue(store):
    """A task joins the queue when it ends after worker or verifier runs the librarian hasn't
    seen (SPEC.md 6.9)."""
    done, failed, waiting, working = (add(store).id for _ in range(4))
    for task_id in (done, failed, waiting, working):
        record(store, task_id)
    record(store, done, role="orchestrator")  # not work the librarian learns from
    set_state(store, done, "done")
    set_state(store, failed, "failed")
    set_state(store, waiting, "needs_you")
    set_state(store, working, "working")
    found = store.tasks_to_learn_from()
    assert [task_id for task_id, _ in found] == [done, failed, waiting]

    for task_id, through in found:
        store.add_learning(task_id, through)
    assert store.tasks_to_learn_from() == []
    seq = store.learning(task_id=done)[0].seq
    store.start_learning(seq)
    assert store.get_learning(seq).started
    assert store.release_learning(seq, unusable=True) == 1
    assert store.get_learning(seq).started is None
    store.to_confirm(seq, ["F-0001", "F-0002"])
    item = store.get_learning(seq)
    assert (item.step, item.facts, item.tries) == ("confirm", ["F-0001", "F-0002"], 0)
    assert [i.task_id for i in store.learning(("librarian", "confirm"))] == [done, failed, waiting]
    store.finish_learning(seq, "done", "F-0001 added")
    assert store.get_learning(seq).step == "done"

    before = store.learning(task_id=waiting)[0].through_run
    record(store, waiting, role="verifier")  # retried, worked on again, ended again
    ((again, through),) = store.tasks_to_learn_from()
    assert again == waiting and through > before


def test_runs_that_never_started_arent_learned_from(store):
    task_id = add(store).id
    record(store, task_id, failure_kind="auth")
    set_state(store, task_id, "needs_you")
    assert store.tasks_to_learn_from(never_started=("auth", "rate_limit")) == []
    assert [t for t, _ in store.tasks_to_learn_from()] == [task_id]
    record(store, task_id, failure_kind="crash")  # it got going, then failed
    assert [t for t, _ in store.tasks_to_learn_from(("auth",))] == [task_id]


def test_fact_numbers_never_repeat(store):
    assert store.next_fact_number() == 1
    assert store.next_fact_number(at_least=7) == 8
    assert store.next_fact_number() == 9


@pytest.mark.parametrize("had_input", [True, False])
def test_upgrading_to_version_7_keeps_an_inbox_in_use_switched_on(tmp_path, had_input):
    """A workspace that took input before has been checking its inbox: nothing is skipped."""
    home = tmp_path / "home"
    with Store.create(home) as store:
        if had_input:
            store.new_source("folder", "a.txt")
        store._db.execute("DROP TABLE intake_sources")
        store._db.execute("DROP TABLE source_checks")
        store._db.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
        store._db.commit()
    with Store.open(home) as store:
        assert store.is_connected("folder") is had_input
        assert store.source_checks_on(date(2026, 12, 1)) == {}


def test_upgrading_to_version_8_adds_the_splitters_queue(tmp_path):
    home = tmp_path / "home"
    with Store.create(home) as store:
        task_id = add(store).id
        store._db.execute("DROP TABLE splits")
        store._db.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")
        store._db.commit()
    with Store.open(home) as store:
        assert store.splits() == []  # tasks from before aren't split
        seq = store.add_split(task_id)
        assert store.split_waiting(task_id)
        store.start_split(seq)
        assert store.release_split(seq, unusable=True) == 1
        store.finish_split(seq, "done", "it asks for one thing")
        (item,) = store.splits(task_id=task_id)
        assert (item.step, item.tries, item.started) == ("done", 1, None)
        assert not store.split_waiting(task_id)


def test_upgrading_to_version_6_doesnt_learn_from_old_tasks(tmp_path):
    """Tasks that ended before there was a librarian aren't all learned from at once."""
    home = tmp_path / "home"
    with Store.create(home) as store:
        ended, queued = add(store).id, add(store).id
        record(store, ended)
        record(store, queued)
        set_state(store, ended, "done")
        store._db.execute("DROP TABLE learning")
        store._db.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
        store._db.commit()
    with Store.open(home) as store:
        (old,) = store.learning()
        assert (old.task_id, old.step) == (ended, "dropped")
        assert old.outcome == "ended before AI Taskyard had a librarian"
        assert store.tasks_to_learn_from() == []
        set_state(store, queued, "done")
        assert [task_id for task_id, _ in store.tasks_to_learn_from()] == [queued]
