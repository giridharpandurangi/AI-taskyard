"""The orchestrator: the lead agent that plans tasks and makes judgement calls (SPEC.md 6.4).

It's called only when a decision is needed, through the decision queue (decisions.py): to plan
a task, answer a worker's questions, decide what to do after a work failure, or check in on a
long-running worker. One call takes a batch of tasks from one project. It works in a throwaway
copy of the project's base branch, so it can read the code, and writes one decision file per
task to `.task/decisions/T-0012.md`:

    ---
    decision: retry
    ---
    The text: a plan, answers, guidance, questions or a summary.

Anything it changes in its copy is thrown away.
"""

from __future__ import annotations

import contextlib
import dataclasses
from dataclasses import dataclass
from pathlib import Path

from ai_taskyard.checks import task_criteria
from ai_taskyard.config import Config, Project
from ai_taskyard.decisions import (
    CHOICES,
    MODE_FAILURE,
    MODE_PLAN,
    MODE_QUESTION,
    MODE_RUNNING,
    PLAN_FIX,
    Group,
)
from ai_taskyard.failures import NOT_AN_ATTEMPT
from ai_taskyard.models import TaskFileError, split_front_matter
from ai_taskyard.prompts import render
from ai_taskyard.redact import printable, redact
from ai_taskyard.roles import ActiveRun, describe_failure, quoted, read_task, write_log
from ai_taskyard.runners import RunnerConfigError, RunnerSetup
from ai_taskyard.runners.base import FailureKind, RunRequest, RunResult
from ai_taskyard.store import Store, now
from ai_taskyard.worktrees import (
    TASK_FOLDER,
    WorktreeError,
    add_detached,
    branch_commit,
    diff_text,
    prepare_task_folder,
    remove,
    worktree_diff,
)

DECISIONS_FOLDER = "decisions"
DIFF_LIMIT = 20_000  # characters of each task's diff in the prompt
TEXT_LIMIT = 8_000  # characters of each other file (the end is kept: the latest part)


@dataclass
class Decision:
    choice: str  # one of decisions.CHOICES for the item's mode
    text: str


@dataclass
class OrchestratorCall:
    """An orchestrator run in progress, deciding a batch of items."""

    number: int
    run: ActiveRun  # its task_id is empty: the call is for several tasks
    groups: list[Group]
    project: Project


@dataclass
class CallOutcome:
    result: RunResult
    decisions: dict[str, Decision]  # task -> what was decided
    problems: dict[str, str]  # task -> why there's no usable decision for it
    problem: str = ""  # why the run itself failed, if it did

    @property
    def failure_kind(self) -> str | None:
        return self.result.failure_kind


def call_path(store: Store, number: int) -> Path:
    return store.workspace / "worktrees" / f"orchestrator-{number}"


def start_orchestrator(
    store: Store, config: Config, setup: RunnerSetup, groups: list[Group], number: int
) -> OrchestratorCall:
    """Start one orchestrator call on a batch, in a fresh copy of the project's base branch."""
    project = config.projects[groups[0].project]
    commit = branch_commit(project.path, project.base_branch)
    if commit is None:
        raise WorktreeError(f"base branch {project.base_branch!r} not found")
    runner = setup.runner_for("orchestrator")
    path = call_path(store, number)
    if path.exists():  # left over from an interrupted run
        remove(project.path, path)
    add_detached(project.path, path, commit)
    (prepare_task_folder(path) / DECISIONS_FOLDER).mkdir(exist_ok=True)
    prompt = build_prompt(store, config, setup, project, groups, path, commit)
    request = RunRequest(
        role="orchestrator",
        prompt=prompt,
        workdir=path,
        timeout_s=int(config.limits.worker_run_minutes * 60),
    )
    started = now()
    handle = runner.start(request)
    run = ActiveRun("", "orchestrator", runner.name, handle, started, path)
    return OrchestratorCall(number, run, groups, project)


