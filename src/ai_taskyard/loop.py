"""The `run` loop (SPEC.md 4 and 6): intake, preflight, planning, worker, checks, close.

Each pass:

1. finished AI runs and test runs are collected, and their tasks move on;
2. the watcher looks at the AI runs still going (watcher.py);
3. the inbox is checked;
4. queued tasks are preflighted, as many as there are free worker slots;
5. tasks that are ready for their next step start it.

AI runs and test runs go on in the background, so one long run never holds up the others.
Only one `run` works on a workspace at a time (see runlock.py).

Failures are handled as SPEC.md 6.7 says. Mechanical ones (a crash, a rate limit, a sign-in
prompt) are handled by code, the same way every time (failures.py). Work failures need a
judgement call: until the orchestrator arrives (M6), plans are made from the task itself and
work failures wait for you, except a first failed evidence check or verifier fail, which go
straight back to the worker with what failed. A task's worktree and logs are always kept, and
`ai-taskyard retry` starts it again.
"""

from __future__ import annotations

import contextlib
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ai_taskyard import failures
from ai_taskyard.baseline import cached_baseline
from ai_taskyard.checks import TestsByCode, check_plan, close_check, evidence_check, judge_tests
from ai_taskyard.config import Config, Project
from ai_taskyard.failures import BACK_TO_WORKER_ON_FIRST_FAIL, NOT_AN_ATTEMPT, Streak
from ai_taskyard.intake.base import accept
from ai_taskyard.intake.folder import FolderAdapter
from ai_taskyard.models import Task
from ai_taskyard.plans import starter_plan
from ai_taskyard.preflight import MIN_FREE_DISK_BYTES, READY, WAIT, RunnerChecks, run_preflight
from ai_taskyard.procs import ShellOutcome, run_shell
from ai_taskyard.redact import printable
from ai_taskyard.roles import ActiveRun, finish_run, read_task, record_interrupted
from ai_taskyard.roles.verifier import VerifierRun, finish_verifier, start_verifier
from ai_taskyard.roles.worker import add_note, finish_worker, start_worker
from ai_taskyard.runners import RunnerConfigError, RunnerSetup, load_runner_setup
from ai_taskyard.runners.base import FailureKind
from ai_taskyard.store import Baseline, InvalidMove, Store, TaskRow, now
from ai_taskyard.taskwork import remove_worktree
from ai_taskyard.watcher import Watch
from ai_taskyard.worktrees import (
    TASK_FOLDER,
    WorktreeError,
    add_detached,
    branch_commit,
    git,
    remove,
)

# States in which a task holds one of the `max_workers` slots. A task leaves the queue only
# when a slot is free (SPEC.md section 5).
ACTIVE_STATES = ("preflight", "planning", "working", "checking", "closing")
_PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}
INBOX_POLL_S = 10  # SPEC.md section 12
RETRY_AFTER_S = 300  # a task waiting for a runner or for limits is tried again after this long
_JOB_WORKTREE = re.compile(r"^T-\d+-(?:verify|tests)-\d+$")


@dataclass
class IntakeReport:
    folder_enabled: bool
    tasks: list[Task] = field(default_factory=list)
    # Each new task's state right after intake, and why, if it waits for your OK.
    states: dict[str, str] = field(default_factory=dict)
    waiting_because: dict[str, str] = field(default_factory=dict)


@dataclass
class Step:
    """Something that happened, for the person watching `run`. `task_id` is empty for news
    about AI Taskyard as a whole, like a paused runner."""

    task_id: str
    text: str


class TestsJob:
    """Tests by code, running in the background in a throwaway worktree of the task branch."""

    def __init__(self, project: Project, path: Path):
        self.project = project
        self.path = path
        self.outcome: ShellOutcome | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        command = self.project.test_command
        assert command
        try:
            timeout = self.project.test_timeout_minutes * 60
            self.outcome = run_shell(command, self.path, timeout, stop=self._stop)
        except Exception as exc:  # never lose the result to a surprise
            self.outcome = ShellOutcome(None, "", 0.0, start_error=f"{type(exc).__name__}: {exc}")

    def is_running(self) -> bool:
        return self._thread.is_alive()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=60)


