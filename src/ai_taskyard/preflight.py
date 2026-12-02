"""Preflight: readiness checks, in plain code, before any AI time is spent (SPEC.md 6.3).

Runs when a task leaves the queue. Every check reports what it found; the results go to the
task's `preflight.md`. Then the task moves on:

- everything ready                         -> `planning`
- a runner didn't answer, or limits reached -> back to `queued` (runners: `needs_you` after 3 tries)
- anything you need to fix                  -> `needs_you`, with what to do
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from ai_taskyard.baseline import cached_baseline, describe, run_baseline
from ai_taskyard.config import Config, Project
from ai_taskyard.models import Task, TaskFileError
from ai_taskyard.procs import run_shell
from ai_taskyard.runners import RunnerConfigError, RunnerSetup, load_runner_setup
from ai_taskyard.runners.base import CheckResult
from ai_taskyard.store import Baseline, PausedRunner, Store, now
from ai_taskyard.taskwork import check_worktree
from ai_taskyard.worktrees import (
    WorktreeError,
    branch_commit,
    commit_exists,
    is_repo,
    temporary_worktree,
)

# The roles a task uses on its way through. The splitter works at intake; the worker fallback
# is only needed if the worker fails, so neither holds a task back here.
TASK_ROLES = ("orchestrator", "worker", "verifier", "librarian")
RUNNER_WAIT_TRIES = 3
MIN_FREE_DISK_BYTES = 1024**3  # 1 GB
PREFLIGHT_COMMAND_TIMEOUT_S = 600
OUTPUT_LINES_SHOWN = 30
STARTS_FROM = "the work of the child task before it"

READY, WAIT, NEEDS_YOU = "planning", "queued", "needs_you"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    blocks: str = ""  # "" when ok, else WAIT or NEEDS_YOU


@dataclass
class PreflightResult:
    task_id: str
    next_state: str
    reason: str
    checks: list[Check] = field(default_factory=list)
    baseline: Baseline | None = None


class RunnerChecks:
    """Asks each runner once per pass, however many tasks need it."""

    def __init__(self, setup: RunnerSetup):
        self.setup = setup
        self._results: dict[str, CheckResult] = {}

    def check(self, name: str) -> CheckResult:
        if name not in self._results:
            self._results[name] = self.setup.runners[name].check()
        return self._results[name]


def run_preflight(
    store: Store,
    config: Config,
    task_id: str,
    *,
    runner_checks: RunnerChecks | None = None,
    today: date | None = None,
    disk_free: Callable[[Path], int] | None = None,
) -> PreflightResult:
    """Check a queued task, write preflight.md and move it to its next state."""
    row = store.get_task(task_id)
    store.set_state(row.id, "preflight", "readiness checks started")
    try:
        result = _preflight(
            store,
            config,
            row.id,
            runner_checks or RunnerChecks(load_runner_setup(config.raw)),
            today or now().date(),
            disk_free or (lambda path: shutil.disk_usage(path).free),
        )
    except Exception as exc:  # a bug or surprise must never leave a task stuck in preflight
        result = PreflightResult(
            row.id, NEEDS_YOU, f"preflight itself failed: {type(exc).__name__}: {exc}"
        )
        result.checks.append(Check("Preflight", False, result.reason, NEEDS_YOU))

    if result.next_state != WAIT:  # tries count only while waiting for a runner
        store.reset_preflight_tries(row.id)
    _write_report(store, config, result)
    store.set_state(row.id, result.next_state, result.reason)
    return result


def _preflight(
    store: Store,
    config: Config,
    task_id: str,
    runner_checks: RunnerChecks,
    today: date,
    disk_free: Callable[[Path], int],
) -> PreflightResult:
    checks: list[Check] = []
    task = _read_task(store, task_id, checks)
    project = _check_project(config, task, store.get_task(task_id).project, checks)
    commit = _check_repository(project, checks) if project else None
    start = store.start_commit(task_id)
    if project and commit and start:  # a child task starts from the work before it
        if commit_exists(project.path, start):
            checks.append(Check("Starts from", True, f"{STARTS_FROM}, commit {start[:12]}"))
            commit = start
        else:
            detail = f"commit {start[:12]} ({STARTS_FROM}) is gone"
            checks.append(Check("Starts from", False, detail, NEEDS_YOU))
    if project:
        _check_env(project, checks)
    runner_waits = _check_runners(runner_checks, store.paused_runners(), checks)
    _check_limits(store, config, today, checks)
    if project and commit:
        _check_worktree(store, project, task_id, disk_free, checks)

    blocking = [c for c in checks if c.blocks == NEEDS_YOU]
    waiting = [c for c in checks if c.blocks == WAIT]
    if blocking:
        return PreflightResult(task_id, NEEDS_YOU, _reason(blocking), checks)
    if waiting:
        if runner_waits:
            tries = store.bump_preflight_tries(task_id)
            if tries >= RUNNER_WAIT_TRIES:
                reason = f"{_reason(waiting)} (tried {tries} times)"
                return PreflightResult(task_id, NEEDS_YOU, reason, checks)
        return PreflightResult(task_id, WAIT, _reason(waiting), checks)

    assert project is not None and commit is not None
    baseline = cached_baseline(store, project, commit)
    needs_copy = project.preflight_commands or (project.test_command and baseline is None)
    if needs_copy:
        try:
            with temporary_worktree(
                project.path, commit, store.workspace / "worktrees", "base"
            ) as wt:
                if not _run_project_checks(project, wt, checks):
                    failed = [c for c in checks if c.blocks]
                    return PreflightResult(task_id, NEEDS_YOU, _reason(failed), checks)
                if project.test_command and baseline is None:
                    baseline = run_baseline(store, project, commit, wt)
        except WorktreeError as exc:
            check = Check("Worktree", False, str(exc), NEEDS_YOU)
            checks.append(check)
            return PreflightResult(task_id, NEEDS_YOU, _reason([check]), checks)
    else:
        checks.append(Check("Project checks", True, "none set"))

    return PreflightResult(task_id, READY, "ready for planning", checks, baseline)


# --- the checks ------------------------------------------------------------------------------


def _read_task(store: Store, task_id: str, checks: list[Check]) -> Task | None:
    try:
        return Task.from_markdown(store.task_file(task_id).read_text(encoding="utf-8"))
    except (OSError, TaskFileError) as exc:
        checks.append(Check("Task file", False, f"task.md can't be read: {exc}", NEEDS_YOU))
        return None


def _check_project(
    config: Config, task: Task | None, project_name: str, checks: list[Check]
) -> Project | None:
    problems = []
    project = config.projects.get(project_name)
    if not project_name:
        problems.append("the task has no project")
    elif project is None:
        problems.append(f"project {project_name!r} is not in config.toml")
    if task is not None and not (task.what.strip() or task.title.strip()):
        problems.append("the task has no description")
    if problems:
        checks.append(Check("Project and description", False, "; ".join(problems), NEEDS_YOU))
        return None
    checks.append(Check("Project and description", True, project_name))
    return project


def _check_repository(project: Project, checks: list[Check]) -> str | None:
    if not project.path.is_dir():
        problem = f"folder {project.path} doesn't exist"
    elif not is_repo(project.path):
        problem = f"{project.path} is not a git repository"
    else:
        commit = branch_commit(project.path, project.base_branch)
        if commit:
            detail = f"{project.path}, base branch {project.base_branch} at {commit[:12]}"
            checks.append(Check("Repository", True, detail))
            return commit
        problem = f"base branch {project.base_branch!r} not found in {project.path}"
    checks.append(Check("Repository", False, problem, NEEDS_YOU))
    return None


def _check_env(project: Project, checks: list[Check]) -> None:
    if not project.required_env:
        checks.append(Check("Environment variables", True, "none needed"))
        return
    missing = [name for name in project.required_env if not os.environ.get(name)]
    if missing:
        detail = f"not set: {', '.join(missing)}. Set them where `ai-taskyard run` runs"
        checks.append(Check("Environment variables", False, detail, NEEDS_YOU))
    else:  # names only: values are never written anywhere
        checks.append(
            Check("Environment variables", True, f"set: {', '.join(project.required_env)}")
        )


def _check_runners(
    runner_checks: RunnerChecks, paused: Mapping[str, PausedRunner], checks: list[Check]
) -> bool:
    """Returns True if a runner didn't answer (a reason to wait and try again)."""
    setup = runner_checks.setup
    config_problems = [p for p in setup.problems if _about_task_roles(p, setup)]
    try:
        names = {role: setup.runner_for(role).name for role in TASK_ROLES}
    except RunnerConfigError as exc:
        config_problems.append(str(exc))
        names = {}
    if config_problems:
        detail = "; ".join(dict.fromkeys(config_problems))
        checks.append(Check("Runners", False, f"setup problem: {detail}", NEEDS_YOU))
        return False

    stopped = [f"{name} ({paused[name].reason})" for name in names.values() if name in paused]
    if stopped:
        detail = (
            f"paused until you fix it: {', '.join(dict.fromkeys(stopped))}. Then retry the task"
        )
        checks.append(Check("Runners", False, detail, NEEDS_YOU))
        return False

    answered, silent = [], []
    for name in dict.fromkeys(names.values()):
        result = runner_checks.check(name)
        (answered if result.ok else silent).append(f"{name} ({result.message})")
    if silent:
        checks.append(Check("Runners", False, f"not answering: {', '.join(silent)}", WAIT))
        return True
    checks.append(Check("Runners", True, ", ".join(answered)))
    return False


