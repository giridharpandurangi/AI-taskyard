"""What every intake adapter shares (SPEC.md 6.1): the incoming item, checking a source, its
first connection and health, trust, and turning items into tasks.

An adapter only finds new input and says where it came from. The core checks each source on
its own timer and records every check as OK or failed: after 3 failed checks in a row the
source is unhealthy and needs you, and it is checked less and less often until it works again.
The first time a source is switched on, whatever is already in it is skipped, unless its
`import_existing` is set, so connecting a full source never floods the queue. Then the core
reads each input, picks the title and project, applies trust and risk rules, creates the task
and sets its first state. An input that may ask for several things also waits for the splitter
(split.py) before it leaves the queue.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from ai_taskyard.config import Config, SourceSettings
from ai_taskyard.intake.read import read_file
from ai_taskyard.models import (
    PRIORITIES,
    RISK_LEVELS,
    Task,
    TaskFileError,
    split_front_matter,
    split_sections,
)
from ai_taskyard.store import Store

MAX_TITLE = 80
UNHEALTHY_AFTER = 3  # failed checks in a row (SPEC.md section 12)
SOURCE_LABELS = {"folder": "the inbox folder", "email": "the mailbox"}  # for people


def source_label(adapter: str) -> str:
    return SOURCE_LABELS.get(adapter, f"the {adapter} source")


MAX_CHECK_WAIT_S = 30 * 60  # the longest wait between checks of a failing source


@dataclass
class IncomingItem:
    """One input from one adapter, before it becomes a task."""

    adapter: str  # cli | folder | ...
    source_id: str
    trusted: bool
    file: Path | None = None  # the original input, if it is a file
    file_name: str = ""  # its original name, if the adapter renamed it
    typed_text: str = ""  # input typed on the command line
    # The input's text, if the adapter has read it itself (an email: its body and attachments).
    # The original stays in `file`.
    text: str | None = None
    title: str | None = None  # set by the adapter if it knows it (e.g. typed on the CLI)
    project: str | None = None
    risk: str | None = None
    notes: list[str] = field(default_factory=list)
    # Why this input needs your approval even though its source is trusted (an email whose
    # sender the mail server couldn't confirm).
    untrusted_because: str = ""
    project_hint: str = "set `project:` in the file's front matter"  # when none is given

    @property
    def name(self) -> str:
        """The original file name, or an empty string for typed input."""
        if self.file is None:
            return ""
        return self.file_name or self.file.name


class Adapter(Protocol):
    name: str  # as in config.toml: [intake.NAME]
    label: str  # for people: "the inbox folder"
    check_every_s: float
    skip_hint: str  # where skipped inputs are, and how to take one in after all
    problems: list[str]  # set by poll(): inputs it couldn't take this time (tried again later)
    news: list[str]  # set by poll(): what you should hear about the source (skipped inputs)
    more_waiting: bool  # set by poll(): it stopped early, so check again soon

    def skip_existing(self) -> list[str]:
        """First connection: mark what's in the source now as seen. Returns what was skipped."""
        ...

    def poll(self) -> list[IncomingItem]:
        """Check the source and return new inputs. Raises OSError if the source can't be read."""
        ...


@dataclass
class IntakeReport:
    tasks: list[Task] = field(default_factory=list)
    # Each new task's state right after intake, and why, if it waits for your OK.
    states: dict[str, str] = field(default_factory=dict)
    waiting_because: dict[str, str] = field(default_factory=dict)
    news: list[str] = field(default_factory=list)  # about the sources themselves


def check_wait(every_s: float, failed_in_row: int) -> float:
    """Seconds until a source's next check: its usual wait, doubled for each failed check in
    a row, up to MAX_CHECK_WAIT_S (or its usual wait, if that's longer)."""
    return min(every_s * 2 ** min(failed_in_row, 20), max(MAX_CHECK_WAIT_S, every_s))


