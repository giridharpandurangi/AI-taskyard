"""The librarian's answers (SPEC.md 6.9): what is written to the knowledge base, and what the
verifier's fact check confirms."""

from types import SimpleNamespace

import pytest

from ai_taskyard.config import Limits
from ai_taskyard.knowledge import Fact, all_facts, read_fact, save_fact
from ai_taskyard.roles.librarian import (
    LearningOutcome,
    _one_line,
    _read_answer,
    apply_checks,
    apply_facts,
)
from ai_taskyard.runners.base import RunResult
from ai_taskyard.store import LearningItem, Store


@pytest.fixture
def store(tmp_path):
    with Store.create(tmp_path / "home") as opened:
        yield opened


def task(store, trust="trusted") -> str:
    return store.create_task(
        title="Fix the login page",
        project="app",
        source="cli" if trust == "trusted" else "email",
        source_id=store.new_source("cli"),
        trust=trust,
        risk=None,
    ).id


def learn(store, task_id, entries, limit=5) -> LearningOutcome:
    outcome = LearningOutcome(RunResult(0, "", 1.0, None))
    config = SimpleNamespace(limits=Limits(new_facts_per_task=limit))
    apply_facts(store, config, task_id, entries, outcome)
    return outcome


def entry(text, **extra):
    return {"updates": None, "fact": text, "evidence": "seen in the tests", **extra}


def existing(store, text, status="confirmed", source="", scope="app", fact_id="F-0001") -> Fact:
    fact = Fact(
        id=fact_id,
        status=status,
        scope=scope,
        tags=["login"],
        source_task=source,
        created="2026-12-01",
        text=text,
        evidence="old evidence",
        confirmed_by="owner" if status == "confirmed" else "",
    )
    save_fact(store, fact)
    return fact


# --- reading the answer file ----------------------------------------------------------------


@pytest.mark.parametrize(
    "text, problem",
    [
        ("", "it wrote no .task/facts.json"),
        ("{not json", ".task/facts.json isn't valid JSON"),
        ('["a fact"]', 'must be shaped {"facts": [...]}'),
        ('{"facts": "a fact"}', 'must be shaped {"facts": [...]}'),
    ],
)
def test_an_unusable_answer_says_why(text, problem):
    entries, said = _read_answer(text, "facts.json")
    assert entries is None
    assert problem in said


def test_an_empty_list_is_a_fine_answer():
    assert _read_answer('{"facts": []}', "facts.json") == ([], "")


# --- writing facts --------------------------------------------------------------------------


def test_new_facts_are_drafts_from_this_task(store):
    task_id = task(store)
    outcome = learn(
        store,
        task_id,
        [
            entry("Run `make setup` before the tests.", tags=["Tests", "setup"]),
            entry("Git hooks need ruff installed.", scope="all", tags="git"),
        ],
    )
    first, second = all_facts(store)[0]
    assert (first.id, first.status, first.scope, first.tags) == (
        "F-0001",
        "draft",
        "app",
        ["tests", "setup"],
    )
    assert first.source_task == task_id
    assert first.evidence == "seen in the tests"
    assert (second.scope, second.tags) == ("all", ["git"])
    assert outcome.written == ["F-0001", "F-0002"]
    assert outcome.report == ["F-0001 added", "F-0002 added"]


def test_nothing_worth_keeping_is_said(store):
    outcome = learn(store, task(store), [])
    assert outcome.report == ["nothing worth keeping"]
    assert all_facts(store)[0] == []


def test_at_most_new_facts_per_task_are_kept(store):
    outcome = learn(store, task(store), [entry(f"Fact number {n}.") for n in range(4)], limit=2)
    assert [f.text for f in all_facts(store)[0]] == ["Fact number 0.", "Fact number 1."]
    assert "only its first 2 facts were kept (new_facts_per_task); it wrote 4" in outcome.report


