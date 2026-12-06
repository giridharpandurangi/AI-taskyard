"""`ai-taskyard status` (SPEC.md 6.10): one screen on how things stand right now.

It also gathers what waits for you, oldest first, which the daily log shares. Everything comes
from state.db, so `status` works whether or not `ai-taskyard run` is running. `run` records
when its watcher last looked at the running jobs, and when each job last showed activity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from ai_taskyard.config import Config, Limits
from ai_taskyard.failures import limits_used_up
from ai_taskyard.intake.base import source_label
from ai_taskyard.models import STATES
from ai_taskyard.redact import printable
from ai_taskyard.roles.worker import open_questions
from ai_taskyard.store import SourceHealth, Store, now

HIGHLIGHT_AFTER_S = 2 * 24 * 3600  # "Needs you" items waiting this long stand out (SPEC.md 12)
QUIET_RUN_S = 5 * 60  # `run` records that its watcher looked once a minute; longer is a worry
LONGEST_REASON = 160

# Keys in state.db's meta table, written by `run`.
RUN_STARTED = "run_started"
RUN_STOPPED = "run_stopped"
WATCHER_RAN = "watcher_ran"

# What you can do about a task waiting for you, by state. Each `...` is an ai-taskyard command.
YOUR_MOVE = {
    "awaiting_approval": "`approve {id}` or `reject {id}`",
    "awaiting_signoff": "`signoff {id}` or `send-back {id} --notes ...`",
    "needs_you": "`show {id}`, fix what it needs, then `retry {id}`; or `fail {id}` to give up",
}
ANSWER_MOVE = '`show {id}`, then `answer {id} --text "..."`'


def plain_move(move: str, task_id: str) -> str:
    """A move for the terminal: ai-taskyard approve T-0002 or reject T-0002."""
    return "ai-taskyard " + move.format(id=task_id).replace("`", "")


def markdown_move(move: str, task_id: str) -> str:
    """A move for Markdown, each command whole: `ai-taskyard approve T-0002` or ..."""
    return re.sub(r"`([^`]+)`", r"`ai-taskyard \1`", move.format(id=task_id))


@dataclass
class Waiting:
    """Something that waits for you: a task, a paused runner or an unhealthy intake source."""

    ref: str  # T-0004, a runner's name, or a source's label
    kind: str  # the task's state, "paused runner" or "unhealthy source"
    since: datetime
    title: str  # the task's title; empty for runners and sources
    why: str
    move: str  # what you can do, with the `ai-taskyard` command where there is one
    move_markdown: str = ""  # the same with each command in `backticks`, for the daily log

    def waited_s(self, at: datetime) -> float:
        return max(0.0, (at - self.since).total_seconds())

    def highlighted(self, at: datetime) -> bool:
        return self.waited_s(at) > HIGHLIGHT_AFTER_S


def waiting_for_you(store: Store, at: datetime | None = None) -> list[Waiting]:
    """What waits for you, oldest first."""
    at = at or now()
    items: list[Waiting] = []
    for state in YOUR_MOVE:
        for row in store.list_tasks(state):
            move = store.last_move(row.id)
            since = _parse(move.at, at) if move else _parse(row.updated, at)
            why = move.message if move else ""
            how = YOUR_MOVE[state]
            if state == "needs_you" and open_questions(store, row.id):
                how = ANSWER_MOVE
                why = why or "the worker asked a question"
            items.append(
                Waiting(
                    row.id,
                    state,
                    since,
                    row.title,
                    _short(why),
                    plain_move(how, row.id),
                    markdown_move(how, row.id),
                )
            )
    for runner in store.paused_runners().values():
        items.append(
            Waiting(
                runner.name,
                "paused runner",
                _parse(runner.since, at),
                "",
                _short(runner.reason),
                "fix it, then retry the tasks that wait for it",
            )
        )
    for health in store.source_health().values():
        if not health.healthy:
            items.append(
                Waiting(
                    source_label(health.adapter),
                    "unhealthy source",
                    _parse(health.unhealthy_since, at),
                    "",
                    _short(
                        f"{health.failed_in_row} failed checks in a row; "
                        f"last error: {health.last_error}"
                    ),
                    "fix it; AI Taskyard keeps trying it",
                )
            )
    return sorted(items, key=lambda item: item.since)


def waited_text(seconds: float) -> str:
    """How long something has waited, roughly: 5 min, 3 h, 4 days."""
    if seconds < 60:
        return "under 1 min"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    if seconds < HIGHLIGHT_AFTER_S:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} days"


def run_loop_text(store: Store, at: datetime) -> str:
    """Whether `ai-taskyard run` is running, from what it recorded."""
    started, stopped = store.meta(RUN_STARTED), store.meta(RUN_STOPPED)
    looked = store.meta(WATCHER_RAN)
    if not started:
        return "has never run on this workspace"
    if stopped and _parse(stopped, at) >= _parse(started, at):
        return f"not running; it stopped at {_clock(stopped)}"
    last = _parse(looked or started, at)
    quiet = (at - last).total_seconds()
    if quiet <= QUIET_RUN_S:
        return f"running; the watcher last looked {_ago(quiet)}"
    return (
        f"no sign of it since {_clock(looked or started)}: it may have stopped without "
        "saying so (a crash or a reboot)"
    )


def usage_text(store: Store, limits: Limits, day: date) -> str:
    usage = store.usage_on(day)
    text = (
        f"{usage.runs} of {limits.daily_max_runs} AI runs; "
        f"{usage.runtime_s / 3600:.1f} of {limits.daily_max_runtime_hours:g} AI hours"
    )
    if usage.cost:
        text += f"; cost {usage.cost:.2f} (as the tools reported it)"
    used_up = limits_used_up(usage, limits)
    if used_up:
        text += f". {used_up[0].upper()}{used_up[1:]}: new tasks wait until tomorrow"
    return text


def source_text(health: SourceHealth | None) -> str:
    """One intake source's health, in a few words."""
    if health is None or not health.last_check:
        return "not checked yet"
    if not health.healthy:
        return (
            f"UNHEALTHY since {_clock(health.unhealthy_since)}, {health.failed_in_row} failed "
            f"checks in a row; last error: {_short(health.last_error)}"
        )
    if health.failed_in_row:
        return f"last check failed ({health.failed_in_row} in a row): {_short(health.last_error)}"
    return f"healthy, last checked {_clock(health.last_check)}"


