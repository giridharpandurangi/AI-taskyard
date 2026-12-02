"""The `run` loop (SPEC.md 4 and 6): intake, preflight, planning, worker, checks, close.

Each pass:

1. finished AI runs and test runs are collected, and their tasks move on;
2. the inbox is checked;
3. queued tasks are preflighted, as many as there are free worker slots;
4. tasks that are ready for their next step start it.

AI runs and test runs go on in the background, so one long run never holds up the others.
Only one `run` works on a workspace at a time (see runlock.py).

Until the orchestrator (M6) and failure handling (M5) arrive, plans are made from the task
itself, and any failure moves the task to `needs_you` with the reason. Its worktree and logs
are kept, and `ai-taskyard retry` starts it again.
"""

from __future__ import annotations

import contextlib
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ai_taskyard.baseline import cached_baseline
from ai_taskyard.checks import TestsByCode, check_plan, close_check, evidence_check, judge_tests
from ai_taskyard.config import Config, Project
from ai_taskyard.intake.base import accept
from ai_taskyard.intake.folder import FolderAdapter
from ai_taskyard.models import Task
from ai_taskyard.plans import starter_plan
from ai_taskyard.preflight import READY, WAIT, RunnerChecks, run_preflight
from ai_taskyard.procs import ShellOutcome, run_shell
from ai_taskyard.roles import ActiveRun, finish_run, read_task
from ai_taskyard.roles.verifier import VerifierRun, finish_verifier, start_verifier
from ai_taskyard.roles.worker import add_note, finish_worker, start_worker
from ai_taskyard.runners import RunnerConfigError, RunnerSetup, load_runner_setup
from ai_taskyard.store import Baseline, InvalidMove, Store, TaskRow, now
from ai_taskyard.taskwork import remove_worktree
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
    """Something that happened to a task, for the person watching `run`."""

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

    def is_running(self) -> bool:
        if self.worker:
            return self.worker.handle.is_running()
        if self.verifier:
            return self.verifier.run.handle.is_running()
        assert self.tests is not None
        return self.tests.is_running()

    def stop(self) -> None:
        if self.worker:
            self.worker.handle.stop()
        elif self.verifier:
            self.verifier.run.handle.stop()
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
    ):
        self.store = store
        self.config = config
        self.setup = setup or load_runner_setup(config.raw)
        self.settle_seconds = settle_seconds
        self.clock = clock
        self.on_step = on_step
        self.jobs: dict[str, Job] = {}
        self.steps: list[Step] = []
        self.retry_at: dict[str, float] = {}  # task -> clock time before which it waits

    # --- running ---------------------------------------------------------------------------

    def run_until_idle(
        self, poll_s: float = 0.2, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        """`run --once`: keep going until nothing more can happen without new input."""
        self.recover()
        try:
            while True:
                changed = self.tick()
                if not self.jobs and not changed:
                    return
                if not changed:
                    sleep(poll_s)
        except KeyboardInterrupt:
            self.stop_all("AI Taskyard was stopped (Ctrl-C)")
            raise

    def run_forever(self, sleep: Callable[[float], None] = time.sleep) -> None:
        """`run`: keep going until stopped with Ctrl-C."""
        self.recover()
        try:
            while True:
                if not self.tick():
                    sleep(1.0 if self.jobs else INBOX_POLL_S)
        except KeyboardInterrupt:
            self.stop_all("AI Taskyard was stopped (Ctrl-C)")

    def tick(self) -> int:
        """One pass. Returns how many steps were taken."""
        before = len(self.steps)
        self._collect_finished()
        self._intake()
        self._preflight_queue()
        self._advance()
        return len(self.steps) - before

    # --- start-up and shutdown -------------------------------------------------------------

    def recover(self) -> None:
        """After a crash or reboot: put back what an earlier run left part-way."""
        for task_id, kind, _ in self.store.jobs():
            self.store.end_job(task_id)
            state = self.store.get_task(task_id).state
            if state in ("working", "checking"):
                self._move(
                    task_id,
                    "needs_you",
                    f"interrupted: AI Taskyard stopped while the {kind} was running. Its "
                    f"worktree and logs are kept; `ai-taskyard retry {task_id}` starts it again.",
                )
        for row in self.store.list_tasks("preflight"):
            self._move(row.id, "queued", "preflight was interrupted; it will run again")
        self._sweep_job_worktrees()

    def stop_all(self, reason: str) -> None:
        """Stop every running job; their tasks move to needs_you."""
        for job in list(self.jobs.values()):
            job.stop()
            self._wrap_up_stopped(job)
            self._move(
                job.task_id,
                "needs_you",
                f"{reason} while the {job.kind} was running. Its worktree and logs are kept; "
                f"`ai-taskyard retry {job.task_id}` starts it again.",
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
                self._fail(job.task_id, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}")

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
        if outcome.questions:
            self._fail(job.task_id, f"the worker has questions:\n{outcome.questions}")
        elif not outcome.ok:
            self._fail(job.task_id, f"the worker run failed: {outcome.problem}")
        else:
            self._move(job.task_id, "checking", "the worker finished; checking its work")

    def _verifier_done(self, job: Job) -> None:
        assert job.verifier
        vrun = job.verifier
        outcome = finish_verifier(self.store, self.config, vrun)
        task_id = job.task_id
        if outcome.verdict is None:
            if vrun.attempt == 1:
                self._say(task_id, f"no usable verdict ({outcome.problem}); asking again")
                self._start_verifier(task_id, vrun.commit, vrun.round, attempt=2)
                return
            self.store.add_check(task_id, vrun.round, "verifier", False, outcome.problem)
            self._fail(task_id, f"no usable verdict from the verifier, twice: {outcome.problem}")
            return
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
            self._fail(
                task_id, f"the verifier failed the work (verdict-{vrun.round}.json): {unmet}"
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
            self._fail(task_id, f"tests by code: {result.detail}")
        elif self.store.get_task(task_id).risk == "high":
            self._move(
                task_id,
                "awaiting_signoff",
                "passed every check; it's high risk, so it waits for your sign-off",
            )
        else:
            self._move(task_id, "closing", f"tests by code: {result.detail}")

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
            result = run_preflight(self.store, self.config, row.id, runner_checks=checks)
            self._say(row.id, f"preflight: {result.next_state}: {result.reason}")
            if result.next_state == READY:
                slots -= 1
            elif result.next_state == WAIT:
                self.retry_at[row.id] = self.clock() + RETRY_AFTER_S

    # --- moving tasks on -------------------------------------------------------------------

    def _advance(self) -> None:
        for row in self.store.list_tasks():
            if row.id in self.jobs or self._waiting(row.id):
                continue
            try:
                if row.state == "planning":
                    self._plan_and_start(row)
                elif row.state == "working":  # e.g. you sent it back with notes
                    if self._ready_to_start_worker(row.id):
                        self._start_worker(row.id)
                elif row.state == "checking":
                    self._start_checks(row)
                elif row.state == "closing":
                    self._close(row)
            except Exception as exc:  # a surprise must never leave a task stuck
                self._fail(row.id, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}")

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
        if self._ready_to_start_worker(row.id) and self._move(
            row.id, "working", "plan checked; starting the worker"
        ):
            self._start_worker(row.id)

    def _ready_to_start_worker(self, task_id: str) -> bool:
        """The re-check before every worker start (SPEC.md 6.3): runner and daily limits."""
        try:
            runner = self.setup.runner_for("worker")
        except RunnerConfigError as exc:
            self._fail(task_id, str(exc))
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
            self.retry_at[task_id] = self.clock() + RETRY_AFTER_S
            self._say(task_id, f"waiting: {problem}; will try again in {RETRY_AFTER_S // 60} min")
            return False
        return True

    def _start_worker(self, task_id: str) -> None:
        try:
            run = start_worker(self.store, self.config, self.setup, task_id)
        except (WorktreeError, RunnerConfigError) as exc:
            self._fail(task_id, f"the worker couldn't start: {exc}")
            return
        self.jobs[task_id] = Job(task_id, "worker", "working", worker=run)
        self._say(task_id, f"worker started ({run.runner_name}) in {run.workdir}")

    def _start_checks(self, row: TaskRow) -> None:
        """Evidence check, then the verifier (which leads on to tests by code)."""
        project = self.config.projects[row.project]
        work = self.store.get_work(row.id)
        if work is None:
            self._fail(row.id, "the task has no worktree to check")
            return
        head = branch_commit(project.path, work.branch)
        if head is None:
            self._fail(row.id, f"branch {work.branch} is gone")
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
            self._fail(row.id, f"the evidence check failed: {detail}")
            return
        self._say(row.id, f"evidence check passed (round {round_})")
        self._start_verifier(row.id, head, round_)

    def _start_verifier(self, task_id: str, commit: str, round_: int, attempt: int = 1) -> None:
        try:
            vrun = start_verifier(
                self.store, self.config, self.setup, task_id, commit, round_, attempt
            )
        except (WorktreeError, RunnerConfigError) as exc:
            self._fail(task_id, f"the verifier couldn't start: {exc}")
            return
        self.jobs[task_id] = Job(task_id, "verifier", "checking", verifier=vrun, round=round_)
        self._say(task_id, f"verifier started ({vrun.run.runner_name})")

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
            self._fail(task_id, f"tests by code couldn't start: {exc}")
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

    def _fail(self, task_id: str, reason: str) -> None:
        """Until failure handling (M5), every failure waits for you, with its reason."""
        self._move(task_id, "needs_you", reason)

    def _say(self, task_id: str, text: str) -> None:
        step = Step(task_id, text)
        self.steps.append(step)
        if self.on_step:
            self.on_step(step)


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