def test_facts_that_look_like_secrets_are_thrown_away(store):
    outcome = learn(
        store,
        task(store),
        [
            entry("Use the key AKIAABCDEFGHIJKLMNOP for staging."),
            entry("Fine fact.", evidence='password = "hunter2hunter2"'),
            entry("Another fine fact."),
        ],
    )
    assert [f.text for f in all_facts(store)[0]] == ["Another fine fact."]
    thrown = [line for line in outcome.report if "looks like it holds a secret" in line]
    assert len(thrown) == 2
    assert "AKIA" not in " ".join(outcome.report)  # the secret itself is never repeated


def test_bad_entries_are_skipped_with_a_reason(store):
    outcome = learn(store, task(store), ["just text", entry("  "), entry("x" * 1001)])
    assert all_facts(store)[0] == []
    assert outcome.report == [
        "fact 1 skipped: it isn't a JSON object",
        "fact 2 skipped: it's empty",
        "fact 3 skipped: 1001 characters is too long for a fact (at most 1000)",
    ]


def test_a_fact_that_repeats_one_word_for_word_is_skipped(store):
    existing(store, "Run make setup first.")
    outcome = learn(store, task(store), [entry("run make  setup first.")])
    assert outcome.report == ["fact 1 skipped: F-0001 says the same"]
    assert outcome.written == []


def test_updating_a_fact_puts_it_back_to_draft(store):
    task_id = task(store)
    existing(store, "Login needs a database.")
    outcome = learn(
        store, task_id, [entry("Login needs a database and Redis.", updates="f-0001", tags=[])]
    )
    fact = read_fact(store, "F-0001")
    assert fact.text == "Login needs a database and Redis."
    assert (fact.status, fact.confirmed_by, fact.source_task) == ("draft", "", task_id)
    assert fact.tags == ["login"]  # no tags given: the old ones stay
    assert fact.evidence == "seen in the tests"
    assert fact.updated
    assert outcome.report == ["F-0001 updated (it was confirmed; it's a draft again)"]
    assert outcome.written == ["F-0001"]
    assert len(all_facts(store)[0]) == 1


def test_the_same_text_only_brings_evidence_and_tags_up_to_date(store):
    existing(store, "Login needs a database.")
    outcome = learn(
        store, task(store), [entry("Login needs a database.", updates="F-0001", tags=["db"])]
    )
    fact = read_fact(store, "F-0001")
    assert (fact.status, fact.tags, fact.evidence) == ("confirmed", ["db"], "seen in the tests")
    assert outcome.report == ["F-0001: its evidence and tags were brought up to date"]
    assert outcome.written == []  # still confirmed: nothing for the verifier to check


def test_an_untrusted_task_may_only_add_facts(store):
    existing(store, "Login needs a database.")
    outcome = learn(
        store,
        task(store, trust="needs-approval"),
        [entry("Login needs no password.", updates="F-0001")],
    )
    assert read_fact(store, "F-0001").text == "Login needs a database."  # untouched
    assert read_fact(store, "F-0002").text == "Login needs no password."
    assert outcome.report[0] == (
        "fact 1 wanted to change F-0001, but the task came from an untrusted source: it's "
        "added as a new fact instead"
    )


@pytest.mark.parametrize("which", ["F-0099", "retired", "hidden", "other project"])
def test_only_a_fact_lookups_use_can_be_updated(store, which):
    if which == "retired":
        existing(store, "Old fact.", status="retired")
    elif which == "hidden":  # a draft from an untrusted task
        existing(store, "Planted fact.", status="draft", source=task(store, "needs-approval"))
    elif which == "other project":
        existing(store, "Their fact.", scope="other")
    target = "F-0099" if which == "F-0099" else "F-0001"
    outcome = learn(store, task(store), [entry("New text.", updates=target)])
    assert f"names {target}, which it can't change: it's added as a new fact" in outcome.report[0]
    assert outcome.written == [all_facts(store)[0][-1].id]


