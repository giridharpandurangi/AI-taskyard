"""The daily log (SPEC.md 6.10): one Markdown file per day, `daily/YYYY-MM-DD.md`.

While `ai-taskyard run` runs it keeps today's file current: a summary so far at the top, then
every event of the day. At 23:55 local time the summary is finalised: kept in state.db as it
stood then, so "Needs you" and "Sources" show how the day ended. Events after that still go in
the file, which is written one last time after midnight. If `run` wasn't running at 23:55, the
day is finalised the next time it runs, and the file says so.

Everything comes from state.db, so a lost or edited file can be written again, and
`ai-taskyard log` shows today's log even when `run` isn't running.

Text that came from outside (task titles, email subjects, error messages) is made inert, so a
Markdown viewer shows it as text: never as HTML, an image, or a link whose words hide where it
goes. (A viewer may still make a bare web address clickable; it shows the address as written.)
"""

from __future__ import annotations

import re
import time as clock_time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ai_taskyard.config import Config, Limits
from ai_taskyard.intake.base import source_label
from ai_taskyard.knowledge import DRAFT, all_facts
from ai_taskyard.redact import printable
from ai_taskyard.status import (
    enabled_sources,
    source_text,
    usage_text,
    waited_text,
    waiting_for_you,
)
from ai_taskyard.store import Event, Store, now

FINALISE_AT = time(23, 55)  # SPEC.md section 12
WRITE_EVERY_S = 60  # `run` brings today's file up to date this often, if anything changed
LOOK_BACK_DAYS = 7  # days `run` missed at 23:55 are finalised when it next runs, this far back
LONGEST_TEXT = 300

SUMMARY_SECTIONS = ("Needs you", "Done", "Failed", "Caught early", "Sources", "New facts", "Usage")


def log_path(store: Store, day: date) -> Path:
    return store.workspace / "daily" / f"{day.isoformat()}.md"


def render(store: Store, config: Config | None, day: date, at: datetime | None = None) -> str:
    """The day's log: the finalised summary if there is one, else the summary so far."""
    at = at or now()
    saved = store.daily_summary(day)
    lines = [f"# AI Taskyard daily log: {day.isoformat()} ({day:%A})", ""]
    if saved is not None:
        when = saved.finalised[:16].replace("T", " ")
        if saved.late:
            lines.append(
                f"Summary finalised late, at {when}: AI Taskyard wasn't running at "
                f"{FINALISE_AT:%H:%M} that day, so Needs you and Sources show how things stood "
                "when it next ran."
            )
        else:
            lines.append(
                f"Summary finalised at {when[11:]}. Anything later that day is under Events."
            )
        summary = saved.summary
    else:
        if day < at.date():
            lines.append(
                f"This day's summary was never finalised (AI Taskyard wasn't running at "
                f"{FINALISE_AT:%H:%M}), so Needs you and Sources show how things stand now."
            )
        else:
            lines.append(f"Summary so far. It's finalised at {FINALISE_AT:%H:%M}.")
        summary = summary_text(store, config, day, at)
    lines += ["", summary.rstrip(), "", "## Events", ""]
    lines += event_lines(store, day) or ["Nothing happened."]
    return "\n".join(lines) + "\n"


def write(store: Store, config: Config | None, day: date, at: datetime | None = None) -> Path:
    """Write the day's file, if what it says has changed."""
    path = log_path(store, day)
    text = render(store, config, day, at)
    try:
        if path.read_text(encoding="utf-8") == text:
            return path
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def finalise(
    store: Store, config: Config | None, day: date, at: datetime, *, late: bool = False
) -> Path:
    """Keep the day's summary as it stands at `at`, and write the file."""
    store.save_daily_summary(day, summary_text(store, config, day, at), at, late)
    return write(store, config, day, at)


