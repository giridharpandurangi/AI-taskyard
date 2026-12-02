"""The AI roles (SPEC.md 9.1): what each one is asked, and what is done with its answer.

Shared here: reading a task's files, quoting other people's text in prompts, and saving the
raw output of every AI run to the task's `runs/` folder.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ai_taskyard.models import Task
from ai_taskyard.redact import redact
from ai_taskyard.runners.base import RunHandle, RunResult
from ai_taskyard.store import Store


@dataclass
class ActiveRun:
    """An AI run in progress for a task."""

    task_id: str
    role: str
    runner_name: str
    handle: RunHandle
    started: datetime
    workdir: Path


def read_task(store: Store, task_id: str) -> Task:
    return Task.from_markdown(store.task_file(task_id).read_text(encoding="utf-8"))


def read_task_file(store: Store, task_id: str, name: str) -> str:
    path = store.task_dir(task_id) / name
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def quoted(text: str) -> str:
    """Other people's text for a prompt, unable to fake the end of its BEGIN/END block."""
    text = text.replace("----- END", "- - - END").replace("----- BEGIN", "- - - BEGIN")
    return text.rstrip().lstrip("\r\n")  # keep the first line's indent (a diff stat has one)


def finish_run(store: Store, run: ActiveRun) -> tuple[RunResult, Path]:
    """Wait for the run's result, record it, and save its output. Returns the result and log."""
    result = run.handle.result()
    store.end_job(run.task_id)
    store.record_run(
        task_id=run.task_id,
        role=run.role,
        runner=run.runner_name,
        started=run.started,
        duration_s=round(result.duration_s, 1),
        exit_code=result.exit_code,
        failure_kind=result.failure_kind,
        cost=result.cost,
    )
    number = store.task_runs(run.task_id)  # numbered within the task: 0001, 0002, ...
    log = store.task_dir(run.task_id) / "runs" / f"{number:04d}-{run.role}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    header = [
        f"role: {run.role}",
        f"runner: {run.runner_name}",
        f"started: {run.started.isoformat(timespec='seconds')}",
        f"duration: {result.duration_s:.1f}s",
        f"exit code: {result.exit_code}",
        f"failure: {result.failure_kind or 'none'}",
        "",
        "--- output ---",
    ]
    log.write_text("\n".join(header) + "\n" + redact(result.output), encoding="utf-8", newline="\n")
    return result, log


def describe_failure(result: RunResult, lines: int = 15) -> str:
    """A short, plain account of a failed run, with the end of its output."""
    what = {
        "crash": "stopped with an error",
        "timeout": "ran out of time and was stopped",
        "startup": "was stuck at a sign-in, trust or permission prompt",
        "rate_limit": "hit a rate limit",
        "auth": "isn't signed in, or its login expired",
        "missing": "couldn't be started",
        "stopped": "was stopped",
    }.get(result.failure_kind or "", f"failed ({result.failure_kind})")
    code = f" (exit code {result.exit_code})" if result.exit_code is not None else ""
    tail = "\n".join(redact(result.output).strip().splitlines()[-lines:])
    return f"the tool {what}{code}" + (f":\n{tail}" if tail else "")
