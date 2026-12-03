"""The splitter (SPEC.md 6.1): one input that asks for several things becomes several tasks.

Every input from an intake source other than the command line is checked, unless it is already
written as a task file (a `title:` in its front matter, or a `## What` or `## Done when`
section). A short AI call with no tool access reads the input's text and prints the separate
requests in it as JSON:

    {"tasks": [{"title": "...", "what": "...", "done_when": ["..."]}]}

With two or more, the input's task becomes the first request and each of the others becomes a
new task, with the same project, source, trust, risk and priority, linked by the same
source_id. With one, the task stays as it is.

The splitter only looks at a task once it's queued. For an untrusted source that is after you
approve the input, so no AI reads untrusted text before you have; approving the input approves
every task split from it. Until the splitter is done, the task doesn't leave the queue. One
splitter run goes at a time, in the `run` loop.

Its failures are handled by code (failures.py), like any AI run's: a crash or timeout is tried
again once, a rate limit waits, a sign-in problem pauses the runner. An answer that can't be
used is asked for once more. When the splitter can't help, the input stays one task, with a
note saying why: splitting never holds work up for long. Only today's limits on AI runs make
it wait, and they would hold the task anyway.
"""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ai_taskyard import failures
from ai_taskyard.config import Config
from ai_taskyard.failures import Streak
from ai_taskyard.intake.base import one_line, source_label
from ai_taskyard.prompts import render
from ai_taskyard.redact import printable
from ai_taskyard.roles import (
    ActiveRun,
    block,
    describe_failure,
    finish_run,
    read_task,
    record_interrupted,
)
from ai_taskyard.runners import RunnerConfigError, RunnerSetup
from ai_taskyard.runners.base import FailureKind, RunRequest, RunResult
from ai_taskyard.store import SplitItem, Store, TaskRow, now
from ai_taskyard.watcher import Watch

SPLITTER = "splitter"  # the role, and the run's name in logs and usage
SPLIT_RUN_MINUTES = 10  # a short call: text in, task list out
MAX_SPLIT_TASKS = 10  # more requests than this in one input: it stays one task
UNUSABLE_TRIES = 2  # an answer that can't be used this often: the input stays one task
ANSWER_SCAN_CHARS = 100_000  # the end of the output searched for the answer
ANSWER_OBJECTS_TRIED = 500  # JSON objects tried there, from the end


@dataclass
class Request:
    """One separate request the splitter found in an input."""

    title: str
    what: str
    done_when: str  # Markdown list lines


@dataclass
class SplitRun:
    item: SplitItem
    run: ActiveRun


@dataclass
class SplitOutcome:
    result: RunResult
    problem: str = ""  # why the run itself failed
    unusable: str = ""  # why its answer can't be used
    requests: list[Request] = field(default_factory=list)

    @property
    def failure_kind(self) -> str | None:
        return self.result.failure_kind


