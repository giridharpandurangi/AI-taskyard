"""Task states (SPEC.md section 5) and the task file format (SPEC.md section 6.14)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

import yaml

# --- Task states (SPEC.md section 5) -------------------------------------------------------

STATES = (
    "new",
    "awaiting_approval",
    "queued",
    "preflight",
    "planning",
    "working",
    "checking",
    "awaiting_signoff",
    "closing",
    "done",
    "needs_you",
    "failed",
    "cancelled",
)

FINAL_STATES = frozenset({"done", "failed", "cancelled"})

# Where "failure handling" (SPEC.md 6.7) can send a task: retry or restart (queued / working),
# re-plan (planning), escalate (needs_you), or give up (failed).
_FAILURE_HANDLING = {"queued", "planning", "working", "needs_you", "failed"}

# The "Moves to" column of the state table in SPEC.md section 5.
TRANSITIONS: dict[str, frozenset[str]] = {
    "new": frozenset({"awaiting_approval", "queued"}),
    "awaiting_approval": frozenset({"queued", "cancelled"}),
    "queued": frozenset({"preflight"}),
    "preflight": frozenset({"planning", "queued", "needs_you"}),
    "planning": frozenset({"working", "needs_you"}),
    "working": frozenset({"checking", "needs_you"} | _FAILURE_HANDLING),
    "checking": frozenset({"awaiting_signoff", "closing"} | _FAILURE_HANDLING),
    "awaiting_signoff": frozenset({"closing", "working"}),
    # "back to the step that's missing"
    "closing": frozenset({"done", "working", "checking", "awaiting_signoff"}),
    "done": frozenset(),
    "needs_you": frozenset({"queued", "failed", "cancelled"}),  # `failed`: you gave up (`fail`)
    "failed": frozenset({"queued"}),  # `retry`
    "cancelled": frozenset(),
}


def can_move(from_state: str, to_state: str) -> bool:
    """True if a task may move from one state to another.

    Besides the table, you can always cancel a task that isn't finished yet.
    """
    if to_state == "cancelled" and from_state not in FINAL_STATES:
        return True
    return to_state in TRANSITIONS.get(from_state, frozenset())


# --- Task fields ----------------------------------------------------------------------------

RISK_LEVELS = ("low", "normal", "high")
PRIORITIES = ("low", "normal", "high")
TRUST_VALUES = ("trusted", "needs-approval")

TASK_ID_RE = re.compile(r"^T-\d{4,}$")
SOURCE_ID_RE = re.compile(r"^S-\d{4,}$")


def format_task_id(number: int) -> str:
    return f"T-{number:04d}"


def format_source_id(number: int) -> str:
    return f"S-{number:04d}"


class TaskFileError(ValueError):
    """A task file, or the front matter of an input file, could not be read."""


@dataclass
class Task:
    id: str
    title: str
    project: str
    source: str
    source_id: str
    trust: str
    risk: str | None  # None until you or the orchestrator set it
    priority: str
    created: datetime
    what: str = ""
    done_when: str = ""
    parent: str | None = None  # the task this one is a child task of (SPEC.md 6.4)

    def validate(self) -> None:
        if not TASK_ID_RE.match(self.id):
            raise TaskFileError(f"bad task id {self.id!r} (expected T-0001)")
        if not self.title.strip():
            raise TaskFileError("title is empty")
        if not SOURCE_ID_RE.match(self.source_id):
            raise TaskFileError(f"bad source_id {self.source_id!r} (expected S-0001)")
        if self.trust not in TRUST_VALUES:
            raise TaskFileError(f"trust must be one of {', '.join(TRUST_VALUES)}")
        if self.risk is not None and self.risk not in RISK_LEVELS:
            raise TaskFileError(f"risk must be one of {', '.join(RISK_LEVELS)}")
        if self.priority not in PRIORITIES:
            raise TaskFileError(f"priority must be one of {', '.join(PRIORITIES)}")
        if self.parent is not None and not TASK_ID_RE.match(self.parent):
            raise TaskFileError(f"bad parent task id {self.parent!r} (expected T-0001)")

    def to_markdown(self) -> str:
        """Render the task in the standard task file format (SPEC.md 6.14)."""
        self.validate()
        fields = [
            ("id", self.id),
            ("title", self.title),
            ("project", self.project),
            ("source", self.source),
            ("source_id", self.source_id),
            ("trust", self.trust),
            ("risk", self.risk),
            ("priority", self.priority),
            ("created", self.created),
        ]
        if self.parent:
            fields.append(("parent", self.parent))
        lines = ["---"]
        for key, value in fields:
            rendered = yaml_scalar(value)
            lines.append(f"{key}: {rendered}" if rendered else f"{key}:")
        lines.append("---")
        lines.append("## What")
        if self.what.strip():
            lines.append(_inside_section(self.what))
        lines.append("")
        lines.append("## Done when")
        if self.done_when.strip():
            lines.append(_inside_section(self.done_when))
        return "\n".join(lines) + "\n"

    @classmethod
    def from_markdown(cls, text: str) -> Task:
        """Read a task file written in the standard format."""
        meta, body = split_front_matter(text)
        if not meta:
            raise TaskFileError("task file has no front matter")
        missing = [k for k in ("id", "title", "source", "source_id", "trust") if not meta.get(k)]
        if missing:
            raise TaskFileError(f"task file is missing: {', '.join(missing)}")
        sections = split_sections(body)
        task = cls(
            id=str(meta["id"]),
            title=str(meta["title"]),
            project=str(meta.get("project") or ""),
            source=str(meta["source"]),
            source_id=str(meta["source_id"]),
            trust=str(meta["trust"]),
            risk=str(meta["risk"]) if meta.get("risk") else None,
            priority=str(meta.get("priority") or "normal"),
            created=parse_datetime(meta.get("created")),
            what=sections.get("what", ""),
            done_when=sections.get("done when", ""),
            parent=str(meta["parent"]) if meta.get("parent") else None,
        )
        task.validate()
        return task


def _inside_section(text: str) -> str:
    """Text for a task file section. Its own `## ` headings become `### `, so reading the
    file back doesn't take them for the start of a new section and lose what follows."""
    lines = text.strip().splitlines()
    return "\n".join("#" + line if line.startswith("## ") else line for line in lines)