class Intake:
    """Checks every switched-on intake source when it's due, and turns new inputs into tasks."""

    def __init__(
        self,
        store: Store,
        config: Config,
        *,
        settle_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.store = store
        self.config = config
        self.settle_seconds = settle_seconds
        self.clock = clock
        self.due: dict[str, float] = {}  # adapter -> clock time of its next check

    def check(self, force: bool = False) -> IntakeReport:
        """Check the sources that are due (all of them with `force`)."""
        report = IntakeReport()
        for adapter, settings in self._sources():
            if not force and self.clock() < self.due.get(adapter.name, 0.0):
                continue
            items, failed_in_row = self._check_source(adapter, settings, report)
            wait = check_wait(adapter.check_every_s, failed_in_row)
            if adapter.more_waiting and not failed_in_row:
                wait = 0.0
            self.due[adapter.name] = self.clock() + wait
            for item in items:
                try:
                    self._take(item, report)
                except Exception as exc:  # one bad input must not stop intake, or the loop
                    self.store.finish_source(item.source_id)  # never tried again
                    kept = f"; the original is kept at {item.file}" if item.file else ""
                    report.news.append(
                        f"{item.name or item.source_id} from {adapter.label} couldn't be turned "
                        f"into a task ({_failure(exc)}). It won't be tried again{kept}"
                    )
        return report

    def _sources(self) -> list[tuple[Adapter, SourceSettings]]:
        from ai_taskyard.intake.email_imap import EmailAdapter
        from ai_taskyard.intake.folder import FolderAdapter

        sources: list[tuple[Adapter, SourceSettings]] = []
        if self.config.folder.enabled:
            folder = FolderAdapter(self.store, self.config, settle_seconds=self.settle_seconds)
            sources.append((folder, self.config.folder))
        if self.config.email.enabled:
            sources.append((EmailAdapter(self.store, self.config), self.config.email))
        return sources

    def _check_source(
        self, adapter: Adapter, settings: SourceSettings, report: IntakeReport
    ) -> tuple[list[IncomingItem], int]:
        """One check: connect the first time, then poll. Returns the new inputs and the
        source's failed checks in a row."""
        items: list[IncomingItem] = []
        problem = ""
        try:
            if not self.store.is_connected(adapter.name):
                report.news.append(self._connect(adapter, settings))
            items = adapter.poll()
            problem = "; ".join(adapter.problems)
        except OSError as exc:  # the adapter's own errors are written for people
            problem = str(exc) or type(exc).__name__
        except Exception as exc:  # anything else is recorded too, and retried, never fatal
            problem = _failure(exc)
        report.news.extend(adapter.news)  # even if the check failed part-way
        was = self.store.source_health().get(adapter.name)
        health = self.store.record_source_check(
            adapter.name, problem, unhealthy_after=UNHEALTHY_AFTER
        )
        if problem and health.failed_in_row == UNHEALTHY_AFTER:
            report.news.append(
                f"{adapter.label} failed {UNHEALTHY_AFTER} checks in a row ({problem}). It needs "
                "you; AI Taskyard keeps trying, less often"
            )
        elif not problem and was is not None and not was.healthy:
            report.news.append(f"{adapter.label} works again")
        return items, health.failed_in_row

    def _connect(self, adapter: Adapter, settings: SourceSettings) -> str:
        if settings.import_existing:
            self.store.connect_source(adapter.name)
            return (
                f"{adapter.label} is switched on for the first time; what's already in it "
                "becomes tasks (import_existing = true)"
            )
        skipped = adapter.skip_existing()
        self.store.connect_source(adapter.name)
        news = f"{adapter.label} is switched on for the first time"
        if not skipped:
            return news
        more = f" and {len(skipped) - 5} more" if len(skipped) > 5 else ""
        shown = ", ".join(skipped[:5]) + more
        return f"{news}; what was already in it is skipped ({shown}): {adapter.skip_hint}"

    def _take(self, item: IncomingItem, report: IntakeReport) -> None:
        for task in accept(self.store, self.config, item):
            report.tasks.append(task)
            state = self.store.get_task(task.id).state
            report.states[task.id] = state
            if state == "awaiting_approval":
                report.waiting_because[task.id] = self.store.events(task.id)[-1].message
        self.store.finish_source(item.source_id)


@dataclass
class _Content:
    title: str
    what: str
    done_when: str
    meta: dict
    readable: bool
    unreadable_why: str
    notes: list[str]
    # Text that may ask for several things: not empty, and not written as a task file (a
    # title in its front matter, or task sections), which says what the one task is.
    may_split: bool


def accept(store: Store, config: Config, item: IncomingItem) -> list[Task]:
    """Turn one incoming item into tasks and give each its first state.

    Trusted sources go to `queued`. Untrusted sources (or inputs the adapter doesn't trust,
    like an email whose sender wasn't confirmed), and inputs with a problem you need to see
    (unreadable file, no project), go to `awaiting_approval` with the reason recorded.
    An input that may ask for several things also joins the splitter's queue; the splitter
    looks at it once the task is queued (for an untrusted source: once you approve it).
    """
    try:
        content = _read(item)
    except Exception as exc:  # held as "can't be read" for you to look at, not fatal
        title = one_line(Path(item.name).stem if item.name else "") or "Untitled task"
        why = f"reading it failed ({_failure(exc)})"
        content = _Content(title, title, "", {}, False, why, [], False)
    notes = list(item.notes) + content.notes  # recorded on the task
    problems: list[str] = []  # these also hold the task for you to look at

    if not content.readable:
        problems.append(f"{item.name} can't be read: {content.unreadable_why}")
    project = item.project or _text_field(content.meta, "project") or ""
    if not project and len(config.projects) == 1:
        project = next(iter(config.projects))
    if not project:
        problems.append(f"no project given: {item.project_hint}")
    elif project not in config.projects:
        problems.append(f"project {project!r} is not in config.toml")
    notes += problems

    trusted = item.trusted and not item.untrusted_because
    risk = item.risk or _choice(content.meta, "risk", RISK_LEVELS, notes)
    if not trusted and risk in (None, "low"):
        risk = "normal"  # tasks from untrusted sources are never low risk (SPEC.md 6.2)
    priority = _choice(content.meta, "priority", PRIORITIES, notes) or "normal"

    source_files = {item.name: item.file} if item.file else None
    source_texts = {"typed.txt": item.typed_text + "\n"} if item.typed_text else None
    task = store.create_task(
        title=content.title,
        project=project,
        source=item.adapter,
        source_id=item.source_id,
        trust="trusted" if trusted else "needs-approval",
        risk=risk,
        priority=priority,
        what=content.what,
        done_when=content.done_when,
        source_files=source_files,
        source_texts=source_texts,
        note=f"from {item.adapter}" + (f" ({item.name})" if item.file else ""),
    )
    for note in notes:
        store.add_note(task.id, note)
    if content.may_split and not problems and item.adapter != "cli":  # SPEC.md 6.1
        store.add_split(task.id)

    if problems:
        store.set_state(task.id, "awaiting_approval", "needs a look: " + "; ".join(problems))
    elif trusted:
        store.set_state(task.id, "queued", f"{item.adapter} is a trusted source")
    else:
        why = [] if item.trusted else [f"{item.adapter} is not a trusted source"]
        why += [item.untrusted_because] if item.untrusted_because else []
        store.set_state(task.id, "awaiting_approval", "; ".join(why))
    return [task]


def _read(item: IncomingItem) -> _Content:
    notes: list[str] = []
    meta: dict = {}
    readable, unreadable_why = True, ""
    if item.text is not None:
        text = item.text
    elif item.file is not None:
        result = read_file(item.file)
        readable = result.readable
        if not readable:
            unreadable_why = result.note
        elif result.note:
            notes.append(f"{item.name}: {result.note}")
        text = result.text
    else:
        text = item.typed_text

    body = text
    if readable and text:
        try:
            meta, body = split_front_matter(text)
        except TaskFileError as exc:
            notes.append(f"front matter ignored: {exc}")
            meta, body = {}, text

    sections = split_sections(body)
    has_sections = "what" in sections or "done when" in sections
    if has_sections:
        # Without a `## What` heading, the text before the first heading is the description.
        # Other sections (steps, notes, attachments) are kept at the end of it.
        what = sections.get("what") or sections.get("", "")
        what = "\n\n".join(filter(None, [what, _other_sections(body)]))
    else:
        what = body.strip()
    done_when = sections.get("done when", "")

    title = item.title or _text_field(meta, "title") or _title_from_text(body)
    if not title and item.file is not None:
        title = Path(item.name).stem
    title = one_line(title or "Untitled task")
    if not what:
        what = title
    task_file = has_sections or bool(_text_field(meta, "title"))
    may_split = readable and bool(body.strip()) and not task_file
    return _Content(title, what, done_when, meta, readable, unreadable_why, notes, may_split)


def _other_sections(body: str) -> str:
    """The `## ` sections of a task file other than What and Done when, headings and all."""
    kept: list[str] = []
    keep = False
    for line in body.splitlines():
        if line.startswith("## "):
            keep = line[3:].strip().lower() not in ("what", "done when")
        if keep:
            kept.append(line)
    return "\n".join(kept).strip()


def _title_from_text(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and stripped != "---":
            return stripped.lstrip("#").strip()
    return ""


def one_line(text: str) -> str:
    title = " ".join(text.split())
    if len(title) > MAX_TITLE:
        title = title[: MAX_TITLE - 3].rstrip() + "..."
    return title


def _text_field(meta: dict, key: str) -> str | None:
    """A front matter value as text. Only plain values count (text, a number, true or false,
    a date): a list or table is ignored, as the YAML could be built to be huge as text."""
    value = meta.get(key)
    if not isinstance(value, (str, int, float, date)):  # bool is an int
        return None
    return str(value).strip() or None


def _failure(exc: BaseException) -> str:
    """What went wrong, short enough for a note."""
    text = " ".join(str(exc).split())[:200]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _choice(meta: dict, key: str, allowed: tuple[str, ...], notes: list[str]) -> str | None:
    value = _text_field(meta, key)
    if value is None:
        return None
    if value.lower() not in allowed:
        notes.append(f"{key} {value!r} ignored: use one of {', '.join(allowed)}")
        return None
    return value.lower()
