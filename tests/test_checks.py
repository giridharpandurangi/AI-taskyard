from datetime import datetime

import pytest

from ai_taskyard.checks import check_plan, list_items, parse_plan, task_criteria
from ai_taskyard.models import Task

GOOD_PLAN = """\
# Plan for T-0001

## Goal
Make the upload step retry brief network errors.

## Risk
normal

## Done when
- Upload retries up to 3 times on connection errors.
- Existing tests pass, and a new test covers the retry.
- The retry delay doubles each time.

## Steps
1. Wrap the upload call in a retry loop with backoff.
2. Add a test that fakes two connection errors.

## Risks
- Retrying a non-idempotent upload could send it twice.
"""


def task(done_when: str = "") -> Task:
    return Task(
        id="T-0001",
        title="Add retries to the upload step",
        project="app",
        source="cli",
        source_id="S-0001",
        trust="trusted",
        risk=None,
        priority="normal",
        created=datetime(2026, 12, 2, 10, 0).astimezone(),
        what="The upload step fails on brief network errors.",
        done_when=done_when,
    )


YOUR_CRITERIA = (
    "- Upload retries up to 3 times on connection errors.\n"
    "- Existing tests pass, and a new test covers the retry.\n"
)


def test_complete_plan_passes():
    result = check_plan(GOOD_PLAN, task(YOUR_CRITERIA))
    assert result.ok, result.problems


def test_parse_plan():
    plan = parse_plan(GOOD_PLAN)
    assert plan.goal == "Make the upload step retry brief network errors."
    assert len(plan.done_when) == 3
    assert plan.steps[1] == "Add a test that fakes two connection errors."
    assert plan.sections["risk"] == "normal"


@pytest.mark.parametrize(
    "remove, problem",
    [
        ("## Goal\nMake the upload step retry brief network errors.\n", "no goal"),
        (
            "## Steps\n1. Wrap the upload call in a retry loop with backoff.\n"
            "2. Add a test that fakes two connection errors.\n",
            "no steps",
        ),
    ],
)
def test_missing_section(remove, problem):
    plan = GOOD_PLAN.replace(remove, "")
    assert plan != GOOD_PLAN
    result = check_plan(plan, task())
    assert not result.ok
    assert any(problem in p for p in result.problems)


def test_done_when_needs_a_list_item():
    plan = GOOD_PLAN.split("## Done when")[0] + "## Done when\nIt works.\n\n## Steps\n1. Do it.\n"
    result = check_plan(plan, task())
    assert result.problems == [
        "it has no acceptance criteria (a `## Done when` section with at least one `- item`)"
    ]


def test_empty_plan():
    assert check_plan("  \n", task()).problems == ["plan.md is empty"]


def test_dropping_your_criterion_fails():
    plan = GOOD_PLAN.replace("- Existing tests pass, and a new test covers the retry.\n", "")
    result = check_plan(plan, task(YOUR_CRITERIA))
    assert result.problems == [
        "it leaves out your 'done when' item: Existing tests pass, and a new test covers the retry."
    ]


def test_criteria_match_loosely_and_may_be_extended():
    plan = GOOD_PLAN.replace(
        "- Upload retries up to 3 times on connection errors.",
        "- [ ] upload  retries up to 3 times on connection errors (in `upload.py`)",
    )
    assert check_plan(plan, task(YOUR_CRITERIA)).ok


def test_acceptance_criteria_heading_is_accepted():
    plan = GOOD_PLAN.replace("## Done when", "## Acceptance criteria")
    assert check_plan(plan, task(YOUR_CRITERIA)).ok


def test_task_criteria_written_as_paragraphs():
    done_when = "Upload retries up to 3 times\non connection errors.\n\nThe retry delay doubles."
    assert task_criteria(task(done_when)) == [
        "Upload retries up to 3 times on connection errors.",
        "The retry delay doubles.",
    ]
    assert check_plan(GOOD_PLAN, task(done_when)).ok  # "doubles each time" keeps "doubles"


def test_list_items():
    text = "- one\n  wrapped\n* two\n3) three\n\nnot an item\n+ [x] four\n"
    assert list_items(text) == ["one wrapped", "two", "three", "four"]