def finish_orchestrator(store: Store, call: OrchestratorCall) -> CallOutcome:
    """Record the run, read its decisions, and remove its copy of the code."""
    run = call.run
    result = run.handle.result()
    if run.stop_reason and result.failure_kind == FailureKind.STOPPED:
        result = dataclasses.replace(result, failure_kind=run.stop_reason)
    store.record_run(
        task_id=None,  # one run for several tasks: counted once in the daily usage
        role="orchestrator",
        runner=run.runner_name,
        started=run.started,
        duration_s=round(result.duration_s, 1),
        exit_code=result.exit_code,
        failure_kind=result.failure_kind,
        cost=result.cost,
    )
    tasks = [group.task_id for group in call.groups]
    extra = [f"call: {call.number}", f"tasks: {', '.join(tasks)}"]
    for task_id in tasks:
        write_log(
            store,
            task_id,
            "orchestrator",
            run.runner_name,
            run.started,
            result,
            run.stop_detail,
            extra,
        )
    outcome = CallOutcome(result, {}, {})
    if not result.ok:
        outcome.problem = describe_failure(result, run.stop_detail)
    else:
        folder = run.workdir / TASK_FOLDER / DECISIONS_FOLDER
        for group in call.groups:
            path = folder / f"{group.task_id}.md"
            text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
            decision, problem = read_decision(text, group.mode)
            if decision is None:
                outcome.problems[group.task_id] = problem
            else:
                outcome.decisions[group.task_id] = decision
    with contextlib.suppress(WorktreeError):
        remove(call.project.path, run.workdir)
    return outcome


def read_decision(text: str, mode: str) -> tuple[Decision | None, str]:
    """Read one decision file. Returns (decision, "") or (None, what's wrong with it)."""
    if not text.strip():
        return None, "the orchestrator wrote no decision for it"
    try:
        meta, body = split_front_matter(text)
    except TaskFileError as exc:
        return None, f"its decision file can't be read ({exc})"
    choices = CHOICES[mode]
    choice = str(meta.get("decision", "")).strip().lower().replace("-", "_").replace(" ", "_")
    if choice not in choices:
        allowed = ", ".join(choices)
        return None, f'its decision file needs "decision:" set to one of: {allowed}'
    body = printable(redact(body)).strip()
    if not body and choice != "continue":
        return None, f"its decision says {choice} but gives no text"
    return Decision(choice, body), ""


# --- the prompt ---------------------------------------------------------------------------------

PLAN_FORMAT = """
## The plan format

A plan is Markdown with these sections, in this order:

```
## Goal
The task restated in a sentence or two.

## Risk
low, normal or high

## Done when
- One acceptance criterion per item, each one something a checker can confirm.

## Steps
1. One step per item.

## Risks
What could go wrong, and how to avoid it.

## Child tasks
### Title of the first child task
What it does.

Done when:
- ...
```

- **Done when:** keep every "done when" item the task gives, word for word. You may add items,
  never remove or reword the owner's.
- **Risk:** low for small, safe changes; normal for most work; high for changes that could
  break production, security or data. A low-risk plan is short: the goal, "done when" items and
  a few steps. A high-risk plan must have the Risks section, and the owner signs the work off
  before it's done. Each item says whether you may set the level or only raise it.
- **Child tasks:** leave this section out unless the task is too big for one worker run (most
  aren't). Child tasks run one after another, each building on the work before it, and each is
  checked on its own. Give each a `### Title`, what to do, then a "Done when:" line and its list.
"""


def build_prompt(
    store: Store,
    config: Config,
    setup: RunnerSetup,
    project: Project,
    groups: list[Group],
    workdir: Path,
    commit: str,
) -> str:
    sections = [
        _item(store, config, setup, project, number, group)
        for number, group in enumerate(groups, 1)
    ]
    wants_plan = any(group.mode in (MODE_PLAN, MODE_FAILURE) for group in groups)
    return render(
        "orchestrator",
        count=str(len(groups)),
        project=project.name,
        workdir=str(workdir),
        base_branch=project.base_branch,
        commit=commit[:12],
        plan_format=PLAN_FORMAT if wants_plan else "",
        items="\n".join(sections),
    )


_HEADINGS = {
    MODE_PLAN: "plan the task",
    MODE_QUESTION: "answer the worker's questions",
    MODE_FAILURE: "decide what to do after a failure",
    MODE_RUNNING: "check in on a running worker",
}