def enabled_sources(config: Config | None, store: Store) -> list[str]:
    """The intake sources that are switched on (or, without a config, ever checked)."""
    if config is None:
        return sorted(store.source_health())
    adapters = []
    if config.folder.enabled:
        adapters.append("folder")
    if config.email.enabled:
        adapters.append("email")
    return adapters


def status_lines(
    store: Store, config: Config | None, at: datetime | None = None, config_problem: str = ""
) -> list[str]:
    """The `status` screen."""
    at = at or now()
    lines = [f"AI Taskyard status at {at:%Y-%m-%d %H:%M} ({store.workspace})"]
    if config_problem:
        lines.append(f"config.toml has a problem: {config_problem}")
    lines.append(f"Run loop:   {run_loop_text(store, at)}")

    rows = store.list_tasks()
    counts = {state: sum(1 for row in rows if row.state == state) for state in STATES}
    shown = ", ".join(f"{n} {state}" for state, n in counts.items() if n)
    lines.append(f"Tasks:      {shown or 'none yet'}")

    waiting = waiting_for_you(store, at)
    if waiting:
        lines.append("Needs you, oldest first:")
        for item in waiting:
            waited = waited_text(item.waited_s(at))
            mark = "  <- over 2 days" if item.highlighted(at) else ""
            name = f"{item.ref}  {item.title}" if item.title else item.ref
            lines.append(f"  {name}")
            lines.append(f"      {item.kind}, waiting {waited}{mark}")
            if item.why:
                lines.append(f"      why: {item.why}")
            lines.append(f"      next: {item.move}")
    else:
        lines.append("Needs you:  nothing")

    jobs = store.jobs()
    if jobs:
        lines.append("Running:")
        for job in jobs:
            ran = waited_text((at - _parse(job.started, at)).total_seconds())
            runner = f" ({job.runner})" if job.runner else ""
            active = (
                f"; last activity {_ago((at - _parse(job.last_activity, at)).total_seconds())}"
                if job.last_activity
                else ""
            )
            lines.append(f"  {job.task_id}  {job.kind}{runner}, for {ran}{active}")
    else:
        lines.append("Running:    nothing")

    healths = store.source_health()
    sources = enabled_sources(config, store)
    if sources:
        lines.append("Intake:")
        for adapter in sources:
            lines.append(f"  {source_label(adapter)}: {source_text(healths.get(adapter))}")
    else:
        lines.append("Intake:     no source switched on besides `ai-taskyard add`")

    waiting_items = store.decisions("waiting")
    taken = store.decisions("taken")
    queue = f"{len(waiting_items)} waiting for the orchestrator"
    if taken:
        queue += f", {len(taken)} being decided now"
    lines.append(f"Decisions:  {queue}")

    limits = config.limits if config else Limits()
    lines.append(f"Today:      {usage_text(store, limits, at.date())}")
    return [printable(line) for line in lines]


def _short(text: str) -> str:
    one_line = " ".join(text.split())
    if len(one_line) > LONGEST_REASON:
        return one_line[:LONGEST_REASON].rstrip() + " ..."
    return one_line


def _parse(stamp: str, fallback: datetime) -> datetime:
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return fallback
    return when if when.tzinfo else when.astimezone()


def _clock(stamp: str) -> str:
    """2026-12-01T10:15:00+05:30 -> 2026-12-01 10:15"""
    return stamp[:16].replace("T", " ")


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{int(seconds)} s ago"
    return f"{waited_text(seconds)} ago"