class Splitter:
    """Works the splitter's queue, one run at a time, from the `run` loop."""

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
        self.current: SplitRun | None = None
        self.watch: Watch | None = None
        self.streak = Streak()
        self.retry_at = 0.0  # no new splitter run before this clock time (after a failed one)
        self.waiting_for_limits = False  # said once that today's limits hold splitting up

    @property
    def busy(self) -> bool:
        return self.current is not None

    def holds(self, task_id: str) -> bool:
        """True while the splitter still has to look at the task: it stays in the queue."""
        return self.store.split_waiting(task_id)

    def tick(self, disk_problem: str) -> None:
        self._collect()
        self._watch()
        if not disk_problem:  # a full disk pauses all new work
            self._start_next()

    def next_retry_in(self) -> float | None:
        """Seconds until a failed splitter run is tried again; None if none is waiting."""
        if self.current is None and self.retry_at > self.clock() and self._next_item():
            return self.retry_at - self.clock()
        return None

    # --- start-up and shutdown ------------------------------------------------------------

    def recover(self) -> None:
        """After a crash or reboot: record splitter runs that were cut short; they run again."""
        if self.current is not None:
            return
        for item in self.store.splits("waiting"):
            if not item.started:
                continue
            try:
                runner = self.setup.runner_for(SPLITTER).name
            except RunnerConfigError:
                runner = "?"
            record_interrupted(self.store, item.task_id, SPLITTER, runner, _parse(item.started))
            self.store.release_split(item.seq)
            self.store.add_note(
                item.task_id,
                "interrupted: AI Taskyard stopped while the splitter was running; it runs again",
            )

    def stop(self, reason: str) -> None:
        """Stop the splitter run (Ctrl-C). It runs again next time."""
        if self.current is None:
            return
        srun, self.current, self.watch = self.current, None, None
        srun.run.stop_reason = FailureKind.INTERRUPTED
        srun.run.stop_detail = f"was cut short: {reason}"
        srun.run.handle.stop()
        with contextlib.suppress(Exception):
            finish_split(self.store, srun)
        self.store.release_split(srun.item.seq)

    # --- the queue ------------------------------------------------------------------------

    def _next_item(self) -> SplitItem | None:
        """The oldest input whose task is queued. One waiting for your OK waits with it."""
        for item in self.store.splits("waiting"):
            if self.store.get_task(item.task_id).state == "queued":
                return item
        return None

    def _tidy(self) -> None:
        """Inputs whose task was cancelled (rejected) before the splitter got to it."""
        for item in self.store.splits("waiting"):
            state = self.store.get_task(item.task_id).state
            if state not in ("queued", "awaiting_approval"):
                self.store.finish_split(item.seq, "dropped", f"the task was {state} first")

    def _start_next(self) -> None:
        if self.current is not None or self.clock() < self.retry_at:
            return
        self._tidy()
        item = self._next_item()
        if item is None:
            return
        try:
            runner = self.setup.runner_for(SPLITTER)
        except RunnerConfigError as exc:
            self._one_task(item, str(exc))
            return
        if runner.name in self.store.paused_runners():
            self._one_task(item, f"the splitter's runner {runner.name} is paused")
            return
        problem = failures.limits_used_up(self.store.usage_on(now().date()), self.config.limits)
        if problem:
            if not self.waiting_for_limits:
                self.say("", f"splitting waits: {problem}")
                self.waiting_for_limits = True
            return
        self.waiting_for_limits = False
        try:
            srun = start_split(self.store, self.setup, item)
        except (RunnerConfigError, OSError) as exc:
            self._failed(item, runner.name, FailureKind.CRASH, f"it couldn't start: {exc}")
            return
        self.store.start_split(item.seq)
        self.current = srun
        self.watch = Watch(
            srun.run.handle,
            runner,
            srun.run.workdir,
            started=self.clock(),
            # It prints its answer only at the end, so a quiet run isn't a stuck one; only a
            # sign-in or permission prompt is.
            startup_s=SPLIT_RUN_MINUTES * 60,
        )
        self.say(item.task_id, f"splitter started ({runner.name}): does it ask for several things?")

    # --- the run --------------------------------------------------------------------------

    def _watch(self) -> None:
        srun, watch = self.current, self.watch
        if srun is None or watch is None or not srun.run.handle.is_running():
            return
        alarm = watch.check(self.clock())
        if alarm:
            srun.run.stop_reason, srun.run.stop_detail = alarm.kind, alarm.detail
            self.say(srun.item.task_id, f"watcher: the splitter {alarm.detail}; stopping it")
            srun.run.handle.stop()

    def _collect(self) -> None:
        if self.current is None or self.current.run.handle.is_running():
            return
        srun, self.current, self.watch = self.current, None, None
        item = srun.item
        try:
            outcome = finish_split(self.store, srun)
            if outcome.failure_kind:
                self._failed(item, srun.run.runner_name, outcome.failure_kind, outcome.problem)
                return
            failures.succeeded(self.streak)
            if outcome.unusable:
                self._unusable(item, outcome.unusable)
            else:
                self._use(item, outcome.requests)
        except Exception as exc:  # a surprise must never hold the task up
            self._one_task(item, f"AI Taskyard hit an error: {type(exc).__name__}: {exc}")

    def _unusable(self, item: SplitItem, why: str) -> None:
        tries = self.store.release_split(item.seq, unusable=True)
        if tries >= UNUSABLE_TRIES:
            self._one_task(item, f"the splitter's answer couldn't be used, {tries} times: {why}")
        else:
            self.say(item.task_id, f"the splitter's answer couldn't be used ({why}); asking again")

    def _use(self, item: SplitItem, requests: list[Request]) -> None:
        row = self.store.get_task(item.task_id)
        if row.state != "queued":  # you cancelled it meanwhile
            self.store.finish_split(item.seq, "dropped", f"the task was {row.state} first")
            return
        if len(requests) > MAX_SPLIT_TASKS:
            self._one_task(
                item,
                f"the splitter found {len(requests)} requests, more than the {MAX_SPLIT_TASKS} "
                "one input may become",
            )
            return
        if len(requests) == 1:
            outcome = "it asks for one thing, so it stays one task"
            self.store.finish_split(item.seq, "done", outcome)
            self.store.add_note(item.task_id, f"splitter: {outcome}")
            self.say(item.task_id, f"splitter: {outcome}")
            return
        ids = split_task(self.store, row, requests, item.seq)
        self.streak = Streak()
        self.say(
            row.id,
            f"splitter: its input asks for {len(ids)} things, now tasks {', '.join(ids)}. "
            f"This one is: {requests[0].title}",
        )
        for task_id, request in zip(ids[1:], requests[1:], strict=True):
            self.say(task_id, f"split from {row.id}'s input: {request.title}")

    def _failed(self, item: SplitItem, runner_name: str, kind: str, problem: str) -> None:
        """The run itself failed: mechanical, handled by code (SPEC.md 6.7)."""
        self.store.release_split(item.seq)
        if kind == FailureKind.INTERRUPTED:
            return
        if kind in (FailureKind.STALLED, FailureKind.STOPPED):
            kind = FailureKind.TIMEOUT  # tried again once, like a run that ran out of time
        decision = failures.after_failure(kind, self.streak, self.clock())
        if decision.action == failures.PAUSE_RUNNER:
            self.pause_runner(runner_name, f"it {decision.why} (the splitter)")
            self._one_task(item, f"the splitter {decision.why}")
        elif decision.action == failures.RETRY:
            self.retry_at = self.clock() + decision.wait_s
            first_line = problem.splitlines()[0].rstrip(":") if problem else kind
            self.say(item.task_id, f"the splitter {decision.why} ({first_line})")
        else:
            self._one_task(item, f"the splitter {decision.why}: {problem}")

    def _one_task(self, item: SplitItem, reason: str) -> None:
        """Give up on splitting: the input stays one task and goes on."""
        self.streak = Streak()
        self.store.finish_split(item.seq, "dropped", reason)
        note = f"not split, so it stays one task: {reason}"
        self.store.add_note(item.task_id, note)
        self.say(item.task_id, note)


