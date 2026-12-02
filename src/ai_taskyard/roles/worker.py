"""The worker: does the task in its own worktree (SPEC.md 6.5)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ai_taskyard.baseline import cached_baseline, describe
from ai_taskyard.config import Config, Project
from ai_taskyard.prompts import render
from ai_taskyard.redact import printable, redact
from ai_taskyard.roles import (
    ActiveRun,
    describe_failure,
    finish_run,
    quoted,
    read_task,
    read_task_file,
)
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import RunRequest
from ai_taskyard.store import Store, TaskWork, now
from ai_taskyard.taskwork import ensure_worktree
from ai_taskyard.worktrees import TASK_FOLDER

# What the worker leaves in `.task/`, copied into the task folder after each run.
WORKER_FILES = ("progress.md", "report.md", "questions.md")
NOTES_FILE = "notes.md"  # notes for the next worker run: failed checks, your send-back notes


def add_note(store: Store, task_id: str, heading: str, text: str) -> None:
    """Add a note for the worker's next run, under a dated heading."""
    path = store.task_dir(task_id) / NOTES_FILE
    with path.open("a", encoding="utf-8", newline="\n") as out:
        out.write(f"## {heading}, {now():%Y-%m-%d %H:%M}\n\n{text.strip()}\n\n")


def build_prompt(store: Store, project: Project, task_id: str, work: TaskWork) -> str:
    task = read_task(store, task_id)
    baseline = describe(cached_baseline(store, project, work.base_commit), project)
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
    )


def start_worker(store: Store, config: Config, setup: RunnerSetup, task_id: str) -> ActiveRun:
    """Start the worker in the task's worktree (created, or reused from an earlier attempt)."""
    project = config.projects[store.get_task(task_id).project]
    work = ensure_worktree(store, project, task_id)
    folder = work.worktree / TASK_FOLDER
    for name in WORKER_FILES:  # an earlier attempt's files are already in the task folder
        (folder / name).unlink(missing_ok=True)
    prompt = build_prompt(store, project, task_id, work)
    runner = setup.runner_for("worker")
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
    result, log = finish_run(store, run)
    task_dir = store.task_dir(run.task_id)
    folder = run.workdir / TASK_FOLDER
    questions = ""
    for name in WORKER_FILES:
        source = folder / name
        if not source.is_file():
            continue
        text = printable(redact(source.read_text(encoding="utf-8", errors="replace")))
        if name == "questions.md":
            questions = text.strip()
            if questions:
                stamp = now().strftime("%Y-%m-%d %H:%M")
                with (task_dir / name).open("a", encoding="utf-8", newline="\n") as out:
                    out.write(f"## Asked {stamp}\n\n{questions}\n\n")
        else:
            (task_dir / name).write_text(text, encoding="utf-8", newline="\n")
    if questions:
        return WorkerOutcome(False, "the worker has questions", questions, log)
    if not result.ok:
        problem = describe_failure(result, run.stop_detail)
        return WorkerOutcome(False, problem, "", log, result.failure_kind)
    return WorkerOutcome(True, "", "", log)
