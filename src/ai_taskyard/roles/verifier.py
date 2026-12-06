"""The verifier: an independent AI check of the worker's result (SPEC.md 6.8, step 2).

It gets the task, the acceptance criteria, the diff and the baseline, but never the worker's
report or reasoning. It works in its own throwaway worktree of the task branch, runs the
project's checks itself, and writes `verdict.json`.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from pathlib import Path

from ai_taskyard.baseline import cached_baseline, describe
from ai_taskyard.checks import Verdict, criteria_to_judge, parse_plan, read_verdict
from ai_taskyard.config import Config, Project
from ai_taskyard.procs import process_of
from ai_taskyard.prompts import render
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
from ai_taskyard.worktrees import (
    WorktreeError,
    add_detached,
    clear_from_task_folder,
    diff_text,
    prepare_task_folder,
    read_from_task_folder,
    remove,
)

VERDICT_FILE = "verdict.json"


@dataclass
class VerifierRun:
    run: ActiveRun
    round: int
    attempt: int  # 2 when re-run after a missing or unreadable verdict
    commit: str  # the task branch commit being checked
    criteria: list[str]


def plan_criteria(store: Store, task_id: str) -> list[str]:
    """The plan's criteria and the task's own, which are never left out (SPEC.md 6.4)."""
    plan = parse_plan(read_task_file(store, task_id, "plan.md"))
    return criteria_to_judge(plan, read_task(store, task_id))


def verify_path(store: Store, task_id: str, round_: int) -> Path:
    return store.workspace / "worktrees" / f"{task_id}-verify-{round_}"


def build_prompt(
    store: Store,
    project: Project,
    task_id: str,
    work: TaskWork,
    commit: str,
    workdir: Path,
    criteria: list[str],
) -> str:
    task = read_task(store, task_id)
    where = "the work this task builds on" if store.start_commit(task_id) else None
    baseline = describe(cached_baseline(store, project, work.base_commit), project, where)
    commands = [
        f"- {label}: `{command}`"
        for label, command in (("tests", project.test_command), ("lint", project.lint_command))
        if command
    ] or ["- No test or lint command is set for this project. Judge by reading the code."]
    return render(
        "verifier",
        task_id=task_id,
        workdir=str(workdir),
        branch=work.branch,
        commit=commit[:12],
        title=quoted(task.title),
        what=quoted(task.what or task.title),
        criteria="\n".join(f"{n}. {quoted(c)}" for n, c in enumerate(criteria, 1)),
        base_branch=project.base_branch,
        diff=quoted(diff_text(project.path, work.base_commit, commit)),
        baseline="\n".join(baseline),
        commands="\n".join(commands),
    )


def start_verifier(
    store: Store,
    config: Config,
    setup: RunnerSetup,
    task_id: str,
    commit: str,
    round_: int,
    attempt: int = 1,
) -> VerifierRun:
    """Start the verifier on `commit` of the task branch, in a fresh throwaway worktree."""
    project = config.projects[store.get_task(task_id).project]
    work = store.get_work(task_id)
    assert work is not None
    path = verify_path(store, task_id, round_)
    if path.exists():  # left over from an interrupted run
        remove(project.path, path)
    add_detached(project.path, path, commit)
    prepare_task_folder(path)
    clear_from_task_folder(path, VERDICT_FILE)  # only this run's verdict counts
    criteria = plan_criteria(store, task_id)
    prompt = build_prompt(store, project, task_id, work, commit, path, criteria)
    runner = setup.runner_for("verifier")
    request = RunRequest(
        role="verifier",
        prompt=prompt,
        workdir=path,
        timeout_s=int(config.limits.worker_run_minutes * 60),
    )
    started = now()
    handle = runner.start(request)
    store.start_job(task_id, "verifier", runner.name, process_of(handle))
    run = ActiveRun(task_id, "verifier", runner.name, handle, started, path)
    return VerifierRun(run, round_, attempt, commit, criteria)


@dataclass
class VerifierOutcome:
    verdict: Verdict | None
    problem: str  # why there's no usable verdict
    log: Path
    failure_kind: str | None = None  # why the run failed, if it did (a FailureKind)


def finish_verifier(store: Store, config: Config, vrun: VerifierRun) -> VerifierOutcome:
    """Record the run, read its verdict, save it as verdict-N.json, and remove the worktree."""
    result, log = finish_run(store, vrun.run)
    text = ""
    if result.ok:  # a run that failed has no verdict to trust
        text = read_from_task_folder(vrun.run.workdir, VERDICT_FILE) or ""
    project = config.projects[store.get_task(vrun.run.task_id).project]
    with contextlib.suppress(WorktreeError):  # the verdict is read; its changes are thrown away
        remove(project.path, vrun.run.workdir)
    verdict, problem = read_verdict(text, vrun.criteria)
    if verdict is None:
        if not result.ok:
            problem = f"{problem}; {describe_failure(result, vrun.run.stop_detail)}"
        return VerifierOutcome(None, problem, log, result.failure_kind)
    saved = {
        "result": "pass" if verdict.passed else "fail",
        "commit": vrun.commit,
        "criteria": verdict.criteria,
        "checks": verdict.checks,
        "notes": verdict.notes,
    }
    target = store.task_dir(vrun.run.task_id) / f"verdict-{vrun.round}.json"
    target.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8", newline="\n")
    return VerifierOutcome(verdict, "", log, result.failure_kind)
