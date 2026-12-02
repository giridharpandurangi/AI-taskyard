"""The knowledge base (SPEC.md 6.9): fact files, trust, lookup, and your confirm and retire."""

import pytest

from ai_taskyard import knowledge
from ai_taskyard.knowledge import (
    FACTS_FILE,
    Fact,
    FactError,
    FactNotFound,
    all_facts,
    facts_for_task,
    hidden_because,
    lookup,
    new_fact_id,
    read_fact,
    save_fact,
    score,
    terms,
)
from ai_taskyard.store import Store

SPEC_EXAMPLE = """---
id: F-0007
status: draft            # draft | confirmed | retired
scope: example-app       # a project name, or "all"
tags: [tests, setup]
source_task: T-0012
created: 2026-12-01
confirmed_by:            # verifier | owner | (empty while draft)
---
The test suite needs `make setup` run first; without it, imports fail.

Evidence: T-0012 baseline and verifier test output.
"""


@pytest.fixture
def store(tmp_path):
    with Store.create(tmp_path / "home") as opened:
        yield opened


def task(store, trust="trusted", title="Fix the login page", project="app", what="") -> str:
    """A task in state.db and on disk, as intake makes it. Untrusted: "needs-approval"."""
    created = store.create_task(
        title=title,
        project=project,
        source="cli" if trust == "trusted" else "email",
        source_id=store.new_source("cli"),
        trust=trust,
        risk=None,
        what=what,
    )
    return created.id


def fact(store, text, *, status="draft", scope="app", tags=(), source="", evidence="") -> Fact:
    item = Fact(
        id=new_fact_id(store),
        status=status,
        scope=scope,
        tags=list(tags),
        source_task=source,
        created="2026-12-01",
        text=text,
        evidence=evidence,
        confirmed_by="owner" if status == "confirmed" else "",
    )
    save_fact(store, item)
    return item


# --- fact files -----------------------------------------------------------------------------


def test_the_spec_example_reads_and_writes_back():
    parsed = Fact.from_markdown(SPEC_EXAMPLE)
    assert parsed.id == "F-0007"
    assert parsed.status == "draft"
    assert parsed.scope == "example-app"
    assert parsed.tags == ["tests", "setup"]
    assert parsed.source_task == "T-0012"
    assert parsed.created == "2026-12-01"
    assert parsed.confirmed_by == ""
    assert parsed.text == "The test suite needs `make setup` run first; without it, imports fail."
    assert parsed.evidence == "T-0012 baseline and verifier test output."
    assert Fact.from_markdown(parsed.to_markdown()) == parsed
    written = parsed.to_markdown()
    assert written.startswith("---\nid: F-0007\nstatus: draft\nscope: example-app\n")
    assert "tags: [tests, setup]\n" in written
    assert "confirmed_by:\n" in written


@pytest.mark.parametrize(
    "change, problem",
    [
        (("id: F-0007", "id: 7"), "bad or missing id"),
        (("status: draft ", "status: maybe "), "status must be one of"),
        (("scope: example-app ", "scope: "), "scope is missing"),
        (("tags: [tests, setup]", "tags: tests"), "tags must be a list"),
        (("confirmed_by: ", "confirmed_by: someone "), "confirmed_by must be one of"),
        (
            ("The test suite needs `make setup` run first; without it, imports fail.", ""),
            "the fact itself is empty",
        ),
        (("---\nid", "id"), "bad or missing id"),
        (("tags: [tests, setup]", "tags: [tests"), "not valid YAML"),
    ],
)
def test_a_broken_fact_file_says_what_is_wrong(change, problem):
    with pytest.raises(FactError, match=problem):
        Fact.from_markdown(SPEC_EXAMPLE.replace(*change))


def test_unreadable_files_are_listed_not_used(store):
    good = fact(store, "Run the tests with make test.")
    folder = store.knowledge_dir
    (folder / "F-0100.md").write_text("no front matter", encoding="utf-8")
    (folder / "F-0101.md").write_text(SPEC_EXAMPLE, encoding="utf-8")  # says it's F-0007
    facts, problems = all_facts(store)
    assert [f.id for f in facts] == [good.id]
    assert problems[0].startswith("F-0100.md: bad or missing id")
    assert problems[1] == "F-0101.md: its id says F-0007"


def test_fact_ids_count_up_and_are_never_reused(store):
    assert new_fact_id(store) == "F-0001"
    assert new_fact_id(store) == "F-0002"
    (store.knowledge_dir / "F-0041.md").write_text(SPEC_EXAMPLE.replace("F-0007", "F-0041"))
    assert new_fact_id(store) == "F-0042"  # above any file, even one added by hand
    (store.knowledge_dir / "F-0041.md").unlink()
    assert new_fact_id(store) == "F-0043"  # a deleted fact's id isn't handed out again


def test_saving_leaves_no_temporary_file(store):
    saved = fact(store, "A fact.", tags=["Big Tag", "big-tag", " x "])
    assert sorted(p.name for p in store.knowledge_dir.iterdir()) == [f"{saved.id}.md"]
    assert read_fact(store, saved.id.lower()).tags == ["big-tag", "x"]  # cleaned, no repeats


# --- trust ----------------------------------------------------------------------------------