def _about_task_roles(problem: str, setup: RunnerSetup) -> bool:
    """Setup problems that matter here: ones about the roles a task uses, or their runners."""
    if problem.startswith("[roles]"):
        return any(f" {role} " in f"{problem} " for role in TASK_ROLES)
    used = {setup.roles.get(role) for role in TASK_ROLES}
    return any(name and f"[runners.{name}]" in problem for name in used)


def _check_limits(store: Store, config: Config, today: date, checks: list[Check]) -> None:
    usage = store.usage_on(today)
    limits = config.limits
    hours = usage.runtime_s / 3600
    detail = (
        f"{usage.runs} of {limits.daily_max_runs} AI runs, "
        f"{hours:.1f} of {limits.daily_max_runtime_hours:g} hours used today"
    )
    if usage.runs >= limits.daily_max_runs or hours >= limits.daily_max_runtime_hours:
        checks.append(Check("Daily limits", False, f"{detail}; waits until tomorrow", WAIT))
    else:
        checks.append(Check("Daily limits", True, detail))


def _check_worktree(
    store: Store,
    project: Project,
    task_id: str,
    disk_free: Callable[[Path], int],
    checks: list[Check],
) -> None:
    problems = []
    state = check_worktree(store, project, task_id)
    if not state.ok:
        problems.append(state.detail)
    free = disk_free(store.workspace)
    if free < MIN_FREE_DISK_BYTES:
        problems.append(f"only {free / 1024**3:.1f} GB free on the workspace's disk (need 1 GB)")
    if problems:
        checks.append(Check("Worktree", False, "; ".join(problems), NEEDS_YOU))
    else:
        checks.append(Check("Worktree", True, f"{free / 1024**3:.0f} GB free, {state.detail}"))


