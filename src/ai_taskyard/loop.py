"""The `run` loop (SPEC.md 4 and 6): intake, preflight, planning, worker, checks, close.

Each pass:

1. finished AI runs, test runs and orchestrator calls are collected, and their tasks move on;
2. the watcher looks at the AI runs still going (watcher.py);
3. the inbox is checked;
4. queued tasks are preflighted, as many as there are free worker slots;
5. tasks that are ready for their next step start it;
6. if the orchestrator is free, it takes the next batch from the decision queue.

AI runs and test runs go on in the background, so one long run never holds up the others.
Only one `run` works on a workspace at a time (see runlock.py).

Judgement calls go to the orchestrator through the decision queue (decisions.py): a task's
plan, a worker's questions, work failures, stalled workers and check-ins. Mechanical failures
(a crash, a rate limit, a sign-in prompt) are handled by code, the same way every time
(failures.py). A task the orchestrator splits into child tasks waits while they run one after
another, then its whole change is checked. A task's worktree and logs are always kept, and
`ai-taskyard retry` starts it again.
"""

from __future__ import annotations

import contextlib
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ai_taskyard import decisions, failures
from ai_taskyard.baseline import cached_baseline
from ai_taskyard.checks import (
    SPLIT_ALLOWED,
    SPLIT_DONE,
    SPLIT_IS_CHILD,
    Plan,
    TestsByCode,
    check_plan,
    close_check,
    evidence_check,
    judge_tests,
    parse_plan,
    set_plan_risk,
)
from ai_taskyard.config import Config, Project
from ai_taskyard.dailylog import DailyLog
from ai_taskyard.decisions import (
    CHECKIN,
    FAILURE,
    MODE_FAILURE,
    MODE_PLAN,
    MODE_QUESTION,
    MODE_RUNNING,
    PLAN,
    PLAN_FIX,
    QUESTION,
    STALLED,
    WHILE_RUNNING,
    Group,
)
from ai_taskyard.failures import BACK_TO_WORKER_ON_FIRST_FAIL, NOT_AN_ATTEMPT, Streak
from ai_taskyard.intake.base import Intake, IntakeReport, source_label
from ai_taskyard.intake.folder import CHECK_EVERY_S
from ai_taskyard.intake.split import Splitter
from ai_taskyard.learning import Learner
from ai_taskyard.preflight import MIN_FREE_DISK_BYTES, READY, WAIT, RunnerChecks, run_preflight
from ai_taskyard.procs import ShellOutcome, run_shell, stop_left_behind
from ai_taskyard.redact import printable
from ai_taskyard.risk import high_risk_reason, planned_risk
from ai_taskyard.roles import ActiveRun, finish_run, read_task, read_task_file, record_interrupted
from ai_taskyard.roles.orchestrator import (
    Decision,
    OrchestratorCall,
    finish_orchestrator,
    start_orchestrator,
)
from ai_taskyard.roles.verifier import VerifierRun, finish_verifier, start_verifier
from ai_taskyard.roles.worker import (
    add_note,
    add_questions,
    answer_questions,
    finish_worker,
    start_worker,
    worker_runner,
)
from ai_taskyard.runners import RunnerConfigError, RunnerSetup, load_runner_setup
from ai_taskyard.runners.base import FailureKind
from ai_taskyard.status import RUN_STARTED, RUN_STOPPED, WATCHER_RAN
from ai_taskyard.store import Baseline, InvalidMove, Store, TaskRow, TaskWork, now
from ai_taskyard.taskwork import (
    ensure_worktree,
    remove_worktree,
    task_branch,
    task_worktree_path,
)
from ai_taskyard.watcher import CHECKIN_EVERY_S, Watch
from ai_taskyard.worktrees import (
    WorktreeError,
    add_detached,
    add_on_new_branch,
    branch_commit,
    fast_forward,
    git,
    is_ancestor,
    move_branch,
    prepare_task_folder,
    read_from_task_folder,
    remove,
    write_to_task_folder,
)

# States in which a task holds one of the `max_workers` slots. A task leaves the queue only
# when a slot is free (SPEC.md section 5). A task waiting for its child tasks holds none.
ACTIVE_STATES = ("preflight", "planning", "working", "checking", "closing")
_PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}
INBOX_POLL_S = CHECK_EVERY_S  # how long `run` sleeps when there's nothing to do
RETRY_AFTER_S = 300  # a task waiting for a runner or for limits is tried again after this long
HEARTBEAT_S = 60  # how often `run` records that its watcher looked, for `status`
UNUSABLE_TRIES = 2  # an item the orchestrator answers unusably this often goes to you
MAX_ANSWERS = 3  # rounds of a worker's questions the orchestrator answers before you're asked
_JOB_WORKTREE = re.compile(
    r"^(?:T-\d+-(?:verify|tests)-\d+|orchestrator-\d+|librarian-\d+|factcheck-\d+|splitter-\d+)$"
)

# What a task's history says while it waits for the orchestrator.
_WAITING_FOR = {
    PLAN: "to plan the task",
    PLAN_FIX: "to fix the plan",
    QUESTION: "to answer the worker's questions",
    FAILURE: "to decide what to do after a failure",
    STALLED: "about a worker that seems stalled",
    CHECKIN: "to check in on the running worker",
}
# The states a task can be in for each kind of decision to still apply.
_STATES_FOR = {
    MODE_PLAN: ("planning",),
    MODE_QUESTION: ("working",),
    MODE_FAILURE: ("checking", "working"),
    MODE_RUNNING: ("working",),
}