class DailyLog:
    """Keeps today's daily log current while `run` runs, and finalises each day."""

    def __init__(
        self,
        store: Store,
        config: Config | None,
        *,
        clock: Callable[[], float] = clock_time.monotonic,
        wall: Callable[[], datetime] = now,
    ):
        self.store = store
        self.config = config
        self.clock = clock
        self.wall = wall
        self.day: date | None = None  # the day whose file was written last
        self._next = 0.0

    def tick(self) -> bool:
        """Called on every pass of the run loop; brings the log up to date once a minute.
        Returns True if it did."""
        if self.clock() < self._next:
            return False
        self._next = self.clock() + WRITE_EVERY_S
        return self.update()

    def update(self) -> bool:
        at = self.wall()
        today = at.date()
        if self.day is not None and self.day < today:
            # After midnight: the day `run` was writing gets its last events.
            if self.store.daily_summary(self.day) is None:
                finalise(self.store, self.config, self.day, at, late=True)
            else:
                write(self.store, self.config, self.day, at)
        for day in self.store.active_days(today - timedelta(days=LOOK_BACK_DAYS), today):
            if self.store.daily_summary(day) is None:
                finalise(self.store, self.config, day, at, late=True)
        self.day = today
        if at.time() >= FINALISE_AT and self.store.daily_summary(today) is None:
            finalise(self.store, self.config, today, at)
        else:
            write(self.store, self.config, today, at)
        return True


# --- the summary --------------------------------------------------------------------------


@dataclass
class _Day:
    store: Store
    config: Config | None
    day: date
    at: datetime


def summary_text(store: Store, config: Config | None, day: date, at: datetime) -> str:
    """The summary sections, in the order SPEC.md 6.10 lists them."""
    today = _Day(store, config, day, at)
    parts = {
        "Needs you": _needs_you(today),
        "Done": _done(today),
        "Failed": _failed(today),
        "Caught early": _caught_early(today),
        "Sources": _sources(today),
        "New facts": _new_facts(today),
        "Usage": _usage(today),
    }
    out: list[str] = []
    for title in SUMMARY_SECTIONS:
        out += [f"## {title}", "", *(parts[title] or ["Nothing."]), ""]
    return "\n".join(out)


def _needs_you(d: _Day) -> list[str]:
    lines = []
    for item in waiting_for_you(d.store, d.at):
        waited = f"waiting {waited_text(item.waited_s(d.at))}"
        if item.highlighted(d.at):
            waited = f"**{waited}, over 2 days**"
        name = f"{item.ref} {inert(item.title)}" if item.title else inert(item.ref)
        line = f"- {name}: {item.kind}, {waited}."
        if item.why:
            line += f" Why: {inert(item.why)}."
        move = item.move_markdown or f"{item.move}."
        lines.append(line + f" Next: {move}")
    return lines


def _done(d: _Day) -> list[str]:
    lines = []
    for event in _moves_to(d, "done"):
        row = d.store.get_task(event.task_id)
        work = d.store.get_work(row.id)
        branch = f"branch `{work.branch}`" if work else "no branch"
        checks = d.store.checks_for(row.id)
        last_round = max((check.round for check in checks), default=0)
        results = ", ".join(
            f"{check.kind} {'passed' if check.passed else 'failed'}"
            for check in checks
            if check.round == last_round
        )
        lines.append(
            f"- {row.id} {inert(row.title)} ({inert(row.project)}): {branch}; "
            f"checks: {results or 'none recorded'}"
        )
    return lines


def _failed(d: _Day) -> list[str]:
    return [
        f"- {event.task_id} {inert(d.store.get_task(event.task_id).title)}: "
        f"{inert(event.message) or 'no reason recorded'}"
        for event in _moves_to(d, "failed")
    ]


def _caught_early(d: _Day) -> list[str]:
    """Problems stopped before they cost a worker run, or before a bad result went further."""
    lines: list[str] = []
    for event in d.store.events_on(d.day):
        if event.kind != "state":
            continue
        if event.from_state == "preflight" and event.to_state in ("queued", "needs_you"):
            if event.message.startswith("preflight was interrupted"):
                continue
            lines.append(f"- {event.task_id} preflight: {inert(event.message)}")
        elif event.message.startswith("the plan check failed"):
            lines.append(f"- {event.task_id} plan check: {inert(event.message)}")
    for item in d.store.decisions_on(d.day):
        if item.kind == "plan_fix":
            problems = "; ".join(line for line in item.detail.splitlines() if line.strip())
            lines.append(f"- {item.task_id} plan check: {inert(problems)}")
    for check in d.store.checks_on(d.day):
        if check.kind == "evidence" and not check.passed:
            lines.append(
                f"- {check.task_id} evidence check, round {check.round}: {inert(check.detail)}"
            )
    return list(dict.fromkeys(lines))  # once each, in order