def _item(
    store: Store,
    config: Config,
    setup: RunnerSetup,
    project: Project,
    number: int,
    group: Group,
) -> str:
    task_id = group.task_id
    mode = group.mode
    folder = store.task_dir(task_id)
    offered = CHOICES[mode]
    if mode == MODE_FAILURE and not _fallback(store, setup, task_id):
        offered = tuple(choice for choice in offered if choice != "switch_runner")
    choices = ", ".join(f"`{choice}`" for choice in offered)
    lines = [
        f"## Item {number}: {task_id}, {_HEADINGS[mode]}",
        "",
        f"Write `.task/decisions/{task_id}.md` with one of: {choices}.",
        "",
    ]
    if mode == MODE_PLAN:
        lines += _plan_item(store, config, project, group)
    elif mode == MODE_QUESTION:
        lines += _question_item(group)
    elif mode == MODE_FAILURE:
        lines += _failure_item(store, config, setup, group)
    else:
        lines += _running_item(group)
    lines += ["", *_block(f"TASK {task_id}", _task_text(store, task_id))]
    if mode != MODE_PLAN or PLAN_FIX in group.kinds:
        label = "PLAN YOU WROTE" if mode == MODE_PLAN else "PLAN"
        lines += _file_block(label, task_id, folder / "plan.md", whole=True)
    lines += _file_block("QUESTIONS AND ANSWERS SO FAR", task_id, folder / "questions.md")
    if mode in (MODE_QUESTION, MODE_FAILURE):
        lines += _file_block("NOTES FOR THE WORKER (newest last)", task_id, folder / "notes.md")
    if mode == MODE_FAILURE:
        lines += _file_block("THE WORKER'S REPORT", task_id, folder / "report.md")
    lines += _work_so_far(store, project, task_id, live=mode == MODE_RUNNING)
    return "\n".join(lines).rstrip() + "\n"


def _plan_item(store: Store, config: Config, project: Project, group: Group) -> list[str]:
    row = store.get_task(group.task_id)
    lines = []
    if PLAN_FIX in group.kinds:
        lines += [
            "The plan you wrote didn't pass the plan check:",
            *(
                f"- {detail}"
                for item in group.items
                if item.kind == PLAN_FIX
                for detail in item.detail.splitlines()
                if detail.strip()
            ),
            "",
            "Choose `plan` and write the whole plan again, fixed. Or choose `ask_you` if the task "
            "is unclear.",
        ]
    else:
        lines += [
            "Choose `plan` and write the plan as the text. If the task is too unclear to plan, "
            "choose `ask_you` and write the questions only the owner can answer as the text.",
        ]
    if row.risk is None:
        lines.append("Risk: not set yet. Choose the level in the plan.")
    elif row.trust != "trusted" and row.risk == "normal":
        lines.append(
            "Risk: normal (it came from an untrusted source, so it is never low). You may "
            "raise it to high."
        )
    else:
        lines.append(f"Risk: {row.risk}, set already. You may raise it, never lower it.")
    if row.parent_id:
        siblings = store.children(row.parent_id)
        place = next((n for n, child in enumerate(siblings, 1) if child.id == row.id), 0)
        parent = store.get_task(row.parent_id)
        lines.append(
            f"This is child task {place} of {len(siblings)} of {parent.id} "
            f"({quoted(parent.title)}). It builds on the work of the child tasks before it, "
            "shown below as the work so far. It can't be split into child tasks."
        )
    elif store.children(row.id):
        lines.append("It was already split into child tasks: don't list child tasks again.")
    else:
        most = config.limits.max_child_tasks
        lines.append(
            f"If it's too big for one worker run, you may split it into 2 to {most} child tasks."
        )
    return lines


def _question_item(group: Group) -> list[str]:
    return [
        "The worker stopped to ask the questions below. If the task, the plan, the code or "
        "what you know answers them, choose `answer` and write the answers as the text: the "
        "worker restarts with them. If only the owner can decide, choose `ask_you` and write "
        "the questions for the owner as the text, short and clear.",
        "",
        *_block(f"WORKER'S QUESTIONS {group.task_id}", "\n\n".join(group.details())),
    ]