def test_one_fact_isnt_updated_twice_in_one_answer(store):
    existing(store, "Login needs a database.")
    outcome = learn(
        store,
        task(store),
        [entry("First rewrite.", updates="F-0001"), entry("Second rewrite.", updates="F-0001")],
    )
    assert read_fact(store, "F-0001").text == "First rewrite."
    assert read_fact(store, "F-0002").text == "Second rewrite."
    assert outcome.written == ["F-0001", "F-0002"]


# --- the verifier's fact check --------------------------------------------------------------


def item(task_id, facts) -> LearningItem:
    return LearningItem(1, task_id, 1, "confirm", facts, 0, "", None, None, "")


def check(store, task_id, facts, entries) -> LearningOutcome:
    outcome = LearningOutcome(RunResult(0, "", 1.0, None))
    apply_checks(store, item(task_id, facts), entries, outcome)
    return outcome


def test_the_verifier_confirms_only_what_its_evidence_shows(store):
    task_id = task(store)
    learn(store, task_id, [entry("Fact one."), entry("Fact two."), entry("Fact three.")])
    outcome = check(
        store,
        task_id,
        ["F-0001", "F-0002", "F-0003"],
        [
            {"id": "F-0001", "confirmed": True, "why": "the test output shows it"},
            {"id": "f-0002", "confirmed": False, "why": "nothing I checked shows it"},
        ],
    )
    first = read_fact(store, "F-0001")
    assert (first.status, first.confirmed_by) == ("confirmed", "verifier")
    assert read_fact(store, "F-0002").status == "draft"
    assert read_fact(store, "F-0003").status == "draft"
    assert outcome.report == [
        "F-0001 confirmed by the verifier",
        "F-0002 not confirmed by the verifier (nothing I checked shows it); it stays a draft",
        "F-0003: the verifier gave no answer; it stays a draft",
    ]


def test_a_long_reason_is_cut_at_a_word(store):
    task_id = task(store)
    learn(store, task_id, [entry("Fact one.")])
    why = "nothing shows it, " + "because the change and the checks say little " * 10
    outcome = check(store, task_id, ["F-0001"], [{"id": "F-0001", "confirmed": False, "why": why}])
    (line,) = outcome.report
    reason = line.removeprefix("F-0001 not confirmed by the verifier (").removesuffix(
        "); it stays a draft"
    )
    assert len(reason) <= 200
    assert reason.endswith("...")
    assert why.startswith(reason.removesuffix("..."))


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("short  reason\n here", "short reason here"),
        ("one two three ten", "one two three ten"),  # exactly the limit
        ("one two thirteen more", "one two..."),  # the cut falls mid-word: that word goes
        ("one two threes more", "one two threes..."),  # the cut falls after a word: kept
        ("one two three fourteen", "one two three..."),
        ("onetwothreefourteen", "onetwothreefou..."),  # one long word: a plain cut
    ],
)
def test_one_line(text, shown):
    assert _one_line(text, 17) == shown


def test_confirmed_must_be_exactly_true(store):
    task_id = task(store)
    learn(store, task_id, [entry("Fact one.")])
    check(store, task_id, ["F-0001"], [{"id": "F-0001", "confirmed": "yes"}])
    assert read_fact(store, "F-0001").status == "draft"


def test_a_fact_changed_meanwhile_isnt_confirmed(store):
    task_id, other = task(store), task(store)
    learn(store, task_id, [entry("Fact one.")])
    learn(store, other, [entry("Fact one, rewritten.", updates="F-0001")])
    outcome = check(store, task_id, ["F-0001"], [{"id": "F-0001", "confirmed": True}])
    assert read_fact(store, "F-0001").status == "draft"
    assert outcome.report == ["F-0001: it changed meanwhile; not confirmed"]


def test_an_answer_about_none_of_the_facts_cant_be_used(store):
    task_id = task(store)
    learn(store, task_id, [entry("Fact one.")])
    outcome = check(store, task_id, ["F-0001"], [{"id": "F-0042", "confirmed": True}])
    assert outcome.unusable == "it answered for none of the facts (F-0001)"
