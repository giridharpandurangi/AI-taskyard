"""A fake orchestrator for tests: reads the items in its prompt and writes a decision for each,
as a real AI tool would."""

import re
from collections.abc import Callable

from ai_taskyard.runners.base import RunRequest
from ai_taskyard.runners.fake import FakeReply

ITEM = re.compile(r"^Write `\.task/decisions/(T-\d+)\.md` with one of: (.*)\.$", re.MULTILINE)

# What a plan checks when the owner gave no "done when" (the old starter plan's defaults).
DEFAULT_CRITERIA = (
    "The change does what the task asks.",
    "No test fails that wasn't already failing before the change.",
)

# Return (choice, text) to decide, None for the default answer, or SKIP to write nothing.
SKIP = ("", "")
Chooser = Callable[[str, list[str], str], tuple[str, str] | None]


def items_in(prompt: str) -> list[tuple[str, list[str]]]:
    """The (task id, choices) of every item in an orchestrator prompt."""
    return [
        (match.group(1), [choice.strip(" `") for choice in match.group(2).split(",")])
        for match in ITEM.finditer(prompt)
    ]


def criteria_for(task_id: str, prompt: str) -> list[str]:
    """The owner's "done when" items for a task, from its TASK block in the prompt."""
    block = prompt.split(f"----- BEGIN TASK {task_id} -----", 1)[1]
    block = block.split(f"----- END TASK {task_id} -----", 1)[0]
    if "Done when (the owner's" not in block:
        return []
    listed = block.split("Done when (the owner's", 1)[1].splitlines()[1:]
    return [line[2:].strip() for line in listed if line.startswith("- ")]


def plan_text(
    task_id: str, prompt: str, risk: str = "normal", extra: str = "", criteria=None
) -> str:
    items = criteria if criteria is not None else criteria_for(task_id, prompt)
    items = items or list(DEFAULT_CRITERIA)
    lines = [
        "## Goal",
        f"Do {task_id}.",
        "",
        "## Risk",
        risk,
        "",
        "## Done when",
        *(f"- {item}" for item in items),
        "",
        "## Steps",
        "1. Make the change.",
        "2. Test it.",
        "",
        "## Risks",
        "- Breaking something else.",
    ]
    return "\n".join(lines) + "\n" + extra


def default_answer(task_id: str, choices: list[str], prompt: str) -> tuple[str, str]:
    if "plan" in choices:
        return "plan", plan_text(task_id, prompt)
    if "answer" in choices:
        return "answer", "Use your best judgement: hello.txt."
    if "retry" in choices:
        return "retry", "Read what failed and fix exactly that."
    return "continue", ""


def decide(choose: Chooser | None = None, output: str = "decided") -> FakeReply:
    """A FakeReply that writes a decision file for every item in its prompt."""

    def act(request: RunRequest) -> None:
        folder = request.workdir / ".task" / "decisions"
        folder.mkdir(parents=True, exist_ok=True)
        for task_id, choices in items_in(request.prompt):
            answer = choose(task_id, choices, request.prompt) if choose else None
            if answer == SKIP:
                continue
            choice, text = answer or default_answer(task_id, choices, request.prompt)
            (folder / f"{task_id}.md").write_text(
                f"---\ndecision: {choice}\n---\n{text}\n", encoding="utf-8"
            )

    return FakeReply(output=output, action=act)


def always(choice: str, text: str = "", only: str | None = None) -> Chooser:
    """Choose `choice` whenever it's one of the item's choices (for task `only`, if given)."""

    def choose(task_id: str, choices: list[str], prompt: str) -> tuple[str, str] | None:
        if choice in choices and (only is None or task_id == only):
            return choice, text
        return None

    return choose
