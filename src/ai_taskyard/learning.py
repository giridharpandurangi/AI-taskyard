"""Learning after a task ends (SPEC.md 6.9): the librarian's queue, worked by the `run` loop.

A task that ends (done, failed or needs_you) after worker or verifier runs the librarian
hasn't seen joins the queue. Runs where the AI tool never got going (a sign-in prompt, a rate
limit) don't count: there is nothing to learn from them. The queue is kept in state.db, so a
restart doesn't lose it. One learning run goes at a time, beside the workers: first the
librarian, then, for a task from a trusted source that has a verdict, the verifier's short
fact check.

Their failures are handled like any AI run's, by code (failures.py): a crash or timeout is
tried again once, a rate limit waits, and a sign-in problem pauses the runner (learning waits
until it's unpaused). An answer that can't be used is asked for once more. Learning never moves
a task: what it did goes in the task's history.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import datetime

from ai_taskyard import failures
from ai_taskyard.config import Config
from ai_taskyard.failures import Streak
from ai_taskyard.roles import record_interrupted
from ai_taskyard.roles.librarian import (
    FACT_CHECK,
    LIBRARIAN,
    LearnError,
    LearningRun,
    finish_learning,
    runner_role,
    start_learning,
)
from ai_taskyard.runners import RunnerConfigError, RunnerSetup
from ai_taskyard.runners.base import FailureKind
from ai_taskyard.store import LearningItem, Store, now
from ai_taskyard.watcher import Watch
from ai_taskyard.worktrees import WorktreeError

UNUSABLE_TRIES = 2  # an answer that can't be used this often: the item is dropped
LEARNING_STEPS = ("librarian", "confirm")  # steps that still need a run


def label(kind: str) -> str:
    return "librarian" if kind == LIBRARIAN else "fact check"


class Learner:
    def __init__(
        self,
        store: Store,
        config: Config,
        setup: RunnerSetup,
        *,
        clock: Callable[[], float],
        say: Callable[[str, str], None],
        pause_runner: Callable[[str, str], None],
    ):
        self.store = store
        self.config = config
        self.setup = setup
        self.clock = clock
        self.say = say
        self.pause_runner = pause_runner
        self.current: LearningRun | None = None
        self.watch: Watch | None = None
        self.streak = Streak()
        self.retry_at = 0.0  # no new learning run before this clock time (after a failed one)
        self.waiting_for_limits = False  # said once that today's limits hold learning up

    @property
    def busy(self) -> bool:
        return self.current is not None

    def tick(self, disk_problem: str) -> None:
        self._collect()
        self._watch()
        self._enqueue()
        if not disk_problem:  # a learning run needs a worktree: no room for one
            self._start_next()

    def next_retry_in(self) -> float | None:
        """Seconds until a failed learning run is tried again; None if none is waiting."""
        if self.current is None and self.retry_at > self.clock() and self._next_item():
            return self.retry_at - self.clock()
        return None

    # --- start-up and shutdown ------------------------------------------------------------

    def recover(self) -> None:
        """After a crash or reboot: record learning runs that were cut short; they run again."""
        if self.current is not None:
            return
        for item in self.store.learning(LEARNING_STEPS):
            if not item.started:
                continue
            kind = _kind(item)
            try:
                runner = self.setup.runner_for(runner_role(kind)).name
            except RunnerConfigError:
                runner = "?"
            record_interrupted(self.store, item.task_id, kind, runner, _parse(item.started))
            self.store.release_learning(item.seq)
            self.store.add_note(
                item.task_id,
                f"interrupted: AI Taskyard stopped while the {label(kind)} was running; it runs "
                "again",
            )

    def stop(self, reason: str) -> None:
        """Stop the learning run (Ctrl-C). It runs again next time."""
        if self.current is None:
            return
        lrun, self.current, self.watch = self.current, None, None
        lrun.run.stop_reason = FailureKind.INTERRUPTED
        lrun.run.stop_detail = f"was cut short: {reason}"
        lrun.run.handle.stop()
        with contextlib.suppress(Exception):
            finish_learning(self.store, self.config, lrun)
        self.store.release_learning(lrun.item.seq)

    # --- the queue ------------------------------------------------------------------------

    def _enqueue(self) -> None:
        for task_id, through_run in self.store.tasks_to_learn_from(failures.NEVER_STARTED):
            self.store.add_learning(task_id, through_run)
            self.say(task_id, "the librarian will look at what can be learned from it")

    def _next_item(self) -> LearningItem | None:
        return next(iter(self.store.learning(LEARNING_STEPS)), None)

    def _start_next(self) -> None:
        if self.current is not None or self.clock() < self.retry_at:
            return
        item = self._next_item()
        if item is None:
            return
        kind = _kind(item)
        try:
            runner = self.setup.runner_for(runner_role(kind))
        except RunnerConfigError as exc:
            self._drop(item, str(exc))
            return
        if runner.name in self.store.paused_runners():
            return  # it waits until the runner is unpaused
        problem = self._over_limits()
        if problem:
            if not self.waiting_for_limits:
                self.say("", f"learning waits: {problem}")
                self.waiting_for_limits = True
            return
        self.waiting_for_limits = False
        try:
            lrun = start_learning(self.store, self.config, self.setup, item)
        except LearnError as exc:
            self._drop(item, str(exc))
            return
        except (WorktreeError, RunnerConfigError, OSError) as exc:
            self._failed(item, runner.name, FailureKind.CRASH, f"it couldn't start: {exc}")
            return
        self.store.start_learning(item.seq)
        self.current = lrun
        self.watch = Watch(
            lrun.run.handle,
            runner,
            lrun.run.workdir,
            started=self.clock(),
            startup_s=self.config.limits.worker_startup_seconds,
        )
        self.say(item.task_id, f"{label(kind)} started ({runner.name})")

    def _over_limits(self) -> str:
        usage = self.store.usage_on(now().date())
        limits = self.config.limits
        if usage.runs >= limits.daily_max_runs:
            return f"today's limit of {limits.daily_max_runs} AI runs is used up"
        if usage.runtime_s / 3600 >= limits.daily_max_runtime_hours:
            return f"today's limit of {limits.daily_max_runtime_hours:g} AI hours is used up"
        return ""

    # --- the run --------------------------------------------------------------------------

    def _watch(self) -> None:
        lrun, watch = self.current, self.watch
        if lrun is None or watch is None or not lrun.run.handle.is_running():
            return
        alarm = watch.check(self.clock())
        if alarm:
            lrun.run.stop_reason, lrun.run.stop_detail = alarm.kind, alarm.detail
            what = label(lrun.kind)
            self.say(lrun.item.task_id, f"watcher: the {what} {alarm.detail}; stopping it")
            lrun.run.handle.stop()

    def _collect(self) -> None:
        if self.current is None or self.current.run.handle.is_running():
            return
        lrun, self.current, self.watch = self.current, None, None
        item, what = lrun.item, label(lrun.kind)
        try:
            outcome = finish_learning(self.store, self.config, lrun)
        except Exception as exc:  # a surprise must never leave the queue stuck
            self._drop(item, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}")
            return
        if outcome.failure_kind:
            self._failed(item, lrun.run.runner_name, outcome.failure_kind, outcome.problem)
            return
        failures.succeeded(self.streak)
        if outcome.unusable:
            tries = self.store.release_learning(item.seq, unusable=True)
            if tries >= UNUSABLE_TRIES:
                self._drop(
                    item, f"the {what}'s answer couldn't be used, {tries} times: {outcome.unusable}"
                )
            else:
                self.say(
                    item.task_id,
                    f"the {what}'s answer couldn't be used ({outcome.unusable}); asking again",
                )
            return
        summary = "; ".join(outcome.report) or "done"
        self.store.add_note(item.task_id, f"{what}: {summary}")
        if lrun.kind == LIBRARIAN and outcome.written and self._verifier_can_confirm(item):
            self.store.to_confirm(item.seq, outcome.written)
            self.say(item.task_id, f"{what}: {summary}. The verifier checks the new facts next")
            return
        self.store.finish_learning(item.seq, "done", summary)
        self.say(item.task_id, f"{what}: {summary}")

    def _verifier_can_confirm(self, item: LearningItem) -> bool:
        """Facts from a trusted task the verifier gave a verdict on may be confirmed by it."""
        row = self.store.get_task(item.task_id)
        folder = self.store.task_dir(item.task_id)
        return row.trust == "trusted" and any(folder.glob("verdict-*.json"))

    def _failed(self, item: LearningItem, runner_name: str, kind: str, problem: str) -> None:
        """The run itself failed: mechanical, handled by code (SPEC.md 6.7)."""
        self.store.release_learning(item.seq)
        if kind == FailureKind.INTERRUPTED:
            return
        if kind in (FailureKind.STALLED, FailureKind.STOPPED):
            kind = FailureKind.TIMEOUT  # tried again once, like a run that ran out of time
        what = label(_kind(item))
        decision = failures.after_failure(kind, self.streak, self.clock())
        if decision.action == failures.PAUSE_RUNNER:
            self.pause_runner(runner_name, f"it {decision.why} (the {what})")
        elif decision.action == failures.RETRY:
            self.retry_at = self.clock() + decision.wait_s
            first_line = problem.splitlines()[0].rstrip(":") if problem else kind
            self.say(item.task_id, f"the {what} {decision.why} ({first_line})")
        else:
            self._drop(item, f"the {what} {decision.why}: {problem}")

    def _drop(self, item: LearningItem, reason: str) -> None:
        """Give up on an item. The task itself isn't affected."""
        self.streak = Streak()
        self.store.finish_learning(item.seq, "dropped", reason)
        if item.step == "confirm":
            note = f"fact check skipped: {reason}. Its facts stay drafts"
        else:
            note = f"nothing learned: {reason}"
        self.store.add_note(item.task_id, note)
        self.say(item.task_id, note)


def _kind(item: LearningItem) -> str:
    return LIBRARIAN if item.step == "librarian" else FACT_CHECK


def _parse(stamp: str) -> datetime:
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return now()
