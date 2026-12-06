from datetime import datetime, timedelta, timezone

import pytest

from ai_taskyard.models import (
    FINAL_STATES,
    STATES,
    TRANSITIONS,
    Task,
    TaskFileError,
    can_move,
    split_front_matter,
    split_sections,
)

IST = timezone(timedelta(hours=5, minutes=30))


def make_task(**overrides) -> Task:
    fields = dict(
        id="T-0012",
        title="Add retries to the upload step",
        project="example-app",
        source="folder",
        source_id="S-0031",
        trust="trusted",
        risk="normal",
        priority="normal",
        created=datetime(2026, 12, 1, 10, 15, tzinfo=IST),
        what="The upload step fails on brief network errors. Retry up to 3 times with backoff.",
        done_when="- Upload retries up to 3 times on connection errors.\n"
        "- Existing tests pass, and a new test covers the retry.",
    )
    fields.update(overrides)
    return Task(**fields)


SPEC_EXAMPLE = """\
---
id: T-0012
title: Add retries to the upload step
project: example-app
source: folder
source_id: S-0031
trust: trusted
risk: normal
priority: normal
created: 2026-12-01T10:15:00+05:30
---
## What
The upload step fails on brief network errors. Retry up to 3 times with backoff.

## Done when
- Upload retries up to 3 times on connection errors.
- Existing tests pass, and a new test covers the retry.
"""


def test_renders_the_spec_example_exactly():
    assert make_task().to_markdown() == SPEC_EXAMPLE


def test_round_trip():
    task = make_task(title="Fix: the 'login' page", risk=None, what="", done_when="")
    assert Task.from_markdown(task.to_markdown()) == task


def test_headings_inside_the_text_are_kept():
    """A `## Steps` heading in the task's text isn't read back as a section of its own."""
    task = make_task(what="Fix login\n\n## Steps\n1. Open it", done_when="## Checks\n- It opens")
    again = Task.from_markdown(task.to_markdown())
    assert again.what == "Fix login\n\n### Steps\n1. Open it"
    assert again.done_when == "### Checks\n- It opens"


def test_unset_risk_is_written_as_empty():
    text = make_task(risk=None).to_markdown()
    assert "\nrisk:\n" in text
    assert Task.from_markdown(text).risk is None


def test_reads_spec_example():
    task = Task.from_markdown(SPEC_EXAMPLE)
    assert task.id == "T-0012"
    assert task.created == datetime(2026, 12, 1, 10, 15, tzinfo=IST)
    assert task.done_when.startswith("- Upload retries")


@pytest.mark.parametrize(
    "field, value",
    [("id", "12"), ("risk", "extreme"), ("priority", "urgent"), ("trust", "maybe"), ("title", " ")],
)
def test_rejects_bad_values(field, value):
    with pytest.raises(TaskFileError):
        make_task(**{field: value}).to_markdown()


def test_front_matter_missing_end():
    with pytest.raises(TaskFileError):
        split_front_matter("---\ntitle: x\n")


def test_front_matter_must_be_a_mapping():
    with pytest.raises(TaskFileError):
        split_front_matter("---\n- a\n- b\n---\nbody")


def test_no_front_matter():
    assert split_front_matter("just text\n") == ({}, "just text\n")


def test_front_matter_with_bom_and_crlf():
    meta, body = split_front_matter("﻿---\r\ntitle: x\r\n---\r\nbody\r\n")
    assert meta == {"title": "x"}
    assert body.strip() == "body"


def test_split_sections():
    sections = split_sections("intro\n## What\nthing\n## Done when\n- a\n")
    assert sections == {"": "intro", "what": "thing", "done when": "- a"}


def test_every_state_has_transitions_listed():
    assert set(TRANSITIONS) == set(STATES)
    for targets in TRANSITIONS.values():
        assert targets <= set(STATES)


@pytest.mark.parametrize(
    "from_state, to_state",
    [
        ("new", "queued"),
        ("new", "awaiting_approval"),
        ("awaiting_approval", "queued"),
        ("queued", "preflight"),
        ("preflight", "needs_you"),
        ("checking", "awaiting_signoff"),
        ("closing", "done"),
        ("needs_you", "queued"),
        ("needs_you", "failed"),
        ("failed", "queued"),
        ("working", "cancelled"),
    ],
)
def test_allowed_moves(from_state, to_state):
    assert can_move(from_state, to_state)


@pytest.mark.parametrize(
    "from_state, to_state",
    [
        ("new", "working"),
        ("queued", "done"),
        ("awaiting_approval", "preflight"),
        ("done", "queued"),
        ("cancelled", "queued"),
        ("done", "cancelled"),
        ("queued", "failed"),
        ("failed", "cancelled"),
    ],
)
def test_blocked_moves(from_state, to_state):
    assert not can_move(from_state, to_state)


def test_final_states_have_no_way_out_except_retry():
    for state in FINAL_STATES:
        assert TRANSITIONS[state] <= {"queued"}


def test_parent_is_kept_in_the_task_file():
    text = SPEC_EXAMPLE.replace("priority: normal", "priority: normal\nparent: T-0003")
    task = Task.from_markdown(text)
    assert task.parent == "T-0003"
    assert "parent: T-0003" in task.to_markdown()
    task.parent = "nope"
    with pytest.raises(TaskFileError, match="parent"):
        task.validate()