def _run_project_checks(project: Project, worktree: Path, checks: list[Check]) -> bool:
    if not project.preflight_commands:
        checks.append(Check("Project checks", True, "none set"))
        return True
    for command in project.preflight_commands:
        outcome = run_shell(command, worktree, PREFLIGHT_COMMAND_TIMEOUT_S)
        if outcome.ok:
            continue
        if outcome.timed_out:
            why = f"didn't finish in {PREFLIGHT_COMMAND_TIMEOUT_S // 60} minutes"
        elif outcome.start_error:
            why = f"couldn't start: {outcome.start_error}"
        else:
            why = f"failed (exit code {outcome.exit_code})"
        tail = "\n".join(outcome.output.strip().splitlines()[-OUTPUT_LINES_SHOWN:])
        detail = f"`{command}` {why}" + (f"\n\n```\n{tail}\n```" if tail else "")
        checks.append(Check("Project checks", False, detail, NEEDS_YOU))
        return False
    shown = ", ".join(f"`{c}`" for c in project.preflight_commands)
    checks.append(Check("Project checks", True, f"passed: {shown}"))
    return True


# --- report ----------------------------------------------------------------------------------


def _reason(failed: list[Check]) -> str:
    return "; ".join(f"{c.name}: {c.detail.splitlines()[0]}" for c in failed)


_OUTCOME_TEXT = {
    READY: "ready for planning",
    WAIT: "waiting, will try again",
    NEEDS_YOU: "needs you",
}


def _write_report(store: Store, config: Config, result: PreflightResult) -> None:
    lines = [
        f"# Preflight for {result.task_id}",
        "",
        f"Checked {now().strftime('%Y-%m-%d %H:%M:%S')}. "
        f"Result: **{_OUTCOME_TEXT[result.next_state]}**.",
        "",
        "## Checks",
        "",
    ]
    for check in result.checks:
        mark = "ok" if check.ok else ("WAIT" if check.blocks == WAIT else "FIX")
        first, *rest = check.detail.splitlines() or [""]
        lines.append(f"- **{check.name}** ({mark}): {first}")
        lines.extend(f"  {line}" if line else "" for line in rest)
    if result.next_state == READY:
        lines += ["", "## Baseline", ""]
        project = config.projects[store.get_task(result.task_id).project]
        where = STARTS_FROM if store.start_commit(result.task_id) else None
        lines += describe(result.baseline, project, where)
    path = store.task_dir(result.task_id) / "preflight.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")