class StopSignal(KeyboardInterrupt):
    """The system asked `run` to stop (SIGTERM, as a service manager sends): stop like Ctrl-C."""


@dataclass
class Step:
    """Something that happened, for the person watching `run`. `task_id` is empty for news
    about AI Taskyard as a whole, like a paused runner or an orchestrator call."""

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
    # Set when the orchestrator stops a running worker: restart it with this guidance, or
    # hand the task to you with this summary.
    redirect: str | None = None
    halt: str | None = None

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
        self.intake = Intake(store, config, settle_seconds=settle_seconds, clock=clock)
        # The orchestrator: one call at a time (SPEC.md 6.4).
        self.call: OrchestratorCall | None = None
        self.call_watch: Watch | None = None
        self.call_streak = Streak()
        self.call_retry_at = 0.0  # no new call before this clock time (after a failed one)
        # The librarian, after tasks end: one learning run at a time (SPEC.md 6.9).
        self.learner = Learner(
            store, config, self.setup, clock=clock, say=self._say, pause_runner=self._pause_runner
        )
        # The splitter, for inputs that may ask for several things: one run at a time (6.1).
        self.splitter = Splitter(
            store, config, self.setup, clock=clock, say=self._say, pause_runner=self._pause_runner
        )
        # The daily log (SPEC.md 6.10), and what `status` reads about this run.
        self.daily = DailyLog(store, config, clock=clock)
        self.daily_problem = ""  # the last problem writing it, said once
        self.next_heartbeat = 0.0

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
                if self._busy():
                    sleep(poll_s)
                    continue
                wait = self._next_retry_in()
                if wait is None:
                    return
                sleep(max(poll_s, wait))
        except BaseException as exc:
            self.stop_all(_why_stopped(exc))
            raise
        finally:
            self._stopped()

    def run_forever(self, sleep: Callable[[float], None] = time.sleep) -> None:
        """`run`: keep going until stopped with Ctrl-C."""
        self.recover()
        try:
            while True:
                if not self.tick():
                    sleep(1.0 if self._busy() else INBOX_POLL_S)
        except BaseException as exc:
            # Never leave AI tools running with nobody watching them.
            self.stop_all(_why_stopped(exc))
            if not isinstance(exc, KeyboardInterrupt):
                raise
        finally:
            self._stopped()

    def _busy(self) -> bool:
        """An AI run or test run is going: look again soon."""
        return bool(self.jobs or self.call or self.learner.busy or self.splitter.busy)

    def tick(self) -> int:
        """One pass. Returns how many steps were taken."""
        before = len(self.steps)
        self._collect_finished()
        self._watch_runs()
        self._intake()
        self._check_disk()
        self.splitter.tick(self.disk_problem)
        if not self.disk_problem:  # a full disk pauses all new work (SPEC.md 6.7)
            self._preflight_queue()
        self._advance()
        self._run_decisions()
        self.learner.tick(self.disk_problem)
        self._heartbeat()
        self._keep_daily_log(self.daily.tick)
        return len(self.steps) - before

    # --- start-up and shutdown -------------------------------------------------------------

    def recover(self) -> None:
        """After a crash or reboot: put back what an earlier run left part-way (SPEC.md 6.7).
        Interrupted AI runs are recorded. A task whose worker was cut short goes back to the
        queue, which counts as an attempt; one whose checks were cut short checks again; an
        orchestrator call that was cut short is made again."""
        self.store.set_meta(RUN_STARTED, now().isoformat())
        for job in self.store.jobs():
            if job.task_id in self.jobs:  # this engine's own, still running
                continue
            if stop_left_behind(job.pid, job.pid_started):  # it would go on writing
                said = f"stopped the {job.kind} that was left running (process {job.pid})"
                self.store.add_note(job.task_id, said)
                self._say(job.task_id, said)
            if job.kind in ("worker", "verifier"):
                record_interrupted(
                    self.store, job.task_id, job.kind, job.runner or "?", _parse(job.started)
                )
            self.store.end_job(job.task_id)
            why = f"interrupted: AI Taskyard stopped while the {job.kind} was running"
            self._after_interruption(job.task_id, job.kind, why)
        for row in self.store.list_tasks("preflight"):
            self._move(row.id, "queued", "preflight was interrupted; it will run again")
        if self.call is None:
            self._recover_decisions()
        self.learner.recover()
        self.splitter.recover()
        self._sweep_job_worktrees()

    def _recover_decisions(self) -> None:
        taken = self.store.decisions("taken")
        calls = {item.call: item for item in taken}
        try:
            runner = self.setup.runner_for("orchestrator").name
        except RunnerConfigError:
            runner = "?"
        for item in calls.values():
            started = _parse(item.taken_at or item.created)
            self.store.record_run(
                task_id=None,
                role="orchestrator",
                runner=runner,
                started=started,
                duration_s=round(max(0.0, (now() - started).total_seconds()), 1),
                exit_code=None,
                failure_kind=FailureKind.INTERRUPTED,
                cost=None,
            )
        for item in taken:
            self.store.release_decision(item.seq)
        for task_id in dict.fromkeys(item.task_id for item in taken):
            self.store.add_note(
                task_id,
                "interrupted: AI Taskyard stopped while the orchestrator was deciding for it; "
                "it's asked again",
            )
        if calls:
            self._say(
                "", "an orchestrator call was cut short when AI Taskyard stopped; it's made again"
            )
        # No worker is running now, so check-ins and stall reports are over.
        for item in self.store.decisions("waiting"):
            if item.kind in WHILE_RUNNING:
                why = "AI Taskyard stopped, so the worker run it was about has ended"
                self.store.finish_decision(item.seq, "dropped", why)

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
        if self.call is not None:
            call, self.call, self.call_watch = self.call, None, None
            call.run.stop_reason = FailureKind.INTERRUPTED
            call.run.stop_detail = f"was cut short: {reason}"
            call.run.handle.stop()
            with contextlib.suppress(Exception):
                finish_orchestrator(self.store, call)
            for group in call.groups:
                self._release(group)
        self.learner.stop(reason)
        self.splitter.stop(reason)

    def _stopped(self) -> None:
        """The run loop is ending: bring the daily log up to date, and say `run` stopped."""
        self._keep_daily_log(self.daily.update)
        with contextlib.suppress(Exception):
            self.store.set_meta(RUN_STOPPED, now().isoformat())

    def _heartbeat(self) -> None:
        """Once a minute, record that the watcher looked, and when each job last showed
        activity, for `ai-taskyard status`."""
        clock = self.clock()
        if clock < self.next_heartbeat:
            return
        self.next_heartbeat = clock + HEARTBEAT_S
        wall = now()
        self.store.set_meta(WATCHER_RAN, wall.isoformat())
        for job in self.jobs.values():
            if job.watch is not None:
                quiet = max(0.0, clock - job.watch.last_active)
                self.store.set_job_activity(job.task_id, wall - timedelta(seconds=quiet))

    def _keep_daily_log(self, step: Callable[[], bool]) -> None:
        """Write the daily log. A problem with it never stops the work; it's said once."""
        try:
            wrote = step()
        except Exception as exc:
            problem = f"{type(exc).__name__}: {exc}"
            if problem != self.daily_problem:
                self.daily_problem = problem
                self._say("", f"couldn't write the daily log: {problem}")
        else:
            if wrote:
                self.daily_problem = ""

    def _after_interruption(self, task_id: str, kind: str, why: str) -> None:
        state = self.store.get_task(task_id).state
        if kind == "worker" and state == "working":
            decisions.drop(self.store, task_id, WHILE_RUNNING, "the worker's run ended")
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
        """Remove the throwaway worktrees an interrupted run left behind: verifier, tests,
        orchestrator, librarian and fact check, and the splitter's empty folders."""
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
        if self.call is not None and not self.call.run.handle.is_running():
            call, self.call, self.call_watch = self.call, None, None
            self._call_done(call)

    def _wrap_up_stopped(self, job: Job) -> None:
        """Record a stopped job's run and remove its throwaway worktree."""
        self.jobs.pop(job.task_id, None)
        project = self._project(job.task_id)
        if job.worker:
            finish_run(self.store, job.worker)
            decisions.drop(self.store, job.task_id, WHILE_RUNNING, "the worker was stopped")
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
        decisions.drop(self.store, task_id, WHILE_RUNNING, "the worker's run ended first")
        if job.halt is not None:
            self._to_you(task_id, f"the orchestrator stopped the worker:\n{job.halt}")
        elif job.redirect is not None:  # still working: the next pass starts it again
            add_note(self.store, task_id, "Guidance from the orchestrator", job.redirect)
            self._say(
                task_id, "the worker was stopped; it restarts with the orchestrator's guidance"
            )
        elif outcome.questions:
            self._worker_asked(task_id, outcome.questions)
        elif outcome.ok:
            failures.succeeded(self._streak(task_id, "worker"))
            if outcome.committed:
                self._say(task_id, outcome.committed)
            self._move(task_id, "checking", "the worker finished; checking its work")
        else:
            self._run_failed(
                task_id, "worker", job.worker.runner_name, outcome.failure_kind, outcome.problem
            )

    def _worker_asked(self, task_id: str, questions: str) -> None:
        """The worker stopped to ask. The orchestrator answers if it can (SPEC.md 6.5)."""
        answered = self.store.decided(task_id, QUESTION, "answer")
        if answered >= MAX_ANSWERS:
            self._to_you(
                task_id,
                f"the worker has more questions, after {answered} rounds answered by the "
                f"orchestrator:\n{questions}\n{_answer_hint(task_id)}",
            )
            return
        self._queue(
            task_id, QUESTION, questions, "the worker has questions; asking the orchestrator"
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
        if kind == FailureKind.STALLED:  # a stalled verifier: workers are asked about instead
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
        back to the worker with what failed (it's in notes.md); anything else goes to the
        orchestrator, while the worker has attempts left (SPEC.md 6.7)."""
        limit = self.config.limits.max_worker_attempts
        used = self._attempts_used(task_id)
        if check in BACK_TO_WORKER_ON_FIRST_FAIL:
            if self.store.failed_checks(task_id, check) > 1:
                reason += "; it failed this check before"
            elif used < limit:
                self._move(
                    task_id,
                    "working",
                    f"{reason}; back to the worker with what failed (attempt {used + 1} of "
                    f"{limit})",
                )
                return
        if used >= limit:
            self._to_you(
                task_id, f"{reason}; the worker has used up its attempts ({used} of {limit})"
            )
            return
        self._queue(task_id, FAILURE, reason, f"{reason}; asking the orchestrator what to do")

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
        if self.call_retry_at > self.clock() and self.store.decisions("waiting"):
            waits.append(self.call_retry_at - self.clock())
        for part in (self.learner, self.splitter):
            wait = part.next_retry_in()
            if wait is not None:
                waits.append(wait)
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
        """Stop AI runs stuck at a prompt. Ask the orchestrator about a worker that has
        stalled, and check in on one every 30 minutes; stop a stalled verifier."""
        for job in list(self.jobs.values()):
            run, watch = job.run, job.watch
            if run is None or watch is None or not run.handle.is_running():
                continue
            clock = self.clock()
            alarm = watch.check(clock)
            if alarm and job.kind == "worker" and alarm.kind == FailureKind.STALLED:
                self._queue(
                    job.task_id,
                    STALLED,
                    f"the worker {alarm.detail}",
                    f"watcher: the worker {alarm.detail}; asking the orchestrator",
                )
            elif alarm:
                run.stop_reason, run.stop_detail = alarm.kind, alarm.detail
                self.store.add_note(
                    job.task_id, f"watcher: the {job.kind} {alarm.detail}; stopped it"
                )
                self._say(job.task_id, f"watcher: the {job.kind} {alarm.detail}; stopping it")
                run.handle.stop()
                continue
            if job.kind == "worker" and watch.checkin_due(clock):
                pending = decisions.pending(self.store, job.task_id)
                if not any(item.kind == CHECKIN for item in pending):
                    minutes = round(watch.runtime(clock) / 60)
                    self._queue(
                        job.task_id,
                        CHECKIN,
                        f"the worker has run {minutes} minutes",
                        f"check-in: the worker has run {minutes} minutes; asking the orchestrator",
                    )
        call, watch = self.call, self.call_watch
        if call is not None and watch is not None and call.run.handle.is_running():
            alarm = watch.check(self.clock())
            if alarm:
                call.run.stop_reason, call.run.stop_detail = alarm.kind, alarm.detail
                self._say("", f"watcher: the orchestrator {alarm.detail}; stopping it")
                call.run.handle.stop()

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
        report = self.intake.check()
        for news in report.news:
            self._say("", news)
        for task in report.tasks:
            state = report.states[task.id]
            why = report.waiting_because.get(task.id)
            came = source_label(task.source)
            self._say(
                task.id, f"new from {came}: {task.title} ({state}{': ' + why if why else ''})"
            )

    def _preflight_queue(self) -> None:
        slots = free_slots(self.store, self.config)
        if slots <= 0:
            return
        checks = RunnerChecks(self.setup)
        for row in next_in_queue(self.store):
            if slots <= 0:
                break
            if self._waiting(row.id) or self.splitter.holds(row.id):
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
            if row.state in ("planning", "working", "checking") and decisions.pending(
                self.store, row.id
            ):
                continue  # waiting for the orchestrator
            try:
                if row.state == "planning":
                    self._plan(row)
                elif row.state == "working":  # a retry, a check sent it back, or you did
                    if self._follow_children(row):
                        continue
                    if self._plan_still_ok(row) and self._ready_to_start(row.id, "worker"):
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

    # --- planning (SPEC.md 6.2, 6.3 and 6.4) ------------------------------------------------

    def _plan(self, row: TaskRow) -> None:
        """Ask the orchestrator for the plan; once it's written, check it, settle the risk
        level, and start the worker, or the child tasks if the plan splits the task."""
        plan_path = self.store.task_dir(row.id) / "plan.md"
        if not plan_path.is_file():
            self._queue(row.id, PLAN, "", "asking the orchestrator for a plan")
            return
        task = read_task(self.store, row.id)
        text = plan_path.read_text(encoding="utf-8")
        plan = parse_plan(text)
        risk = planned_risk(row.risk, plan.risk, row.trust == "trusted")
        problems = check_plan(
            text,
            task,
            risk=risk.level,
            max_children=self.config.limits.max_child_tasks,
            children=self._split_rule(row.id),
        ).problems
        if problems:
            listed = "; ".join(problems)
            if self.store.decided(row.id, PLAN_FIX):
                self._to_you(
                    row.id,
                    f"the plan check failed again after the orchestrator fixed the plan: {listed}",
                )
            else:
                self._queue(
                    row.id,
                    PLAN_FIX,
                    "\n".join(problems),
                    f"the plan check failed: {listed}; back to the orchestrator to fix it",
                )
            return
        if risk.changed:
            self.store.set_risk(row.id, risk.level, risk.reason)
            self._say(row.id, f"risk {risk.level}: {risk.reason}")
        elif risk.reason:
            self.store.add_note(row.id, risk.reason)
        if plan.risk != risk.level:  # the plan says the level the task really has
            text = set_plan_risk(text, risk.level)
            problems = check_plan(
                text,
                task,
                risk=risk.level,
                max_children=self.config.limits.max_child_tasks,
                children=self._split_rule(row.id),
            ).problems
            if problems:  # writing the level in mustn't change what the plan says
                self._to_you(
                    row.id, f"writing the risk level into plan.md broke it: {'; '.join(problems)}"
                )
                return
            plan_path.write_text(text, encoding="utf-8", newline="\n")
            plan = parse_plan(text)
        children = self.store.children(row.id)
        if plan.children and not children and not row.parent_id:
            self._split(row, plan, risk.level)
        elif any(child.state != "done" for child in children):
            self._move(row.id, "working", "plan checked; its child tasks carry on")
        elif self._ready_to_start(row.id, "worker") and self._move(
            row.id, "working", "plan checked; starting the worker"
        ):
            self._start_worker(row.id)

    def _plan_still_ok(self, row: TaskRow) -> bool:
        """The plan check before every worker start (SPEC.md 6.3). A plan that fails it goes
        back to the orchestrator once to be fixed."""
        problems = self._plan_problems(row)
        if not problems:
            return True
        self._move(
            row.id, "planning", "the plan check failed before the worker could start: "
            + "; ".join(problems),
        )  # fmt: skip
        return False

    def _plan_problems(self, row: TaskRow) -> list[str]:
        return check_plan(
            read_task_file(self.store, row.id, "plan.md"),
            read_task(self.store, row.id),
            risk=row.risk,
            max_children=self.config.limits.max_child_tasks,
            children=self._split_rule(row.id),
        ).problems

    def _split_rule(self, task_id: str) -> str:
        if self.store.get_task(task_id).parent_id:
            return SPLIT_IS_CHILD
        if self.store.children(task_id):
            return SPLIT_DONE
        return SPLIT_ALLOWED

    # --- child tasks (SPEC.md 6.4) ----------------------------------------------------------

    def _split(self, row: TaskRow, plan: Plan, risk: str) -> None:
        """Create the plan's child tasks. The first starts now, from this task's work that
        passed the evidence check, if any; each of the others starts when the one before it is
        done, from that one's verified work."""
        work = self.store.get_work(row.id)
        start = None
        if work:  # keep earlier work, but not work the evidence check turned down
            start = self._checked_commit(row.id) or work.base_commit
        count = len(plan.children)
        ids: list[str] = []
        for number, spec in enumerate(plan.children, 1):
            child = self.store.create_task(
                title=spec.title,
                project=row.project,
                source=row.source,
                source_id=row.source_id,
                trust=row.trust,
                risk=risk,
                priority=row.priority,
                what=spec.what,
                done_when="\n".join(f"- {item}" for item in spec.done_when),
                note=f"child task {number} of {count} of {row.id}",
                parent_id=row.id,
            )
            ids.append(child.id)
            self._say(child.id, f"child task {number} of {count} of {row.id}: {spec.title}")
            if number == 1:
                if start:
                    self.store.set_start_commit(child.id, start)
                self.store.set_state(child.id, "queued", f"child task 1 of {count}: it goes first")
            else:
                self.store.add_note(child.id, f"waits until {ids[-2]} is done, then builds on it")
        self._move(
            row.id,
            "working",
            f"split into {count} child tasks ({', '.join(ids)}); they run one after another",
        )

    def _checked_commit(self, task_id: str) -> str | None:
        """The latest commit of the task's branch that passed the evidence check."""
        for check in reversed(self.store.checks_for(task_id)):
            if check.kind == "evidence" and check.passed and check.head:
                return check.head
        return None

    def _follow_children(self, row: TaskRow) -> bool:
        """For a task split into child tasks: start the next child when one is done, and when
        all are, bring their work onto this task's branch and check it. Returns False if the
        task's own worker should run instead (its children's work is already on its branch)."""
        children = self.store.children(row.id)
        if not children:
            return False
        project = self.config.projects[row.project]
        for index, child in enumerate(children):
            if child.state == "done":
                continue
            if child.state in ("cancelled", "failed"):
                self._to_you(
                    row.id,
                    f"its child task {child.id} is {child.state}, so it can't go on. Cancel "
                    f"{row.id}, or retry {child.id} if it failed.",
                )
            elif child.state == "new":  # its turn: the child before it is done
                before = children[index - 1]
                before_work = self.store.get_work(before.id)
                start = branch_commit(project.path, before_work.branch) if before_work else None
                if start is None:
                    self._to_you(row.id, f"the work of {before.id} is gone (its branch?)")
                    return True
                self.store.set_start_commit(child.id, start)
                self._move(child.id, "queued", f"{before.id} is done; it builds on that work")
            return True
        last = self.store.get_work(children[-1].id)
        head = branch_commit(project.path, last.branch) if last else None
        if head is None:
            self._to_you(row.id, f"the work of {children[-1].id} is gone (its branch?)")
            return True
        work = self.store.get_work(row.id)
        if work is not None:
            current = branch_commit(project.path, work.branch)
            if current and is_ancestor(project.path, head, current):
                return False  # gathered already: this is a retry of its own
        problems = self._plan_problems(row)  # the whole change is checked against this plan
        if problems:
            self._to_you(row.id, f"its plan fails the plan check: {'; '.join(problems)}")
            return True
        self._gather_children(row, children, head)
        return True

    def _gather_children(self, row: TaskRow, children: list[TaskRow], head: str) -> None:
        """Every child task is done: put their work on this task's branch, and check it."""
        project = self.config.projects[row.project]
        work = self.store.get_work(row.id)
        if work is None:
            first = self.store.get_work(children[0].id)
            assert first is not None
            path = task_worktree_path(self.store, row.id)
            branch = task_branch(row.id)
            add_on_new_branch(project.path, path, branch, head)
            work = TaskWork(
                row.id, project.name, first.base_commit, branch, path, now().isoformat()
            )
            self.store.save_work(work)
        else:  # the children built on this task's checked work, so the branch moves forward
            work = ensure_worktree(self.store, project, row.id)
            current = branch_commit(project.path, work.branch)
            if current and not is_ancestor(project.path, current, head):
                move_branch(project.path, work.worktree, head)
                self.store.add_note(
                    row.id,
                    f"its branch now holds its child tasks' work; its own commits after the "
                    f"last one that passed the evidence check are left out (they end at "
                    f"{current[:12]})",
                )
            else:
                fast_forward(project.path, work.worktree, head)
        parts = [
            f"# Report for {row.id}",
            "",
            f"This task was done in {len(children)} child tasks, one after another, each "
            f"checked on its own. Branch {work.branch} has all of their work.",
        ]
        for child in children:
            report = read_task_file(self.store, child.id, "report.md").strip()
            parts += ["", f"## {child.id}: {child.title}", "", report or "(no report)"]
        text = "\n".join(parts) + "\n"
        prepare_task_folder(work.worktree)
        write_to_task_folder(work.worktree, "report.md", text)
        (self.store.task_dir(row.id) / "report.md").write_text(text, encoding="utf-8", newline="\n")
        self._move(
            row.id,
            "checking",
            f"its {len(children)} child tasks are done; checking the whole change on {work.branch}",
        )

    # --- starting work -----------------------------------------------------------------------

    def _ready_to_start(self, task_id: str, role: str) -> bool:
        """The re-check before an AI run starts (SPEC.md 6.3 and 6.7): the runner isn't
        paused, the disk has room, and for the worker, attempts and daily limits are left."""
        try:
            if role == "worker":
                runner = worker_runner(self.store, self.setup, task_id)
            else:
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
        problem = (
            failures.limits_used_up(self.store.usage_on(now().date()), self.config.limits)
            or problem
        )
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
        report_text = read_from_task_folder(work.worktree, "report.md") or ""
        evidence = evidence_check(project, work.base_commit, head, report_text)
        if evidence.high_risk_paths and row.risk != "high":
            reason = high_risk_reason(evidence.high_risk_paths)
            self.store.set_risk(row.id, "high", reason)
            self._say(row.id, f"risk raised to high: {reason}")
        detail = "; ".join(evidence.problems) or "report, commits and changed files look right"
        self.store.add_check(row.id, round_, "evidence", evidence.ok, detail, head)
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
                checkin_every_s=CHECKIN_EVERY_S if job.kind == "worker" else None,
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
        questions = read_from_task_folder(work.worktree, "questions.md") if work else None
        open_questions = bool((questions or "").strip())
        project = self._project(row.id)
        head = branch_commit(project.path, work.branch) if work and project else None
        missing = close_check(self.store, row.id, open_questions, head)
        if missing:
            self._move(row.id, missing[0].back_to, f"close check: {missing[0].what}")
            return
        if project:
            with contextlib.suppress(WorktreeError):
                remove_worktree(self.store, project, row.id)
        branch = work.branch if work else "its branch"
        self._move(row.id, "done", f"{branch} is ready for you to review and merge")

    # --- the decision queue and the orchestrator (SPEC.md 6.4) ------------------------------

    def _queue(self, task_id: str, kind: str, detail: str, say: str) -> None:
        """Put something in the decision queue for the orchestrator."""
        self.store.add_decision(task_id, kind, detail)
        self.store.add_note(task_id, f"waiting for the orchestrator {_WAITING_FOR[kind]}")
        self._say(task_id, say)

    def _run_decisions(self) -> None:
        """Drop what's no longer needed, hand what has waited too long to you, and start the
        next orchestrator call if none is running."""
        groups = decisions.waiting_groups(self.store)
        if not groups:
            return
        groups = self._weed(groups)
        if self.disk_problem:  # an orchestrator call needs a worktree: no room for one
            for group in groups:
                self._decision_failed(
                    group,
                    f"{self.disk_problem}. Free some space, then "
                    f"`ai-taskyard retry {group.task_id}`.",
                )
            return
        if self.call is not None or not groups:
            return
        if self.clock() < self.call_retry_at:
            return
        try:
            runner = self.setup.runner_for("orchestrator")
        except RunnerConfigError as exc:
            for group in groups:
                self._decision_failed(group, str(exc))
            return
        paused = self.store.paused_runners().get(runner.name)
        if paused:
            for group in groups:
                self._decision_failed(
                    group,
                    f"the orchestrator's runner {runner.name} is paused: {paused.reason}. Fix "
                    f"it, then `ai-taskyard retry {group.task_id}`.",
                )
            return
        batch = decisions.next_batch(groups, self.config.limits.decision_batch)
        number = self.store.take_decisions([seq for group in batch for seq in group.seqs])
        try:
            call = start_orchestrator(self.store, self.config, self.setup, batch, number)
        except (WorktreeError, RunnerConfigError, OSError) as exc:
            for group in batch:
                self._release(group)
                self._decision_failed(group, f"the orchestrator couldn't start: {exc}")
            return
        self.call = call
        self.call_watch = Watch(
            call.run.handle,
            runner,
            call.run.workdir,
            started=self.clock(),
            startup_s=self.config.limits.worker_startup_seconds,
        )
        listed = ", ".join(f"{group.task_id} ({group.mode})" for group in batch)
        self._say("", f"orchestrator started ({runner.name}) for {listed}")

    def _weed(self, groups: list[Group]) -> list[Group]:
        """The groups still to decide. Ones whose task has moved on are dropped; ones that have
        waited too long need you (SPEC.md 6.4)."""
        minutes = self.config.limits.decision_wait_minutes
        late = {g.task_id for g in decisions.overdue(groups, now(), minutes)}
        kept = []
        for group in groups:
            stale = self._stale(group)
            if stale:
                for seq in group.seqs:
                    self.store.finish_decision(seq, "dropped", f"no longer needed: {stale}")
            elif group.task_id in late:
                self._decision_failed(
                    group,
                    f"it waited over {minutes:g} minutes for the orchestrator "
                    "(decision_wait_minutes)",
                )
            else:
                kept.append(group)
        return kept

    def _stale(self, group: Group) -> str:
        """Why a group's items no longer apply, or "" if they still do."""
        row = self.store.get_task(group.task_id)
        if row.state not in _STATES_FOR[group.mode]:
            return f"the task is now {row.state}"
        job = self.jobs.get(group.task_id)
        if group.mode == MODE_RUNNING:
            if job is None or job.kind != "worker" or not job.is_running():
                return "the worker's run has ended"
        elif job is not None:
            return f"a {job.kind} run started for it meanwhile"
        return ""

    def _decision_failed(self, group: Group, reason: str) -> None:
        """No decision can be had for these items: the task goes to you. A check-in on a
        running worker is just skipped; the worker carries on."""
        for seq in group.seqs:
            self.store.finish_decision(seq, "dropped", reason)
        if group.mode == MODE_RUNNING:
            self.store.add_note(group.task_id, f"check-in skipped: {reason}")
            self._say(group.task_id, f"check-in skipped: {reason}")
        else:
            self._to_you(group.task_id, reason)

    def _release(self, group: Group, unusable: bool = False) -> int:
        """Put a group's items back in the queue. Returns the most tries any has had."""
        return max(self.store.release_decision(seq, unusable) for seq in group.seqs)

    def _call_done(self, call: OrchestratorCall) -> None:
        try:
            outcome = finish_orchestrator(self.store, call)
        except Exception as exc:  # a surprise must never leave tasks stuck
            for group in call.groups:
                self._release(group)
                self._decision_failed(
                    group, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}"
                )
            return
        if outcome.failure_kind:
            self._call_failed(call, outcome.failure_kind, outcome.problem)
            return
        failures.succeeded(self.call_streak)
        self._say("", f"orchestrator call {call.number} finished")
        for group in call.groups:
            try:
                problem = outcome.problems.get(group.task_id)
                if problem is not None:
                    self._unusable(group, problem)
                else:
                    self._apply(group, outcome.decisions[group.task_id])
            except Exception as exc:  # a surprise must never leave a task stuck
                self._decision_failed(
                    group, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}"
                )

    def _call_failed(self, call: OrchestratorCall, kind: str, problem: str) -> None:
        """The orchestrator run itself failed: mechanical, handled by code (SPEC.md 6.7). If
        it fails again, its tasks go to you."""
        for group in call.groups:
            self._release(group)
        if kind == FailureKind.INTERRUPTED:
            return
        if kind in (FailureKind.STALLED, FailureKind.STOPPED):
            kind = FailureKind.TIMEOUT  # tried again once, like a run that ran out of time
        decision = failures.after_failure(kind, self.call_streak, self.clock())
        if decision.action == failures.PAUSE_RUNNER:
            self._pause_runner(call.run.runner_name, f"it {decision.why} (the orchestrator)")
        elif decision.action == failures.RETRY:
            self.call_retry_at = self.clock() + decision.wait_s
            first_line = problem.splitlines()[0].rstrip(":") if problem else kind
            self._say("", f"the orchestrator {decision.why} ({first_line})")
        else:
            for group in call.groups:
                self._decision_failed(group, f"the orchestrator {decision.why}: {problem}")

    def _unusable(self, group: Group, problem: str) -> None:
        """The orchestrator's answer for one task couldn't be used: ask once more, then you."""
        tries = self._release(group, unusable=True)
        if tries >= UNUSABLE_TRIES:
            self._decision_failed(
                group, f"the orchestrator gave no usable decision, {tries} times: {problem}"
            )
            return
        self.store.add_note(
            group.task_id, f"the orchestrator's decision couldn't be used: {problem}"
        )
        self._say(
            group.task_id, f"the orchestrator's decision couldn't be used ({problem}); asking again"
        )

    def _apply(self, group: Group, decision: Decision) -> None:
        """Carry out what the orchestrator decided for one task."""
        task_id = group.task_id
        stale = self._stale(group)
        if stale:
            for seq in group.seqs:
                self.store.finish_decision(seq, "dropped", f"decided too late: {stale}")
            self._say(task_id, f"the orchestrator's decision came too late: {stale}")
            return
        choice, text = decision.choice, decision.text
        if (
            choice in ("plan", "replan")
            and parse_plan(text).children_text
            and self._split_rule(task_id) != SPLIT_ALLOWED
        ):
            self._unusable(
                group,
                "its plan lists child tasks, but this task can't be split (it is a child task, "
                "or it was split already)",
            )
            return
        first_line = text.splitlines()[0][:120] if text else ""
        for seq in group.seqs:
            self.store.finish_decision(seq, "done", f"{choice}: {first_line}".rstrip(": "))
        self._log_decision(task_id, group.kinds, choice, text)
        mode = group.mode
        if mode == MODE_PLAN:
            self._apply_plan(task_id, choice, text)
        elif mode == MODE_QUESTION:
            self._apply_answer(task_id, choice, text)
        elif mode == MODE_FAILURE:
            self._apply_failure(task_id, choice, text)
        else:
            self._apply_running(task_id, choice, text)

    def _apply_plan(self, task_id: str, choice: str, text: str) -> None:
        if choice == "plan":
            self._write_plan(task_id, text)
            self._say(task_id, "the orchestrator wrote the plan")
        else:
            add_questions(self.store, task_id, "Asked by the orchestrator", text)
            self._to_you(
                task_id,
                f"the orchestrator needs answers before it can plan the task:\n{text}\n"
                f"{_answer_hint(task_id)}",
            )

    def _apply_answer(self, task_id: str, choice: str, text: str) -> None:
        if choice == "answer":  # still working: the next pass restarts the worker
            answer_questions(self.store, task_id, "the orchestrator", text)
            self._say(task_id, "the orchestrator answered the worker's questions; it restarts")
        else:
            add_questions(self.store, task_id, "Asked by the orchestrator", text)
            self._to_you(
                task_id,
                f"the worker has questions only you can answer:\n{text}\n{_answer_hint(task_id)}",
            )

    def _apply_failure(self, task_id: str, choice: str, text: str) -> None:
        if choice == "escalate":
            self._to_you(task_id, f"the orchestrator handed it to you:\n{text}")
            return
        if choice == "replan":
            self._write_plan(task_id, text)
            self._move(task_id, "planning", "the orchestrator decided: re-plan")
            return
        add_note(self.store, task_id, "Guidance from the orchestrator", text)
        if choice == "switch_runner":
            fallback = self.setup.roles.get("worker_fallback")
            try:
                current = worker_runner(self.store, self.setup, task_id).name
            except RunnerConfigError:
                current = None
            if fallback and fallback in self.setup.runners and fallback != current:
                self.store.set_worker_runner(task_id, fallback)
                self._move(
                    task_id, "working", f"the orchestrator decided: switch the worker to {fallback}"
                )
                return
            self._move(
                task_id,
                "working",
                "the orchestrator chose another runner, but there's none to switch to "
                "(worker_fallback); retrying with its guidance",
            )
            return
        self._move(task_id, "working", "the orchestrator decided: retry with guidance")

    def _apply_running(self, task_id: str, choice: str, text: str) -> None:
        if choice == "continue":
            note = "the orchestrator says the worker carries on"
            self.store.add_note(task_id, note + (f": {text.splitlines()[0]}" if text else ""))
            self._say(task_id, note)
            return
        job = self.jobs[task_id]
        assert job.run is not None
        if choice == "restart":
            job.redirect = text
            detail = "was stopped by the orchestrator, to restart it with guidance"
        else:
            job.halt = text
            detail = "was stopped by the orchestrator"
        job.run.stop_reason, job.run.stop_detail = FailureKind.STOPPED, detail
        job.run.handle.stop()
        self._say(task_id, f"the orchestrator decided: {choice}; stopping the worker")

    def _write_plan(self, task_id: str, text: str) -> None:
        """Save the orchestrator's plan as plan.md. A plan it replaces is kept as plan-N.md."""
        folder = self.store.task_dir(task_id)
        path = folder / "plan.md"
        if path.is_file():
            number = len(list(folder.glob("plan-*.md"))) + 1
            path.replace(folder / f"plan-{number}.md")
        path.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")

    def _log_decision(self, task_id: str, kinds: list[str], choice: str, text: str) -> None:
        """Keep every decision in the task's decisions.md, for you to read with `show`."""
        body = "(the new plan is in plan.md)" if choice in ("plan", "replan") else text
        path = self.store.task_dir(task_id) / "decisions.md"
        with path.open("a", encoding="utf-8", newline="\n") as out:
            about = ", ".join(kinds)
            out.write(f"## {now():%Y-%m-%d %H:%M}: {choice} ({about})\n\n")
            out.write(f"{body.strip() or '(no text)'}\n\n")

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
        if not task_id:  # news about AI Taskyard as a whole goes in the daily log
            with contextlib.suppress(Exception):
                self.store.add_news(step.text)
        if self.on_step:
            self.on_step(step)


def _answer_hint(task_id: str) -> str:
    return f'Answer with `ai-taskyard answer {task_id} --text "..."`.'


def _why_stopped(exc: BaseException) -> str:
    if isinstance(exc, StopSignal):
        return "AI Taskyard was asked to stop (a stop signal)"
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
    """Check every switched-on intake source once and turn what's new into tasks."""
    return Intake(store, config, settle_seconds=settle_seconds).check(force=True)


def free_slots(store: Store, config: Config) -> int:
    """Worker slots free. A task waiting for its child tasks doesn't hold one: its children do."""
    active = 0
    for state in ACTIVE_STATES:
        for row in store.list_tasks(state):
            if row.state == "working" and waiting_for_children(store, row.id):
                continue
            active += 1
    return max(0, int(config.limits.max_workers) - active)


def waiting_for_children(store: Store, task_id: str) -> bool:
    return any(child.state != "done" for child in store.children(task_id))


def next_in_queue(store: Store) -> list[TaskRow]:
    """Queued tasks in the order they leave the queue: high priority first, then oldest."""
    rows = store.list_tasks("queued")
    return sorted(rows, key=lambda row: _PRIORITY_ORDER.get(row.priority, 1))  # stable: oldest
