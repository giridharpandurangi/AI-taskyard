"""The `run` loop. Until milestone M4 it runs one pass and stops (`ai-taskyard run --once`):
intake, then preflight for the tasks that can leave the queue.

The full loop (decision queue, workers, watcher, checks, daily log) comes in M4.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ai_taskyard.config import Config
from ai_taskyard.intake.base import accept
from ai_taskyard.intake.folder import FolderAdapter
from ai_taskyard.models import Task
from ai_taskyard.preflight import READY, PreflightResult, RunnerChecks, run_preflight
from ai_taskyard.runners import load_runner_setup
from ai_taskyard.store import Store, TaskRow

# States in which a task holds one of the `max_workers` slots. A task leaves the queue only
# when a slot is free (SPEC.md section 5).
ACTIVE_STATES = ("preflight", "planning", "working", "checking", "closing")
_PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}


@dataclass
class IntakeReport:
    folder_enabled: bool
    tasks: list[Task] = field(default_factory=list)
    # Each new task's state right after intake, and why, if it waits for your OK.
    states: dict[str, str] = field(default_factory=dict)
    waiting_because: dict[str, str] = field(default_factory=dict)


@dataclass
class RunReport:
    intake: IntakeReport
    interrupted: list[str] = field(default_factory=list)  # back in the queue after a crash
    preflight: list[PreflightResult] = field(default_factory=list)
    free_slots: int = 0
    still_queued: int = 0


def run_once(
    store: Store,
    config: Config,
    *,
    settle_seconds: float = 1.0,
    runner_checks: RunnerChecks | None = None,
) -> RunReport:
    """One pass: take in new tasks, then preflight as many queued tasks as there are free slots."""
    report = RunReport(intake=run_intake(store, config, settle_seconds=settle_seconds))
    report.interrupted = requeue_interrupted(store)
    report.free_slots = free_slots(store, config)
    slots = report.free_slots
    if slots > 0:
        checks = runner_checks or RunnerChecks(load_runner_setup(config.raw))
        for row in next_in_queue(store):
            if slots == 0:
                break
            result = run_preflight(store, config, row.id, runner_checks=checks)
            report.preflight.append(result)
            if result.next_state == READY:
                slots -= 1
    report.still_queued = len(store.list_tasks("queued"))
    return report


def run_intake(store: Store, config: Config, *, settle_seconds: float = 1.0) -> IntakeReport:
    """Check every enabled intake source once and turn what's new into tasks."""
    report = IntakeReport(folder_enabled=config.folder.enabled)
    if config.folder.enabled:
        adapter = FolderAdapter(store, config, settle_seconds=settle_seconds)
        for item in adapter.poll():
            for task in accept(store, config, item):
                report.tasks.append(task)
                report.states[task.id] = store.get_task(task.id).state
                if report.states[task.id] == "awaiting_approval":
                    report.waiting_because[task.id] = store.events(task.id)[-1].message
            store.finish_source(item.source_id)
    return report


def requeue_interrupted(store: Store) -> list[str]:
    """Tasks left in `preflight` when a run stopped part-way go back to the queue.

    Only one `run` should work on a workspace at a time; M4 adds the guard for that.
    """
    ids = [row.id for row in store.list_tasks("preflight")]
    for task_id in ids:
        store.set_state(task_id, "queued", "preflight was interrupted; it will run again")
    return ids


def free_slots(store: Store, config: Config) -> int:
    active = sum(len(store.list_tasks(state)) for state in ACTIVE_STATES)
    return max(0, int(config.limits.max_workers) - active)


def next_in_queue(store: Store) -> list[TaskRow]:
    """Queued tasks in the order they leave the queue: high priority first, then oldest."""
    rows = store.list_tasks("queued")
    return sorted(rows, key=lambda row: _PRIORITY_ORDER.get(row.priority, 1))  # stable: oldest
