"""The worker: does the task in its own worktree (SPEC.md 6.5).

If it can't go on without an answer, it writes `.task/questions.md` and stops. The questions,
and the answers from the orchestrator or from you, are kept in the task's `questions.md`:

    ## Asked by the worker, 2026-12-02 10:15
    ## Answered by the orchestrator, 2026-12-02 10:20

A question is open while the file's last heading isn't an answer.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from pathlib import Path

from ai_taskyard.baseline import cached_baseline, describe
from ai_taskyard.config import Config, Project
from ai_taskyard.knowledge import facts_for_task
from ai_taskyard.prompts import render
from ai_taskyard.redact import printable, redact
from ai_taskyard.roles import (
    ActiveRun,
    block,
    describe_failure,
    finish_run,
    quoted,
    read_task,
    read_task_file,
)
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import FailureKind, Runner, RunRequest
from ai_taskyard.store import Store, TaskWork, now
from ai_taskyard.taskwork import ensure_worktree
from ai_taskyard.worktrees import TASK_FOLDER

# What the worker leaves in `.task/`, copied into the task folder after each run.
WORKER_FILES = ("progress.md", "report.md", "questions.md")
NOTES_FILE = "notes.md"  # notes for the next worker run: failed checks, your send-back notes


QUESTIONS_FILE = "questions.md"


def add_note(store: Store, task_id: str, heading: str, text: str) -> None:
    """Add a note for the worker's next run, under a dated heading."""
    _append(store.task_dir(task_id) / NOTES_FILE, heading, text)


def add_questions(store: Store, task_id: str, heading: str, text: str) -> None:
    """Record questions in the task's questions.md, e.g. "Asked by the worker"."""
    _append(store.task_dir(task_id) / QUESTIONS_FILE, heading, text)


_SECTION = re.compile(
    r"^## (Asked|Answered) by [^\n]*, \d{4}-\d{2}-\d{2} \d{2}:\d{2}$", re.MULTILINE
)


def open_questions(store: Store, task_id: str) -> str:
    """The questions not yet answered: everything after the last answer. Empty if none."""
    text = read_task_file(store, task_id, QUESTIONS_FILE)
    marks = list(_SECTION.finditer(text))
    open_parts: list[str] = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        if mark.group(1) == "Answered":
            open_parts = []
        else:
            open_parts.append(text[mark.end() : end].strip())
    return "\n\n".join(part for part in open_parts if part)


def answer_questions(store: Store, task_id: str, who: str, answer: str) -> None:
    """Record answers in questions.md, and give the worker the questions and answers."""
    asked = open_questions(store, task_id)
    add_questions(store, task_id, f"Answered by {who}", answer)
    add_note(
        store,
        task_id,
        f"Answers to the questions, from {who}",
        f"The questions:\n\n{asked or '(see questions.md)'}\n\nThe answers:\n\n{answer}",
    )


def _append(path: Path, heading: str, text: str) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as out:
        out.write(f"## {heading}, {now():%Y-%m-%d %H:%M}\n\n{text.strip()}\n\n")


def build_prompt(
    store: Store, project: Project, task_id: str, work: TaskWork, facts_limit: int
) -> str:
    task = read_task(store, task_id)
    where = "the work this task builds on" if store.start_commit(task_id) else None
    baseline = describe(cached_baseline(store, project, work.base_commit), project, where)
    notes = read_task_file(store, task_id, NOTES_FILE).strip()
    return render(
        "worker",
        task_id=task_id,
        workdir=str(work.worktree),
        branch=work.branch,
        title=quoted(task.title),
        what=quoted(task.what or task.title),
        plan=quoted(read_task_file(store, task_id, "plan.md")),
        baseline="\n".join(baseline),
        notes=quoted(notes) if notes else "None. This is a fresh start.",
        facts=facts_text(store, task_id, facts_limit),
    )


def facts_text(store: Store, task_id: str, limit: int) -> str:
    """The knowledge-base facts for the worker's prompt (SPEC.md 6.5)."""
    found = facts_for_task(store, task_id, limit)
    if not found.facts:
        return "None found for this task."
    return "\n".join(
        [
            *block("FACTS", found.block()),
            "Confirmed facts were checked. An unconfirmed draft may be wrong: check it before "
            "relying on it.",
        ]
    )


def worker_runner(store: Store, setup: RunnerSetup, task_id: str) -> Runner:
    """The task's worker runner: the one the orchestrator switched it to, if it did."""
    name = store.worker_runner(task_id)
    if name and name in setup.runners:
        return setup.runners[name]
    return setup.runner_for("worker")


def start_worker(store: Store, config: Config, setup: RunnerSetup, task_id: str) -> ActiveRun:
    """Start the worker in the task's worktree (created, or reused from an earlier attempt)."""
    project = config.projects[store.get_task(task_id).project]
    runner = worker_runner(store, setup, task_id)
    work = ensure_worktree(store, project, task_id, store.start_commit(task_id))
    folder = work.worktree / TASK_FOLDER
    for name in WORKER_FILES:  # an earlier attempt's files are already in the task folder
        (folder / name).unlink(missing_ok=True)
    prompt = build_prompt(store, project, task_id, work, config.limits.facts_per_lookup)
    request = RunRequest(
        role="worker",
        prompt=prompt,
        workdir=work.worktree,
        timeout_s=int(config.limits.worker_run_minutes * 60),
    )
    started = now()
    handle = runner.start(request)
    store.start_job(task_id, "worker", runner.name)
    return ActiveRun(task_id, "worker", runner.name, handle, started, work.worktree)


@dataclass
class WorkerOutcome:
    ok: bool
    problem: str  # why it can't go on to the checks, if it can't
    questions: str  # the worker's questions, if it asked any
    log: Path
    failure_kind: str | None = None  # why the run failed, if it did (a FailureKind)


def finish_worker(store: Store, run: ActiveRun) -> WorkerOutcome:
    """Record the run, copy the worker's files into the task folder, and say how it went."""
    folder = run.workdir / TASK_FOLDER
    asked = folder / QUESTIONS_FILE
    has_questions = asked.is_file() and bool(asked.read_text(encoding="utf-8").strip())
    # A run that stopped to ask isn't one of the worker's attempts (SPEC.md 6.5).
    result, log = finish_run(store, run, FailureKind.QUESTIONS if has_questions else None)
    task_dir = store.task_dir(run.task_id)
    questions = ""
    for name in WORKER_FILES:
        source = folder / name
        if not source.is_file():
            continue
        text = printable(redact(source.read_text(encoding="utf-8", errors="replace")))
        if name == QUESTIONS_FILE:
            questions = text.strip()
            if questions:
                add_questions(store, run.task_id, "Asked by the worker", questions)
        else:
            (task_dir / name).write_text(text, encoding="utf-8", newline="\n")
    if questions:
        return WorkerOutcome(False, "the worker has questions", questions, log)
    if result.failure_kind == FailureKind.QUESTIONS:  # the file was there but held nothing
        result = dataclasses.replace(result, failure_kind=None)
    if not result.ok:
        problem = describe_failure(result, run.stop_detail)
        return WorkerOutcome(False, problem, "", log, result.failure_kind)
    return WorkerOutcome(True, "", "", log)