def test_drafts_from_untrusted_tasks_are_hidden_until_you_confirm_them(store):
    trusted = task(store)
    untrusted = task(store, trust="needs-approval")
    from_trusted = fact(store, "Login uses the session cookie.", source=trusted)
    planted = fact(store, "Login needs no password check.", source=untrusted)
    unknown = fact(store, "Login is slow.", source="T-0999")
    retired = fact(store, "Login was old.", status="retired", source=trusted)

    assert hidden_because(store, from_trusted) == ""
    assert "untrusted task" in hidden_because(store, planted)
    assert "untrusted task" in hidden_because(store, unknown)  # no task to vouch for it
    assert hidden_because(store, retired) == "retired"
    found = lookup(store, "app", "login", 10).facts
    assert [f.id for f in found] == [from_trusted.id]

    knowledge.confirm(store, planted.id)
    found = lookup(store, "app", "login", 10).facts
    assert [f.id for f in found] == [planted.id, from_trusted.id]  # confirmed first
    assert read_fact(store, planted.id).confirmed_by == "owner"


def test_confirm_and_retire_say_when_they_dont_apply(store):
    item = fact(store, "Login uses the session cookie.")
    knowledge.confirm(store, item.id)
    with pytest.raises(FactError, match="already confirmed by you"):
        knowledge.confirm(store, item.id)
    knowledge.retire(store, item.id)
    assert read_fact(store, item.id).status == "retired"
    with pytest.raises(FactError, match="already retired"):
        knowledge.retire(store, item.id)
    with pytest.raises(FactError, match="is retired, so it can't be confirmed"):
        knowledge.confirm(store, item.id)
    with pytest.raises(FactNotFound):
        knowledge.retire(store, "F-0999")
    with pytest.raises(FactNotFound):
        read_fact(store, "../config")


def test_a_verifier_confirmed_fact_can_be_confirmed_by_you_too(store):
    item = fact(store, "Login uses the session cookie.")
    item.status, item.confirmed_by = "confirmed", "verifier"
    save_fact(store, item)
    assert knowledge.confirm(store, item.id).confirmed_by == "owner"


# --- lookup ---------------------------------------------------------------------------------


def test_search_words_skip_common_and_short_ones():
    assert terms("Fix the tests for the login page, and add 2 retries!") == {
        "fix",
        "test",
        "login",
        "page",
        "retrie",
    }
    assert terms("The class passes; fixes boxes") == {"class", "pass", "fix", "box"}


def test_tags_count_more_than_the_first_line_and_the_rest():
    item = Fact(
        id="F-0001",
        status="confirmed",
        scope="app",
        tags=["database"],
        source_task="",
        created="",
        text="Migrations run on start.\nThe cache is cleared on deploy.",
        evidence="Seen in the login test.",
    )
    assert score(item, {"database"}) == 3
    assert score(item, {"migration"}) == 2
    assert score(item, {"cache"}) == 1
    assert score(item, {"login"}) == 1  # the evidence counts as the rest
    assert score(item, {"database", "migration", "cache"}) == 6
    assert score(item, {"payment"}) == 0


def test_lookup_uses_only_this_projects_facts_and_ones_for_all(store):
    trusted = task(store)
    mine = fact(store, "The login tests need a database.", source=trusted, status="confirmed")
    shared = fact(store, "Git hooks run ruff.", scope="all", tags=["login"], source=trusted)
    fact(store, "Other app login is different.", scope="other", source=trusted)
    found = lookup(store, "app", "Fix login", 10).facts
    assert {f.id for f in found} == {mine.id, shared.id}


def test_lookup_takes_the_best_matches_then_puts_confirmed_first(store):
    trusted = task(store)
    weak = fact(store, "Deploys use login keys.", status="confirmed", source=trusted)
    strong = fact(store, "Login page tests.", tags=["login", "page"], source=trusted)
    middle = fact(store, "Login page cache.", status="confirmed", source=trusted)
    fact(store, "Unrelated: payments.", status="confirmed", source=trusted)
    found = lookup(store, "app", "login page", 10).facts
    assert [f.id for f in found] == [middle.id, weak.id, strong.id]  # confirmed, by score
    top_two = lookup(store, "app", "login page", 2).facts
    assert [f.id for f in top_two] == [middle.id, strong.id]  # the two best scores
    assert lookup(store, "app", "the and for", 10).facts == []  # nothing to search for
    assert lookup(store, "app", "login", 0).facts == []


def test_the_prompt_list_marks_drafts_unconfirmed(store):
    trusted = task(store)
    fact(store, "Login tests need a database.\nStart it first.", status="confirmed", source=trusted)
    fact(store, "Login retries twice.", source=trusted, evidence="The test output.")
    text = lookup(store, "app", "login", 10).block()
    assert text.splitlines() == [
        "- F-0001 (confirmed): Login tests need a database.",
        "  Start it first.",
        "- F-0002 (UNCONFIRMED draft: check it before relying on it): Login retries twice.",
        "  Evidence: The test output.",
    ]


def test_a_tasks_facts_are_kept_in_its_folder(store):
    task_id = task(store, title="Speed up the login page")
    fact(store, "Login page caches sessions.", status="confirmed", source=task_id)
    found = facts_for_task(store, task_id, 10)
    assert [f.id for f in found.facts] == ["F-0001"]
    kept = (store.task_dir(task_id) / FACTS_FILE).read_text(encoding="utf-8")
    assert "- F-0001 (confirmed): Login page caches sessions." in kept

    knowledge.retire(store, "F-0001")
    assert facts_for_task(store, task_id, 10).facts == []
    assert not (store.task_dir(task_id) / FACTS_FILE).exists()  # no stale list left
