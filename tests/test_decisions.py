"""The decision queue: batching, merging and ordering (SPEC.md 6.4 and 10)."""

from datetime import timedelta

import pytest

from ai_taskyard import decisions
from ai_taskyard.decisions import (
    CHECKIN,
    FAILURE,
    MODE_FAILURE,
    MODE_PLAN,
    MODE_QUESTION,
    MODE_RUNNING,
    PLAN,
    PLAN_FIX,
    QUESTION,
    STALLED,
    next_batch,
    overdue,
    waiting_groups,
)
from ai_taskyard.store import Store, now


@pytest.fixture
def store(tmp_path):
    with Store.create(tmp_path / "home") as s:
        yield s


def add(store, project="app", title="A task") -> str:
    source_id = store.new_source("cli")
    task = store.create_task(
        title=title, project=project, source="cli", source_id=source_id, trust="trusted", risk=None
    )
    return task.id


def backdate(store, seq, minutes):
    """Make an item look as if it was queued `minutes` ago."""
    stamp = (now() - timedelta(minutes=minutes)).isoformat()
    store._db.execute("UPDATE decisions SET created = ? WHERE seq = ?", (stamp, seq))


def order(store) -> list[str]:
    return [group.task_id for group in waiting_groups(store)]


def test_questions_and_failures_go_before_check_ins_and_check_ins_before_plans(store):
    planned, checked, asked, failed = (add(store) for _ in range(4))
    for seq, minutes in (
        (store.add_decision(planned, PLAN, ""), 40),
        (store.add_decision(checked, CHECKIN, ""), 30),
        (store.add_decision(asked, QUESTION, "Which file?"), 10),
        (store.add_decision(failed, FAILURE, "tests failed"), 20),
    ):
        backdate(store, seq, minutes)
    assert order(store) == [failed, asked, checked, planned]  # oldest first within a rank


def test_items_for_the_same_task_are_merged(store):
    task = add(store)
    other = add(store)
    store.add_decision(task, STALLED, "no output for 10 minutes")
    store.add_decision(other, PLAN, "")
    store.add_decision(task, CHECKIN, "ran 30 minutes")
    groups = waiting_groups(store)
    assert [g.task_id for g in groups] == [task, other]
    merged = groups[0]
    assert merged.kinds == [STALLED, CHECKIN]
    assert merged.mode == MODE_RUNNING
    assert merged.details() == ["no output for 10 minutes", "ran 30 minutes"]


def test_a_merged_item_waits_from_its_oldest_part(store):
    task = add(store)
    old = store.add_decision(task, CHECKIN, "")
    backdate(store, old, 70)
    store.add_decision(task, STALLED, "")
    assert [g.task_id for g in overdue(waiting_groups(store), now(), 60)] == [task]


def test_a_batch_takes_up_to_the_limit_from_one_project(store):
    ids = [add(store, project="app") for _ in range(4)]
    elsewhere = add(store, project="other")
    for task in ids[:2]:
        store.add_decision(task, PLAN, "")
    store.add_decision(elsewhere, PLAN, "")
    for task in ids[2:]:
        store.add_decision(task, PLAN, "")
    groups = waiting_groups(store)
    assert [g.task_id for g in next_batch(groups, 3)] == ids[:3]
    assert [g.task_id for g in next_batch(groups, 5)] == ids  # the other project waits
    assert next_batch([], 5) == []


def test_the_first_in_line_sets_the_batchs_project(store):
    app = add(store, project="app")
    other = add(store, project="other")
    store.add_decision(app, PLAN, "")
    store.add_decision(other, QUESTION, "Which file?")  # goes first, so its project leads
    assert [g.task_id for g in next_batch(waiting_groups(store), 5)] == [other]


def test_taken_items_leave_the_queue_until_released(store):
    task = add(store)
    seq = store.add_decision(task, PLAN, "")
    call = store.take_decisions([seq])
    assert call == 1
    assert waiting_groups(store) == []
    assert [item.seq for item in decisions.pending(store, task)] == [seq]
    assert store.release_decision(seq, unusable=True) == 1
    assert order(store) == [task]
    assert store.take_decisions([seq]) == 2


def test_finished_items_are_counted_since_your_last_retry(store):
    task = add(store)
    for _ in range(2):
        seq = store.add_decision(task, QUESTION, "Which file?")
        store.take_decisions([seq])
        store.finish_decision(seq, "done", "answer: use app.py")
    assert store.decided(task, QUESTION) == 2
    assert store.decided(task, QUESTION, "answer") == 2
    assert store.decided(task, QUESTION, "ask_you") == 0
    store.reset_retries(task)
    assert store.decided(task, QUESTION) == 0
    assert decisions.pending(store, task) == []


def test_modes(store):
    task = add(store)
    cases = [
        ([PLAN], MODE_PLAN),
        ([PLAN_FIX], MODE_PLAN),
        ([QUESTION], MODE_QUESTION),
        ([FAILURE], MODE_FAILURE),
        ([CHECKIN], MODE_RUNNING),
        ([STALLED, CHECKIN], MODE_RUNNING),
        ([CHECKIN, FAILURE], MODE_FAILURE),  # the loop avoids this; a failure would win
    ]
    for kinds, mode in cases:
        for item in store.decisions("waiting", task):
            store.finish_decision(item.seq, "dropped", "test")
        for kind in kinds:
            store.add_decision(task, kind, "")
        assert waiting_groups(store)[0].mode == mode, kinds


def test_drop_removes_only_the_kinds_named(store):
    task = add(store)
    store.add_decision(task, CHECKIN, "")
    store.add_decision(task, STALLED, "")
    store.add_decision(task, QUESTION, "Which file?")
    assert decisions.drop(store, task, decisions.WHILE_RUNNING, "the worker finished") == 2
    assert [g.kinds for g in waiting_groups(store)] == [[QUESTION]]
    dropped = store.decisions("dropped", task)
    assert {item.outcome for item in dropped} == {"the worker finished"}


def test_a_task_from_an_untrusted_source_shares_a_call_only_with_its_own_source(store):
    """Security audit F-09: an approved email task shared the orchestrator's call, and so its
    context, with your trusted tasks."""
    mine = add(store)
    email_source = store.new_source("email")
    emailed = store.create_task(
        title="From an email",
        project="app",
        source="email",
        source_id=email_source,
        trust="needs-approval",
        risk=None,
    ).id
    split_from_it = store.create_task(
        title="Its child task",
        project="app",
        source="email",
        source_id=email_source,
        trust="needs-approval",
        risk=None,
    ).id
    other_email = store.create_task(
        title="Another email",
        project="app",
        source="email",
        source_id=store.new_source("email"),
        trust="needs-approval",
        risk=None,
    ).id
    also_mine = add(store)
    for task in (mine, emailed, split_from_it, other_email, also_mine):
        store.add_decision(task, PLAN, "")
    groups = waiting_groups(store)
    assert [g.task_id for g in next_batch(groups, 5)] == [mine, also_mine]
    rest = [g for g in groups if g.task_id not in (mine, also_mine)]
    assert [g.task_id for g in next_batch(rest, 5)] == [emailed, split_from_it]
    assert [g.task_id for g in next_batch(rest[2:], 5)] == [other_email]