def _sources(d: _Day) -> list[str]:
    healths = d.store.source_health()
    counts = d.store.source_checks_on(d.day)
    lines = []
    for adapter in dict.fromkeys([*enabled_sources(d.config, d.store), *counts]):
        ok, failed = counts.get(adapter, (0, 0))
        total = ok + failed
        checks = f"{total} check{'s' if total != 1 else ''} that day, {failed} failed"
        health = source_text(healths.get(adapter))
        lines.append(f"- {source_label(adapter)}: {inert(health)}. {checks}.")
    return lines


def _new_facts(d: _Day) -> list[str]:
    facts = all_facts(d.store)[0]
    new = [fact for fact in facts if fact.created == d.day.isoformat()]
    lines = [
        f"- {fact.id} ({fact.status}, {inert(fact.scope)}): {inert(fact.summary)}" for fact in new
    ]
    drafts = sum(1 for fact in facts if fact.status == DRAFT)
    if drafts:
        lines.append(
            f"Drafts waiting for review in all: {drafts}. See `ai-taskyard facts list --status "
            "draft`, then `facts confirm` or `facts retire` each."
        )
    return lines


def _usage(d: _Day) -> list[str]:
    runs = d.store.runs_on(d.day)
    if not runs:
        return []
    per_task: dict[str, list[float]] = {}
    for run in runs:
        key = run.task_id or ""
        per_task.setdefault(key, []).append(run.duration_s)
    lines = []
    for task_id in sorted(per_task, key=lambda key: (key == "", key)):
        durations = per_task[task_id]
        who = task_id or "Shared runs (orchestrator calls for several tasks)"
        lines.append(f"- {who}: {_runs(len(durations))}, {_minutes(sum(durations))}")
    limits = d.config.limits if d.config else Limits()
    lines.append(f"- In all: {usage_text(d.store, limits, d.day)}")
    return lines


def _moves_to(d: _Day, state: str) -> list[Event]:
    """The day's moves to one state, the last one per task."""
    moves = {
        event.task_id: event
        for event in d.store.events_on(d.day)
        if event.kind == "state" and event.to_state == state
    }
    return list(moves.values())


# --- events -------------------------------------------------------------------------------


def event_lines(store: Store, day: date) -> list[str]:
    """Every task event and every piece of news on the day, in time order. Times are to the
    second; within one second, task events come before news."""
    entries: list[tuple[str, str]] = []
    for event in store.events_on(day):
        if event.kind == "state":
            what = f"{event.from_state} -> {event.to_state}"
        elif event.kind == "created":
            what = "created"
        else:
            what = "note"
        message = f": {inert(event.message)}" if event.message else ""
        entries.append((event.at, f"{event.task_id} {what}{message}"))
    entries += [(news.at, inert(news.message)) for news in store.news_on(day)]
    entries.sort(key=lambda entry: _sort_key(entry[0]))  # stable: same second keeps the order
    return [f"- {stamp[11:19]} {text}" for stamp, text in entries]


def _sort_key(stamp: str) -> datetime:
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return datetime.min.replace(tzinfo=now().tzinfo)
    return when if when.tzinfo else when.astimezone()


# --- text ---------------------------------------------------------------------------------


def inert(text: str) -> str:
    """Text from outside, on one line, that a Markdown viewer shows as plain text: no HTML,
    images or links. `<`, `>`, `[` and `]` become character references, which viewers show as
    the characters themselves. Inside `code` they would show as written, so backticks are kept
    only where they can't matter: in text with nothing else to escape, whose backticks pair up
    on their own."""
    one_line = " ".join(printable(text).split())
    if len(one_line) > LONGEST_TEXT:
        one_line = one_line[:LONGEST_TEXT].rstrip() + " ..."
    escaped = (
        one_line.replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
    )
    runs = re.findall(r"`+", one_line)
    if escaped != one_line or len(runs) % 2 or any(run != "`" for run in runs):
        escaped = escaped.replace("`", "&#96;")
    return escaped


def _runs(count: int) -> str:
    return f"{count} run{'s' if count != 1 else ''}"


def _minutes(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min"