# --- one splitter run --------------------------------------------------------------------------


def split_path(store: Store, seq: int) -> Path:
    """The run's working folder: empty, as the splitter only reads the prompt."""
    return store.workspace / "worktrees" / f"splitter-{seq}"


def start_split(store: Store, setup: RunnerSetup, item: SplitItem) -> SplitRun:
    runner = setup.runner_for(SPLITTER)
    path = split_path(store, item.seq)
    shutil.rmtree(path, ignore_errors=True)  # left over from an interrupted run
    path.mkdir(parents=True)
    request = RunRequest(
        role=SPLITTER,
        prompt=splitter_prompt(store, store.get_task(item.task_id)),
        workdir=path,
        timeout_s=SPLIT_RUN_MINUTES * 60,
    )
    started = now()
    handle = runner.start(request)
    return SplitRun(item, ActiveRun(item.task_id, SPLITTER, runner.name, handle, started, path))


def splitter_prompt(store: Store, row: TaskRow) -> str:
    task = read_task(store, row.id)
    came_in = source_label(row.source)
    files = sorted(p.name for p in (store.task_dir(row.id) / "source").glob("*") if p.is_file())
    if files:
        came_in += f", as the file {files[0]}"
    return render(
        SPLITTER,
        came_in=came_in,
        limit=str(MAX_SPLIT_TASKS),
        input="\n".join(block("INPUT", task.what or task.title)).rstrip(),
    )


