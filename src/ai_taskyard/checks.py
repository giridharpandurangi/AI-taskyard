"""Checks done in plain code. For now the plan check (SPEC.md 6.3); the evidence and close
checks come with M4.

The plan check runs before every worker start. It confirms `plan.md` has a goal, at least one
"done when" item and steps, and that it kept every "done when" item from the task: the
orchestrator may add criteria but never remove yours (SPEC.md 6.4).

The plan's sections, as the orchestrator writes them:

    ## Goal          the task restated
    ## Risk          low | normal | high
    ## Done when     - one item per acceptance criterion
    ## Steps         1. one item per step
    ## Facts         relevant knowledge-base facts (optional)
    ## Risks         what could go wrong (optional)
    ## Child tasks   (optional)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ai_taskyard.models import Task, split_front_matter, split_sections

# Heading names accepted for each required section (lower case).
GOAL_HEADINGS = ("goal",)
DONE_WHEN_HEADINGS = ("done when", "acceptance criteria")
STEPS_HEADINGS = ("steps",)

_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.*\S)\s*$")


@dataclass
class Plan:
    goal: str
    done_when: list[str]
    steps: list[str]
    sections: dict[str, str] = field(default_factory=dict)


@dataclass
class PlanCheck:
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def parse_plan(text: str) -> Plan:
    _, body = split_front_matter(text)
    sections = split_sections(body)
    return Plan(
        goal=_section(sections, GOAL_HEADINGS),
        done_when=list_items(_section(sections, DONE_WHEN_HEADINGS)),
        steps=list_items(_section(sections, STEPS_HEADINGS)),
        sections=sections,
    )


def check_plan(text: str, task: Task) -> PlanCheck:
    """What, if anything, is missing from a plan. An empty list of problems means it's complete."""
    result = PlanCheck()
    if not text.strip():
        result.problems.append("plan.md is empty")
        return result
    plan = parse_plan(text)
    if not plan.goal:
        result.problems.append("it has no goal (a `## Goal` section)")
    if not plan.done_when:
        result.problems.append(
            "it has no acceptance criteria (a `## Done when` section with at least one `- item`)"
        )
    if not plan.steps:
        result.problems.append("it has no steps (a `## Steps` section with at least one item)")
    kept = [_normal(item) for item in plan.done_when]
    for item in task_criteria(task):
        if not any(_normal(item) in plan_item for plan_item in kept):
            result.problems.append(f"it leaves out your 'done when' item: {item}")
    return result


def task_criteria(task: Task) -> list[str]:
    """The task's own "done when" items: its list items, or its paragraphs if it has no list."""
    items = list_items(task.done_when)
    if items:
        return items
    paragraphs = re.split(r"\n\s*\n", task.done_when.strip())
    return [" ".join(p.split()) for p in paragraphs if p.strip()]


def list_items(text: str) -> list[str]:
    """The items of the Markdown lists in `text`. Wrapped lines join their item."""
    items: list[str] = []
    in_item = False
    for line in text.splitlines():
        match = _ITEM.match(line)
        if match:
            items.append(match.group(1))
            in_item = True
        elif not line.strip() or line.lstrip().startswith("#"):
            in_item = False
        elif in_item:
            items[-1] += " " + line.strip()
    return [item.strip() for item in items if item.strip()]


def _section(sections: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        if sections.get(name):
            return sections[name]
    return ""


def _normal(text: str) -> str:
    """Compare criteria loosely: case, spacing, backticks and end punctuation don't matter."""
    return " ".join(text.replace("`", "").casefold().split()).rstrip(".;:,!")