@dataclass
class Job:
    """Work in progress for a task: a worker run, a verifier run or tests by code."""

    task_id: str
    kind: str  # worker | verifier | tests
    expects: str  # the state the task stays in meanwhile; if you move it, the job is stopped
    worker: ActiveRun | None = None
    verifier: VerifierRun | None = None
    tests: TestsJob | None = None
    round: int = 0
    baseline: Baseline | None = None
    watch: Watch | None = None  # for AI runs

    @property
    def run(self) -> ActiveRun | None:
        """The AI run, for a worker or verifier job."""
        if self.worker:
            return self.worker
        return self.verifier.run if self.verifier else None

    def is_running(self) -> bool:
        if self.run:
            return self.run.handle.is_running()
        assert self.tests is not None
        return self.tests.is_running()

    def stop(self) -> None:
        if self.run:
            self.run.handle.stop()
        elif self.tests:
            self.tests.stop()


class Engine:
    def __init__(
        self,
        store: Store,
        config: Config,
        *,
        setup: RunnerSetup | None = None,
        settle_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        on_step: Callable[[Step], None] | None = None,
        disk_free: Callable[[Path], int] | None = None,
    ):
        self.store = store
        self.config = config
        self.setup = setup or load_runner_setup(config.raw)
        self.settle_seconds = settle_seconds
        self.clock = clock
        self.on_step = on_step
        self.disk_free = disk_free or (lambda path: shutil.disk_usage(path).free)
        self.jobs: dict[str, Job] = {}
        self.steps: list[Step] = []
        self.retry_at: dict[str, float] = {}  # task -> clock time before which it waits
        self.retrying: set[str] = set()  # tasks waiting to try a failed AI run again
        self.verifier_retry: dict[str, tuple[str, int, int]] = {}  # task -> commit, round, try
        self.streaks: dict[tuple[str, str], Streak] = {}  # (task, role) -> failures in a row
        self.disk_problem = ""  # set while the disk is too full for new work

    # --- running ---------------------------------------------------------------------------

    def run_until_idle(
        self, poll_s: float = 0.2, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        """`run --once`: keep going until nothing more can happen without new input.
        A failed run waiting to be tried again (SPEC.md 6.7) is still to happen."""
        self.recover()
        try:
            while True:
                changed = self.tick()
                if changed:
                    continue
                if self.jobs:
                    sleep(poll_s)
                    continue
                wait = self._next_retry_in()
                if wait is None:
                    return
                sleep(max(poll_s, wait))
        except BaseException as exc:
            self.stop_all(_why_stopped(exc))
            raise

    def run_forever(self, sleep: Callable[[float], None] = time.sleep) -> None:
        """`run`: keep going until stopped with Ctrl-C."""
        self.recover()
        try:
            while True:
                if not self.tick():
                    sleep(1.0 if self.jobs else INBOX_POLL_S)
        except BaseException as exc:
            # Never leave AI tools running with nobody watching them.
            self.stop_all(_why_stopped(exc))
            if not isinstance(exc, KeyboardInterrupt):
                raise

    def tick(self) -> int:
        """One pass. Returns how many steps were taken."""
        before = len(self.steps)
        self._collect_finished()
        self._watch_runs()
        self._intake()
        self._check_disk()
        if not self.disk_problem:  # a full disk pauses all new work (SPEC.md 6.7)
            self._preflight_queue()
        self._advance()
        return len(self.steps) - before

    # --- start-up and shutdown -------------------------------------------------------------

    def recover(self) -> None:
        """After a crash or reboot: put back what an earlier run left part-way (SPEC.md 6.7).
        Interrupted AI runs are recorded. A task whose worker was cut short goes back to the
        queue, which counts as an attempt; one whose checks were cut short checks again."""
        for job in self.store.jobs():
            if job.task_id in self.jobs:  # this engine's own, still running
                continue
            if job.kind in ("worker", "verifier"):
                record_interrupted(
                    self.store, job.task_id, job.kind, job.runner or "?", _parse(job.started)
                )
            self.store.end_job(job.task_id)
            why = f"interrupted: AI Taskyard stopped while the {job.kind} was running"
            self._after_interruption(job.task_id, job.kind, why)
        for row in self.store.list_tasks("preflight"):
            self._move(row.id, "queued", "preflight was interrupted; it will run again")
        self._sweep_job_worktrees()

    def stop_all(self, reason: str) -> None:
        """Stop every running job (Ctrl-C). Their tasks are put back as after a crash."""
        for job in list(self.jobs.values()):
            if job.run:
                job.run.stop_reason = FailureKind.INTERRUPTED
                job.run.stop_detail = f"was cut short: {reason}"
            job.stop()
            self._wrap_up_stopped(job)
            self._after_interruption(
                job.task_id, job.kind, f"{reason} while the {job.kind} was running"
            )

    def _after_interruption(self, task_id: str, kind: str, why: str) -> None:
        state = self.store.get_task(task_id).state
        if kind == "worker" and state == "working":
            self._requeue(task_id, why)
        elif state == "checking":
            self.store.add_note(task_id, f"{why}; its checks start again")
            self._say(task_id, f"{why}; its checks start again")

    def _requeue(self, task_id: str, why: str) -> None:
        limit = self.config.limits.max_worker_attempts
        used = self._attempts_used(task_id)
        if used >= limit:
            self._to_you(
                task_id,
                f"{why}. That was the worker's last attempt ({used} of {limit}); its worktree "
                f"and logs are kept. `ai-taskyard retry {task_id}` starts it again.",
            )
        else:
            self._move(
                task_id,
                "queued",
                f"{why}; back in the queue ({used} of {limit} worker attempts used)",
            )

    def _sweep_job_worktrees(self) -> None:
        """Remove verifier and test worktrees an interrupted run left behind."""
        folder = self.store.workspace / "worktrees"
        leftovers = [
            p for p in folder.glob("*") if _JOB_WORKTREE.match(p.name) or p.name.startswith("_")
        ]
        for path in leftovers:
            shutil.rmtree(path, ignore_errors=True)
        if leftovers:
            for project in self.config.projects.values():
                if project.path.is_dir():
                    git(["worktree", "prune"], cwd=project.path)

    # --- collecting finished jobs ----------------------------------------------------------

    def _collect_finished(self) -> None:
        for job in list(self.jobs.values()):
            state = self.store.get_task(job.task_id).state
            if state != job.expects:  # you cancelled or stopped the task meanwhile
                job.stop()
                self._wrap_up_stopped(job)
                self._say(job.task_id, f"stopped the {job.kind}: the task is now {state}")
                continue
            if job.is_running():
                continue
            del self.jobs[job.task_id]
            try:
                if job.kind == "worker":
                    self._worker_done(job)
                elif job.kind == "verifier":
                    self._verifier_done(job)
                else:
                    self._tests_done(job)
            except Exception as exc:  # a surprise must never leave a task stuck
                self._to_you(job.task_id, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}")

    def _wrap_up_stopped(self, job: Job) -> None:
        """Record a stopped job's run and remove its throwaway worktree."""
        self.jobs.pop(job.task_id, None)
        project = self._project(job.task_id)
        if job.worker:
            finish_run(self.store, job.worker)
        elif job.verifier:
            finish_run(self.store, job.verifier.run)
            if project:
                with contextlib.suppress(WorktreeError):
                    remove(project.path, job.verifier.run.workdir)
        elif job.tests:
            self.store.end_job(job.task_id)
            if project:
                with contextlib.suppress(WorktreeError):
                    remove(project.path, job.tests.path)

    def _worker_done(self, job: Job) -> None:
        assert job.worker
        outcome = finish_worker(self.store, job.worker)
        task_id = job.task_id
        if outcome.questions:  # from M6 the orchestrator tries to answer them first
            self._to_you(task_id, f"the worker has questions:\n{outcome.questions}")
        elif outcome.ok:
            failures.succeeded(self._streak(task_id, "worker"))
            self._move(task_id, "checking", "the worker finished; checking its work")
        else:
            self._run_failed(
                task_id, "worker", job.worker.runner_name, outcome.failure_kind, outcome.problem
            )

    def _verifier_done(self, job: Job) -> None:
        assert job.verifier
        vrun = job.verifier
        outcome = finish_verifier(self.store, self.config, vrun)
        task_id = job.task_id
        if outcome.verdict is None:
            if outcome.failure_kind:  # the run itself failed: handled like any run failure
                again = (vrun.commit, vrun.round, vrun.attempt)
                self._run_failed(
                    task_id,
                    "verifier",
                    vrun.run.runner_name,
                    outcome.failure_kind,
                    outcome.problem,
                    again,
                )
                return
            failures.succeeded(self._streak(task_id, "verifier"))
            if vrun.attempt == 1:
                self._say(task_id, f"no usable verdict ({outcome.problem}); asking again")
                self.verifier_retry[task_id] = (vrun.commit, vrun.round, 2)
                return
            self.store.add_check(task_id, vrun.round, "verifier", False, outcome.problem)
            self._to_you(task_id, f"no usable verdict from the verifier, twice: {outcome.problem}")
            return
        failures.succeeded(self._streak(task_id, "verifier"))
        verdict = outcome.verdict
        if not verdict.passed:
            unmet = "; ".join(verdict.failed) or "it reported a fail"
            self.store.add_check(task_id, vrun.round, "verifier", False, f"not met: {unmet}")
            lines = [
                f"- Not met: {item['text']}"
                + (f"\n  Evidence: {item['evidence']}" if item.get("evidence") else "")
                for item in verdict.criteria
                if item["met"] is not True
            ]
            if verdict.notes.strip():
                lines.append(f"\nThe verifier's notes:\n{verdict.notes.strip()}")
            add_note(
                self.store,
                task_id,
                f"The verifier failed round {vrun.round}",
                "\n".join(lines) or "It reported a fail without saying which criterion.",
            )
            self._work_failed(
                task_id,
                "verifier",
                f"the verifier failed the work (verdict-{vrun.round}.json): {unmet}",
            )
            return
        self.store.add_check(task_id, vrun.round, "verifier", True, "every criterion met")
        self._say(task_id, f"the verifier passed the work (verdict-{vrun.round}.json)")
        self._start_tests(task_id, vrun.commit, vrun.round)

    def _tests_done(self, job: Job) -> None:
        assert job.tests and job.tests.outcome is not None
        project = job.tests.project
        self.store.end_job(job.task_id)
        with contextlib.suppress(WorktreeError):
            remove(project.path, job.tests.path)
        result = judge_tests(project, job.tests.outcome, job.baseline)
        self._tests_judged(job.task_id, job.round, result)

    def _tests_judged(self, task_id: str, round_: int, result: TestsByCode) -> None:
        self.store.add_check(task_id, round_, "tests", result.passed, result.detail)
        if not result.passed:
            add_note(self.store, task_id, f"Tests by code failed round {round_}", result.detail)
            self._work_failed(task_id, "tests", f"tests by code: {result.detail}")
        elif self.store.get_task(task_id).risk == "high":
            self._move(
                task_id,
                "awaiting_signoff",
                "passed every check; it's high risk, so it waits for your sign-off",
            )
        else:
            self._move(task_id, "closing", f"tests by code: {result.detail}")

    # --- failure handling (SPEC.md 6.7) -----------------------------------------------------

    def _run_failed(
        self,
        task_id: str,
        role: str,
        runner_name: str,
        kind: str | None,
        problem: str,
        verifier_again: tuple[str, int, int] | None = None,
    ) -> None:
        """A worker or verifier run failed. Mechanical failures are handled by code."""
        kind = kind or FailureKind.CRASH
        if kind == FailureKind.STALLED:  # a work failure: from M6 the orchestrator decides
            self._to_you(task_id, f"the {role} run failed: {problem}")
            return
        decision = failures.after_failure(kind, self._streak(task_id, role), self.clock())
        if decision.action == failures.PAUSE_RUNNER:
            self._pause_runner(runner_name, f"it {decision.why} ({task_id}'s {role} run)")
            self._to_you(
                task_id,
                f"the {role}'s runner {runner_name} {decision.why}, so it's paused for every "
                f"task. Fix it (`ai-taskyard doctor` helps), then `ai-taskyard retry "
                f"{task_id}`.\n{problem}",
            )
        elif decision.action == failures.RETRY:
            limit = self.config.limits.max_worker_attempts
            if role == "worker" and self._attempts_used(task_id) >= limit:
                self._to_you(
                    task_id, f"the worker run failed, and that was its last attempt: {problem}"
                )
                return
            self.retry_at[task_id] = self.clock() + decision.wait_s
            self.retrying.add(task_id)
            if verifier_again:
                self.verifier_retry[task_id] = verifier_again
            first_line = problem.splitlines()[0].rstrip(":") if problem else ""
            self.store.add_note(task_id, f"the {role} {decision.why}: {first_line}")
            self._say(task_id, f"the {role} {decision.why} ({first_line})")
        else:
            self._to_you(task_id, f"the {role} {decision.why}: {problem}")

    def _work_failed(self, task_id: str, check: str, reason: str) -> None:
        """A check failed the work. A first failed evidence check or verifier fail goes straight
        back to the worker with what failed (it's in notes.md); anything else waits for you
        until the orchestrator (M6) can decide."""
        if check in BACK_TO_WORKER_ON_FIRST_FAIL:
            limit = self.config.limits.max_worker_attempts
            used = self._attempts_used(task_id)
            if self.store.failed_checks(task_id, check) > 1:
                reason += "; it failed this check before"
            elif used >= limit:
                reason += f"; the worker has used up its attempts ({used} of {limit})"
            else:
                self._move(
                    task_id,
                    "working",
                    f"{reason}; back to the worker with what failed (attempt {used + 1} of "
                    f"{limit})",
                )
                return
        self._to_you(task_id, reason)

    def _pause_runner(self, name: str, reason: str) -> None:
        if name not in self.store.paused_runners():
            self.store.pause_runner(name, reason)
            self._say("", f"paused runner {name}: {reason}. Tasks that use it wait for you.")

    def _attempts_used(self, task_id: str) -> int:
        return self.store.worker_attempts(task_id, NOT_AN_ATTEMPT)

    def _streak(self, task_id: str, role: str) -> Streak:
        return self.streaks.setdefault((task_id, role), Streak())

    def _next_retry_in(self) -> float | None:
        """Seconds until the next failed run is tried again; None if none is waiting."""
        waits = [self.retry_at.get(task_id, 0) - self.clock() for task_id in self.retrying]
        return min(waits) if waits else None

    def _forget_retries(self, task_id: str) -> None:
        """The task has left working and checking: what it was waiting to retry is over."""
        if task_id in self.retrying:
            self.retrying.discard(task_id)
            self.retry_at.pop(task_id, None)
        self.verifier_retry.pop(task_id, None)
        self.streaks.pop((task_id, "worker"), None)
        self.streaks.pop((task_id, "verifier"), None)

    # --- the watcher (SPEC.md 6.6) ----------------------------------------------------------

    def _watch_runs(self) -> None:
        """Stop AI runs that are stuck at a prompt or have stalled. Their failure is handled
        when they're collected."""
        for job in list(self.jobs.values()):
            run, watch = job.run, job.watch
            if run is None or watch is None or not run.handle.is_running():
                continue
            alarm = watch.check(self.clock())
            if alarm is None:
                continue
            run.stop_reason, run.stop_detail = alarm.kind, alarm.detail
            self.store.add_note(job.task_id, f"watcher: the {job.kind} {alarm.detail}; stopped it")
            self._say(job.task_id, f"watcher: the {job.kind} {alarm.detail}; stopping it")
            run.handle.stop()

    def _check_disk(self) -> None:
        """A disk too full for new work pauses it all (SPEC.md 6.7); running jobs carry on."""
        try:
            free = self.disk_free(self.store.workspace)
        except OSError:
            return
        if free < MIN_FREE_DISK_BYTES:
            if not self.disk_problem:
                self.disk_problem = (
                    f"only {free / 1024**3:.1f} GB free on the workspace's disk (need 1 GB)"
                )
                self._say("", f"new work is paused: {self.disk_problem}")
        elif self.disk_problem:
            self.disk_problem = ""
            self._say("", "there's enough disk space again; new work goes on")

    # --- intake and preflight --------------------------------------------------------------

    def _intake(self) -> None:
        report = run_intake(self.store, self.config, settle_seconds=self.settle_seconds)
        for task in report.tasks:
            state = report.states[task.id]
            why = report.waiting_because.get(task.id)
            self._say(
                task.id, f"new from the inbox: {task.title} ({state}{': ' + why if why else ''})"
            )

    def _preflight_queue(self) -> None:
        slots = free_slots(self.store, self.config)
        if slots <= 0:
            return
        checks = RunnerChecks(self.setup)
        for row in next_in_queue(self.store):
            if slots <= 0:
                break
            if self._waiting(row.id):
                continue
            try:
                result = run_preflight(
                    self.store,
                    self.config,
                    row.id,
                    runner_checks=checks,
                    disk_free=self.disk_free,
                )
            except InvalidMove:  # you changed the task meanwhile
                state = self.store.get_task(row.id).state
                self._say(row.id, f"left as {state}: it was changed meanwhile")
                continue
            self._say(row.id, f"preflight: {result.next_state}: {result.reason}")
            if result.next_state == READY:
                slots -= 1
            elif result.next_state == WAIT:
                self.retry_at[row.id] = self.clock() + RETRY_AFTER_S

    # --- moving tasks on -------------------------------------------------------------------

    def _advance(self) -> None:
        for row in self.store.list_tasks():
            if row.state not in ("working", "checking"):
                self._forget_retries(row.id)
            if row.id in self.jobs or self._waiting(row.id):
                continue
            try:
                if row.state == "planning":
                    self._plan_and_start(row)
                elif row.state == "working":  # a retry, a check sent it back, or you did
                    if self._ready_to_start(row.id, "worker"):
                        self._start_worker(row.id)
                elif row.state == "checking":
                    again = self.verifier_retry.get(row.id)
                    if again is None:
                        self._start_checks(row)
                    elif self._ready_to_start(row.id, "verifier"):
                        self._start_verifier(row.id, *again)
                elif row.state == "closing":
                    self._close(row)
            except Exception as exc:  # a surprise must never leave a task stuck
                self._to_you(row.id, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}")

    def _plan_and_start(self, row: TaskRow) -> None:
        plan_path = self.store.task_dir(row.id) / "plan.md"
        task = read_task(self.store, row.id)
        if not plan_path.is_file():
            risk = row.risk or "normal"
            if row.risk is None:
                self.store.set_risk(row.id, risk, "no risk level was given; normal by default")
            plan_path.write_text(starter_plan(task, risk), encoding="utf-8", newline="\n")
        problems = check_plan(plan_path.read_text(encoding="utf-8"), task).problems
        if problems:
            self._move(row.id, "needs_you", "the plan check failed: " + "; ".join(problems))
            return
        if self._ready_to_start(row.id, "worker") and self._move(
            row.id, "working", "plan checked; starting the worker"
        ):
            self._start_worker(row.id)

    def _ready_to_start(self, task_id: str, role: str) -> bool:
        """The re-check before an AI run starts (SPEC.md 6.3 and 6.7): the runner isn't
        paused, the disk has room, and for the worker, attempts and daily limits are left."""
        try:
            runner = self.setup.runner_for(role)
        except RunnerConfigError as exc:
            self._to_you(task_id, str(exc))
            return False
        paused = self.store.paused_runners().get(runner.name)
        if paused:
            self._to_you(
                task_id,
                f"the {role}'s runner {runner.name} is paused: {paused.reason}. Fix it, then "
                f"`ai-taskyard retry {task_id}`.",
            )
            return False
        if self.disk_problem:
            self._to_you(
                task_id,
                f"{self.disk_problem}. Free some space, then `ai-taskyard retry {task_id}`.",
            )
            return False
        if role != "worker":
            return True
        limit = self.config.limits.max_worker_attempts
        used = self._attempts_used(task_id)
        if used >= limit:
            self._to_you(
                task_id,
                f"the worker has used up its attempts ({used} of {limit}, max_worker_attempts). "
                f"`ai-taskyard retry {task_id}` starts the count again.",
            )
            return False
        problem = ""
        check = runner.check()
        if not check.ok:
            problem = f"the worker's runner {runner.name} isn't answering ({check.message})"
        usage = self.store.usage_on(now().date())
        limits = self.config.limits
        if usage.runs >= limits.daily_max_runs:
            problem = f"today's limit of {limits.daily_max_runs} AI runs is used up"
        elif usage.runtime_s / 3600 >= limits.daily_max_runtime_hours:
            problem = f"today's limit of {limits.daily_max_runtime_hours:g} AI hours is used up"
        if problem:
            self.retrying.discard(task_id)  # waiting for a runner or limits, not for a retry
            self.retry_at[task_id] = self.clock() + RETRY_AFTER_S
            self._say(task_id, f"waiting: {problem}; will try again in {RETRY_AFTER_S // 60} min")
            return False
        return True

    def _start_worker(self, task_id: str) -> None:
        attempt = self._attempts_used(task_id) + 1
        try:
            run = start_worker(self.store, self.config, self.setup, task_id)
        except (WorktreeError, RunnerConfigError) as exc:
            self._to_you(task_id, f"the worker couldn't start: {exc}")
            return
        self._job_started(Job(task_id, "worker", "working", worker=run))
        limit = self.config.limits.max_worker_attempts
        self._say(
            task_id,
            f"worker started ({run.runner_name}, attempt {attempt} of {limit}) in {run.workdir}",
        )

    def _start_checks(self, row: TaskRow) -> None:
        """Evidence check, then the verifier (which leads on to tests by code)."""
        project = self.config.projects[row.project]
        work = self.store.get_work(row.id)
        if work is None:
            self._to_you(row.id, "the task has no worktree to check")
            return
        head = branch_commit(project.path, work.branch)
        if head is None:
            self._to_you(row.id, f"branch {work.branch} is gone")
            return
        round_ = self.store.latest_round(row.id) + 1
        report = work.worktree / TASK_FOLDER / "report.md"
        report_text = (
            report.read_text(encoding="utf-8", errors="replace") if report.is_file() else ""
        )
        evidence = evidence_check(project, work.base_commit, head, report_text)
        if evidence.high_risk_paths and row.risk != "high":
            touched = ", ".join(evidence.high_risk_paths[:5])
            self.store.set_risk(row.id, "high", f"the change touches high-risk paths: {touched}")
            self._say(row.id, f"risk raised to high: the change touches {touched}")
        detail = "; ".join(evidence.problems) or "report, commits and changed files look right"
        self.store.add_check(row.id, round_, "evidence", evidence.ok, detail)
        if not evidence.ok:
            problems = "\n".join(f"- {problem}" for problem in evidence.problems)
            add_note(self.store, row.id, f"The evidence check failed round {round_}", problems)
            self._work_failed(row.id, "evidence", f"the evidence check failed: {detail}")
            return
        self._say(row.id, f"evidence check passed (round {round_})")
        if self._ready_to_start(row.id, "verifier"):
            self._start_verifier(row.id, head, round_)

    def _start_verifier(self, task_id: str, commit: str, round_: int, attempt: int = 1) -> None:
        try:
            vrun = start_verifier(
                self.store, self.config, self.setup, task_id, commit, round_, attempt
            )
        except (WorktreeError, RunnerConfigError) as exc:
            self._to_you(task_id, f"the verifier couldn't start: {exc}")
            return
        self._job_started(Job(task_id, "verifier", "checking", verifier=vrun, round=round_))
        self._say(task_id, f"verifier started ({vrun.run.runner_name})")

    def _job_started(self, job: Job) -> None:
        self.retrying.discard(job.task_id)
        self.retry_at.pop(job.task_id, None)
        self.verifier_retry.pop(job.task_id, None)
        run = job.run
        runner = self.setup.runners.get(run.runner_name) if run else None
        if run and runner:
            job.watch = Watch(
                run.handle,
                runner,
                run.workdir,
                started=self.clock(),
                startup_s=self.config.limits.worker_startup_seconds,
            )
        self.jobs[job.task_id] = job

    def _start_tests(self, task_id: str, commit: str, round_: int) -> None:
        project = self._project(task_id)
        work = self.store.get_work(task_id)
        assert project is not None and work is not None
        if not project.test_command:
            self._tests_judged(
                task_id, round_, TestsByCode(True, "no test command is set for this project")
            )
            return
        path = self.store.workspace / "worktrees" / f"{task_id}-tests-{round_}"
        try:
            if path.exists():
                remove(project.path, path)
            add_detached(project.path, path, commit)
        except WorktreeError as exc:
            self._to_you(task_id, f"tests by code couldn't start: {exc}")
            return
        baseline = cached_baseline(self.store, project, work.base_commit)
        self.store.start_job(task_id, "tests")
        self.jobs[task_id] = Job(
            task_id,
            "tests",
            "checking",
            tests=TestsJob(project, path),
            round=round_,
            baseline=baseline,
        )
        self._say(task_id, f"tests by code started: {project.test_command}")

    def _close(self, row: TaskRow) -> None:
        work = self.store.get_work(row.id)
        questions = work.worktree / TASK_FOLDER / "questions.md" if work else None
        open_questions = bool(
            questions and questions.is_file() and questions.read_text(encoding="utf-8").strip()
        )
        missing = close_check(self.store, row.id, open_questions)
        if missing:
            self._move(row.id, missing[0].back_to, f"close check: {missing[0].what}")
            return
        project = self._project(row.id)
        if project:
            with contextlib.suppress(WorktreeError):
                remove_worktree(self.store, project, row.id)
        branch = work.branch if work else "its branch"
        self._move(row.id, "done", f"{branch} is ready for you to review and merge")

    # --- helpers -----------------------------------------------------------------------------

    def _project(self, task_id: str) -> Project | None:
        return self.config.projects.get(self.store.get_task(task_id).project)

    def _waiting(self, task_id: str) -> bool:
        return self.retry_at.get(task_id, 0) > self.clock()

    def _move(self, task_id: str, to_state: str, reason: str) -> bool:
        try:
            self.store.set_state(task_id, to_state, reason)
        except InvalidMove:
            state = self.store.get_task(task_id).state
            self._say(task_id, f"left as {state}: it was changed meanwhile")
            return False
        self._say(task_id, f"{to_state}: {reason}")
        return True

    def _to_you(self, task_id: str, reason: str) -> None:
        """Hand the task to you, with the reason. Its worktree and logs are kept."""
        self.retrying.discard(task_id)
        self.verifier_retry.pop(task_id, None)
        self._move(task_id, "needs_you", reason)

    def _say(self, task_id: str, text: str) -> None:
        step = Step(task_id, printable(text))
        self.steps.append(step)
        if self.on_step:
            self.on_step(step)


def _why_stopped(exc: BaseException) -> str:
    if isinstance(exc, KeyboardInterrupt):
        return "AI Taskyard was stopped (Ctrl-C)"
    return f"AI Taskyard hit an error ({type(exc).__name__}: {exc})"


def _parse(stamp: str) -> datetime:
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return now()


# --- parts used on their own -------------------------------------------------------------------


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


def free_slots(store: Store, config: Config) -> int:
    active = sum(len(store.list_tasks(state)) for state in ACTIVE_STATES)
    return max(0, int(config.limits.max_workers) - active)


def next_in_queue(store: Store) -> list[TaskRow]:
    """Queued tasks in the order they leave the queue: high priority first, then oldest."""
    rows = store.list_tasks("queued")
    return sorted(rows, key=lambda row: _PRIORITY_ORDER.get(row.priority, 1))  # stable: oldest