def finish_split(store: Store, srun: SplitRun) -> SplitOutcome:
    """Record the run, read its answer, and remove its working folder."""
    result, _ = finish_run(store, srun.run, job=False)
    shutil.rmtree(srun.run.workdir, ignore_errors=True)
    outcome = SplitOutcome(result)
    if not result.ok:
        outcome.problem = describe_failure(result, srun.run.stop_detail)
        return outcome
    outcome.requests, outcome.unusable = read_answer(result.output)
    return outcome


def read_answer(output: str) -> tuple[list[Request], str]:
    """The requests in the splitter's answer, or why the answer can't be used."""
    data = _last_answer(output)
    if data is None:
        return [], 'it printed no JSON shaped {"tasks": [...]}'
    entries = data["tasks"]
    if not entries:
        return [], "it listed no tasks"
    requests = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            return [], f"task {number} isn't a JSON object"
        title, what = _text(entry.get("title")), _text(entry.get("what"))
        if not title and not what:
            return [], f"task {number} has no title and no text"
        checks = entry.get("done_when") or []
        if isinstance(checks, str):
            checks = checks.splitlines()
        if not isinstance(checks, list) or not all(isinstance(c, str) for c in checks):
            return [], f"task {number}'s done_when isn't a list of lines"
        lines = [printable(c).strip().removeprefix("- ").strip() for c in checks]
        title = one_line(title or what.splitlines()[0])
        requests.append(Request(title, what or title, "\n".join(f"- {c}" for c in lines if c)))
    return requests, ""


def _last_answer(output: str) -> dict | None:
    """The last JSON object in the output that has a "tasks" list. AI tools often print other
    text around their answer, or put it in a ``` block."""
    text = output[-ANSWER_SCAN_CHARS:]
    decoder = json.JSONDecoder()
    end = len(text)
    for _ in range(ANSWER_OBJECTS_TRIED):
        start = text.rfind("{", 0, end)
        if start < 0:
            return None
        with contextlib.suppress(json.JSONDecodeError):
            data, _ = decoder.raw_decode(text, start)
            if isinstance(data, dict) and isinstance(data.get("tasks"), list):
                return data
        end = start
    return None


def _text(value: object) -> str:
    return printable(value).strip() if isinstance(value, str) else ""


def split_task(store: Store, row: TaskRow, requests: list[Request], seq: int) -> list[str]:
    """The task becomes the first request, and each other request a new task, queued like it.
    Returns the task ids, in the order of the requests."""
    folder = store.task_dir(row.id) / "source"
    files = {p.name: p for p in sorted(folder.glob("*")) if p.is_file()}
    if row.trust == "trusted":
        why = f"{row.source} is a trusted source"
    else:
        why = f"its input was approved with {row.id}"
    with store.transaction():  # all of it is recorded, or none
        made = []
        for request in requests[1:]:
            task = store.create_task(
                title=request.title,
                project=row.project,
                source=row.source,
                source_id=row.source_id,
                trust=row.trust,
                risk=row.risk,
                priority=row.priority,
                what=request.what,
                done_when=request.done_when,
                source_files=files,
                note=f"split from {row.id}'s input ({row.source_id}) by the splitter",
            )
            store.set_state(task.id, "queued", why)
            made.append(task.id)
        ids = [row.id, *made]
        listed = ", ".join(ids)
        store.finish_split(seq, "done", f"split into {len(ids)} tasks: {listed}")
        first = requests[0]
        store.rewrite_task(
            row.id,
            title=first.title,
            what=first.what,
            done_when=first.done_when,
            reason=f"split by the splitter: its input asks for {len(ids)} things, now tasks "
            f"{listed}; this task is the first",
        )
    return ids


def _parse(stamp: str) -> datetime:
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return now()