def _failure_item(store: Store, config: Config, setup: RunnerSetup, group: Group) -> list[str]:
    task_id = group.task_id
    used = store.worker_attempts(task_id, NOT_AN_ATTEMPT)
    limit = config.limits.max_worker_attempts
    lines = [
        "What happened:",
        *(f"- {detail}" for detail in group.details()),
        "",
        f"The worker has used {used} of its {limit} attempts. Choose one:",
        "- `retry`: restart the worker with guidance on what to do differently (the text).",
        "- `replan`: give the worker a new plan (the text is the whole plan, in the plan format)."
        + (
            " Don't list child tasks: this task can't be split."
            if store.get_task(task_id).parent_id or store.children(task_id)
            else ""
        ),
    ]
    fallback = _fallback(store, setup, task_id)
    if fallback:
        lines.append(
            f"- `switch_runner`: hand the task to another AI tool ({fallback}), with guidance "
            "as the text. Use it if this tool seems unable to do the work."
        )
    lines.append(
        "- `escalate`: hand the task to the owner, with a short summary of what was tried and "
        "a suggested next step (the text)."
    )
    return lines


def _running_item(group: Group) -> list[str]:
    return [
        "What happened:",
        *(f"- {detail}" for detail in group.details()),
        "",
        "Read the worker's progress and its change so far, below, and choose one:",
        "- `continue`: let it go on (the text may be empty).",
        "- `restart`: stop it and restart it with guidance (the text). Use it if it is going the "
        "wrong way or seems stuck.",
        "- `stop`: stop it and hand the task to the owner, with a short summary and a suggested "
        "next step (the text).",
    ]


def _fallback(store: Store, setup: RunnerSetup, task_id: str) -> str | None:
    """The worker_fallback runner, if one is set and the task doesn't use it already."""
    name = setup.roles.get("worker_fallback")
    if not name or name not in setup.runners:
        return None
    try:
        current = store.worker_runner(task_id) or setup.runner_for("worker").name
    except RunnerConfigError:
        current = None
    return None if name == current else name


def _task_text(store: Store, task_id: str) -> str:
    task = read_task(store, task_id)
    lines = [f"Title: {task.title}", "", (task.what or task.title).strip(), ""]
    criteria = task_criteria(task)
    if criteria:
        lines += ["Done when (the owner's: keep them all, word for word):"]
        lines += [f"- {item}" for item in criteria]
    else:
        lines += ["Done when: the owner gave no items; write them in the plan."]
    return "\n".join(lines)


def _work_so_far(store: Store, project: Project, task_id: str, live: bool) -> list[str]:
    """The task's change so far and the worker's progress notes."""
    work = store.get_work(task_id)
    lines: list[str] = []
    if work is None:
        start = store.start_commit(task_id)
        row = store.get_task(task_id)
        if start and row.parent_id:  # a child task: the earlier children's work
            first = store.get_work(store.children(row.parent_id)[0].id)
            if first is not None:
                text = diff_text(project.path, first.base_commit, start, DIFF_LIMIT)
                lines += _block(f"WORK OF THE CHILD TASKS BEFORE IT {task_id}", text)
        return lines
    if live and work.worktree.is_dir():
        diff = worktree_diff(work.worktree, work.base_commit, DIFF_LIMIT)
        progress = work.worktree / TASK_FOLDER / "progress.md"
    else:
        head = branch_commit(project.path, work.branch) or work.base_commit
        diff = diff_text(project.path, work.base_commit, head, DIFF_LIMIT)
        progress = store.task_dir(task_id) / "progress.md"
    lines += _file_block("THE WORKER'S PROGRESS NOTES", task_id, progress)
    lines += _block(f"CHANGE SO FAR on {work.branch} {task_id}", diff.strip() or "(nothing yet)")
    return lines


def _file_block(label: str, task_id: str, path: Path, whole: bool = False) -> list[str]:
    if not path.is_file():
        return []
    text = printable(redact(path.read_text(encoding="utf-8", errors="replace"))).strip()
    if not text:
        return []
    if not whole and len(text) > TEXT_LIMIT:
        text = "[... the start is left out ...]\n" + text[-TEXT_LIMIT:]
    return _block(f"{label} {task_id}", text)


def _block(label: str, text: str) -> list[str]:
    return [f"----- BEGIN {label} -----", quoted(text), f"----- END {label} -----", ""]
