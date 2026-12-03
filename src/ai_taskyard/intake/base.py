"""What every intake adapter shares: the incoming item, trust, and turning items into tasks.

An adapter only finds new input and says where it came from. The core reads the file, picks
the title and project, applies trust and risk rules, creates the task and sets its first state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ai_taskyard.config import Config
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


@dataclass
class IncomingItem:
    """One input from one adapter, before it becomes a task."""

    adapter: str  # cli | folder | ...
    source_id: str
    trusted: bool
    file: Path | None = None  # the original input, if it is a file
    file_name: str = ""  # its original name, if the adapter renamed it
    typed_text: str = ""  # input typed on the command line
    title: str | None = None  # set by the adapter if it knows it (e.g. typed on the CLI)
    project: str | None = None
    risk: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        """The original file name, or an empty string for typed input."""
        if self.file is None:
            return ""
        return self.file_name or self.file.name


class Adapter(Protocol):
    name: str

    def poll(self) -> list[IncomingItem]:
        """Check the source and return new inputs."""
        ...


@dataclass
class _Content:
    title: str
    what: str
    done_when: str
    meta: dict
    readable: bool
    unreadable_why: str
    notes: list[str]


def accept(store: Store, config: Config, item: IncomingItem) -> list[Task]:
    """Turn one incoming item into tasks and give each its first state.

    Trusted sources go to `queued`. Untrusted sources, and inputs with a problem you need to
    see (unreadable file, no project), go to `awaiting_approval` with the reason recorded.
    """
    content = _read(item)
    notes = list(item.notes) + content.notes  # recorded on the task
    problems: list[str] = []  # these also hold the task for you to look at

    if not content.readable:
        problems.append(f"{item.name} can't be read: {content.unreadable_why}")
    project = item.project or _text_field(content.meta, "project") or ""
    if not project and len(config.projects) == 1:
        project = next(iter(config.projects))
    if not project:
        problems.append("no project given: set `project:` in the file's front matter")
    elif project not in config.projects:
        problems.append(f"project {project!r} is not in config.toml")
    notes += problems

    risk = item.risk or _choice(content.meta, "risk", RISK_LEVELS, notes)
    if not item.trusted and risk in (None, "low"):
        risk = "normal"  # tasks from untrusted sources are never low risk (SPEC.md 6.2)
    priority = _choice(content.meta, "priority", PRIORITIES, notes) or "normal"

    source_files = {item.name: item.file} if item.file else None
    source_texts = {"typed.txt": item.typed_text + "\n"} if item.typed_text else None
    task = store.create_task(
        title=content.title,
        project=project,
        source=item.adapter,
        source_id=item.source_id,
        trust="trusted" if item.trusted else "needs-approval",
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

    if problems:
        store.set_state(task.id, "awaiting_approval", "needs a look: " + "; ".join(problems))
    elif item.trusted:
        store.set_state(task.id, "queued", f"{item.adapter} is a trusted source")
    else:
        store.set_state(task.id, "awaiting_approval", f"{item.adapter} is not a trusted source")
    return [task]


def _read(item: IncomingItem) -> _Content:
    notes: list[str] = []
    meta: dict = {}
    readable, unreadable_why = True, ""
    if item.file is not None:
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
    # Without a `## What` heading, the text before the first heading is the description.
    what = (sections.get("what") or sections.get("", "")) if has_sections else body.strip()
    done_when = sections.get("done when", "")

    title = item.title or _text_field(meta, "title") or _title_from_text(body)
    if not title and item.file is not None:
        title = Path(item.name).stem
    title = _one_line(title or "Untitled task")
    if not what:
        what = title
    return _Content(title, what, done_when, meta, readable, unreadable_why, notes)


def _title_from_text(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and stripped != "---":
            return stripped.lstrip("#").strip()
    return ""


def _one_line(text: str) -> str:
    title = " ".join(text.split())
    if len(title) > MAX_TITLE:
        title = title[: MAX_TITLE - 3].rstrip() + "..."
    return title


def _text_field(meta: dict, key: str) -> str | None:
    value = meta.get(key)
    if value is None:
        return None
    return str(value).strip() or None


def _choice(meta: dict, key: str, allowed: tuple[str, ...], notes: list[str]) -> str | None:
    value = _text_field(meta, key)
    if value is None:
        return None
    if value.lower() not in allowed:
        notes.append(f"{key} {value!r} ignored: use one of {', '.join(allowed)}")
        return None
    return value.lower()