def yaml_scalar(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    dumped = yaml.safe_dump(value, allow_unicode=True, default_flow_style=True, width=10_000)
    return dumped.strip().removesuffix("...").strip()


def parse_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.astimezone()
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError as exc:
            raise TaskFileError(f"bad date {value!r}") from exc
        return parsed if parsed.tzinfo else parsed.astimezone()
    raise TaskFileError("created date is missing")


class _NoAliasLoader(yaml.SafeLoader):
    """yaml.safe_load without aliases (`*name`). A few hundred bytes of nested aliases can
    stand for gigabytes of text once a value is written out, and no file AI Taskyard reads
    needs them."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("aliases (*name) aren't allowed")
        return super().compose_node(parent, index)


def split_front_matter(text: str) -> tuple[dict, str]:
    """Split `---` front matter from the rest of a Markdown file.

    Returns ({}, text) when there is no front matter. Raises TaskFileError if the front matter
    is there but can't be read.
    """
    text = text.removeprefix("﻿")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            raw = "".join(lines[1:index])
            body = "".join(lines[index + 1 :])
            try:
                meta = yaml.load(raw, Loader=_NoAliasLoader) if raw.strip() else {}
            except Exception as exc:  # bad YAML, an impossible date, nesting too deep, ...
                raise TaskFileError(f"front matter is not valid YAML: {exc}") from exc
            if not isinstance(meta, dict):
                raise TaskFileError("front matter must be a list of `key: value` lines")
            return meta, body
    raise TaskFileError("front matter starts with --- but never ends")


def split_sections(body: str) -> dict[str, str]:
    """Split a Markdown body into its `## Heading` sections, keyed by lower-case heading.

    Text before the first heading is returned under the key "".
    """
    sections: dict[str, list[str]] = {"": []}
    current = ""
    for line in body.splitlines():
        if line.startswith("## "):
            current = line[3:].strip().lower()
            sections.setdefault(current, [])
        else:
            sections[current].append(line)
    return {key: "\n".join(value).strip() for key, value in sections.items()}
