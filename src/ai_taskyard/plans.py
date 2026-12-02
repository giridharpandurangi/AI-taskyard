"""The starter plan: until the orchestrator plans tasks (milestone M6), plain code writes a plan
straight from the task, so the worker and the checks can run.

It restates the task as the goal, keeps your "done when" items word for word, and gives the
worker general steps. It always passes the plan check.
"""

from __future__ import annotations

from ai_taskyard.checks import task_criteria
from ai_taskyard.models import Task

DEFAULT_CRITERIA = (
    "The change does what the task asks.",
    "No test fails that wasn't already failing before the change.",
)

STEPS = (
    "Read the task and the code it touches.",
    "Make the change, keeping it as small as the task allows.",
    "Add or update tests that show the change works, and run the project's tests.",
    "Commit the work to the task branch.",
    "Write the report: what changed, how you tested it, and anything left open.",
)


def starter_plan(task: Task, risk: str) -> str:
    goal = task.what.strip() or task.title.strip()
    criteria = task_criteria(task) or list(DEFAULT_CRITERIA)
    lines = [
        f"# Plan for {task.id}",
        "",
        "Made by AI Taskyard from the task itself (no orchestrator yet).",
        "",
        "## Goal",
        goal,
        "",
        "## Risk",
        risk,
        "",
        "## Done when",
        *(f"- {item}" for item in criteria),
        "",
        "## Steps",
        *(f"{number}. {step}" for number, step in enumerate(STEPS, 1)),
    ]
    return "\n".join(lines) + "\n"
