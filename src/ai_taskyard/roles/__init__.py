"""The AI roles (SPEC.md 9.1): what each one is asked, and what is done with its answer.

Shared here: reading a task's files, quoting other people's text in prompts, and saving the
raw output of every AI run to the task's `runs/` folder.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ai_taskyard.models import Task
from ai_taskyard.redact import printable, redact, short_lines
from ai_taskyard.runners.base import FailureKind, RunHandle, RunResult
from ai_taskyard.store import Store, now


@dataclass
class ActiveRun:
    """An AI run in progress for a task."""

    task_id: str
    role: str
    runner_name: str
    handle: RunHandle
    started: datetime
    workdir: Path
    # Set when AI Taskyard stops the run on purpose, e.g. the watcher found it stalled: what
    # the run is recorded as instead of "stopped", and why (reads after "the worker").
    stop_reason: str | None = None
    stop_detail: str = ""
    start_head: str = ""  # the worker's branch when it started, to see if it committed
    repo: Path | None = None  # the project repository, for git in a worker's worktree


def read_task(store: Store, task_id: str) -> Task:
    return Task.from_markdown(store.task_file(task_id).read_text(encoding="utf-8"))


def read_task_file(store: Store, task_id: str, name: str) -> str:
    path = store.task_dir(task_id) / name
    return path.read_text(encoding="utf-8") if path.is_file() else ""


DIFF_LIMIT = 20_000  # characters of a diff in a prompt
TEXT_LIMIT = 8_000  # characters of any other file in a prompt (the end is kept: the latest)


def block(label: str, text: str) -> list[str]:
    """Other people's text for a prompt, between BEGIN and END marker lines."""
    return [f"----- BEGIN {label} -----", quoted(text), f"----- END {label} -----", ""]


def file_block(label: str, task_id: str, path: Path, whole: bool = False) -> list[str]:
    """A task file for a prompt, secrets hidden; nothing if it's missing or empty."""
    if not path.is_file():
        return []
    return text_block(label, task_id, path.read_text(encoding="utf-8", errors="replace"), whole)


def text_block(label: str, task_id: str, text: str, whole: bool = False) -> list[str]:
    """Text for a prompt, secrets hidden; nothing if it's empty."""
    text = printable(redact(text)).strip()
    if not text:
        return []
    if not whole and len(text) > TEXT_LIMIT:
        text = "[... the start is left out ...]\n" + text[-TEXT_LIMIT:]
    return block(f"{label} {task_id}", text)


def quoted(text: str) -> str:
    """Other people's text for a prompt, unable to fake the end of its BEGIN/END block."""
    text = text.replace("----- END", "- - - END").replace("----- BEGIN", "- - - BEGIN")
    return text.rstrip().lstrip("\r\n")  # keep the first line's indent (a diff stat has one)


def finish_run(
    store: Store, run: ActiveRun, ended_as: str | None = None, job: bool = True
) -> tuple[RunResult, Path]:
    """Wait for the run's result, record it, and save its output. Returns the result and log.
    `ended_as` is recorded as the run's kind if it ended without a failure. `job`: the run was
    recorded as the task's job (in state.db's jobs table), which now ends."""
    result = run.handle.result()
    if run.stop_reason and result.failure_kind == FailureKind.STOPPED:
        result = dataclasses.replace(result, failure_kind=run.stop_reason)
    elif ended_as and result.ok:
        result = dataclasses.replace(result, failure_kind=ended_as)
    if job:
        store.end_job(run.task_id)
    log = _record(
        store, run.task_id, run.role, run.runner_name, run.started, result, run.stop_detail
    )
    return result, log


def record_interrupted(
    store: Store, task_id: str, role: str, runner_name: str, started: datetime
) -> Path:
    """Record a run that was cut short because AI Taskyard itself stopped (a crash or reboot).
    Its output is lost; the tool's own changes, if any, are still in the worktree."""
    result = RunResult(
        exit_code=None,
        output="(not kept: AI Taskyard stopped while this run was going)",
        duration_s=max(0.0, (now() - started).total_seconds()),
        failure_kind=FailureKind.INTERRUPTED,
    )
    return _record(store, task_id, role, runner_name, started, result, "")


def _record(
    store: Store,
    task_id: str | None,
    role: str,
    runner_name: str,
    started: datetime,
    result: RunResult,
    stop_detail: str,
) -> Path:
    store.record_run(
        task_id=task_id,
        role=role,
        runner=runner_name,
        started=started,
        duration_s=round(result.duration_s, 1),
        exit_code=result.exit_code,
        failure_kind=result.failure_kind,
        cost=result.cost,
    )
    assert task_id
    return write_log(store, task_id, role, runner_name, started, result, stop_detail)


def write_log(
    store: Store,
    task_id: str,
    role: str,
    runner_name: str,
    started: datetime,
    result: RunResult,
    stop_detail: str,
    extra: list[str] | None = None,
) -> Path:
    """Save a run's output in the task's `runs/` folder, numbered 0001, 0002, ..."""
    folder = store.task_dir(task_id) / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    number = len(list(folder.glob("*.log"))) + 1
    log = folder / f"{number:04d}-{role}.log"
    header = [
        f"role: {role}",
        f"runner: {runner_name}",
        *(extra or []),
        f"started: {started.isoformat(timespec='seconds')}",
        f"duration: {result.duration_s:.1f}s",
        f"exit code: {result.exit_code}",
        f"failure: {result.failure_kind or 'none'}",
    ]
    if stop_detail:
        header.append(f"stopped by AI Taskyard: the {role} {stop_detail}")
    header += ["", "--- output ---"]
    log.write_text("\n".join(header) + "\n" + redact(result.output), encoding="utf-8", newline="\n")
    return log


def describe_failure(result: RunResult, detail: str = "", lines: int = 15) -> str:
    """A short, plain account of a failed run, with the end of its output. `detail` says
    why AI Taskyard stopped it, when it did."""
    what = detail or {
        "crash": "stopped with an error",
        "timeout": "ran out of time and was stopped",
        "startup": "was stuck at a sign-in, trust or permission prompt",
        "rate_limit": "hit a rate limit",
        "auth": "isn't signed in, or its login expired",
        "missing": "couldn't be started",
        "stopped": "was stopped",
        "stalled": "stalled, so it was stopped",
        "interrupted": "was cut short when AI Taskyard stopped",
        "questions": "stopped to ask questions",
    }.get(result.failure_kind or "", f"failed ({result.failure_kind})")
    code = f" (exit code {result.exit_code})" if result.exit_code is not None else ""
    tail = short_lines(printable(redact(result.output)).strip())
    tail = "\n".join(tail.splitlines()[-lines:])
    return f"the tool {what}{code}" + (f":\n{tail}" if tail else "")
