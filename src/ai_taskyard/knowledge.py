"""The knowledge base (SPEC.md 6.9): short facts learned from past tasks.

Each fact is a Markdown file in the workspace's `knowledge/` folder, `F-0007.md`:

    ---
    id: F-0007
    status: draft            # draft | confirmed | retired
    scope: example-app       # a project name, or "all"
    tags: [tests, setup]
    source_task: T-0012
    created: 2026-12-01
    confirmed_by: verifier   # verifier | owner | (empty while draft)
    ---
    The test suite needs `make setup` run first; without it, imports fail.

    Evidence: T-0012 baseline and verifier test output.

The librarian writes them (roles/librarian.py). New facts are drafts. A draft from a task that
came from an untrusted source is hidden from lookups until you confirm it, so a planted "fact"
can't spread. Retired facts are kept but never used.

Lookup is a plain keyword search. The words of a task are matched against each fact's tags
(worth 3), its first line (2) and the rest of it (1). Facts that match nothing aren't used.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from ai_taskyard.models import Task, TaskFileError, split_front_matter, yaml_scalar
from ai_taskyard.redact import printable
from ai_taskyard.store import Store, TaskNotFound, now

DRAFT, CONFIRMED, RETIRED = "draft", "confirmed", "retired"
FACT_STATUSES = (DRAFT, CONFIRMED, RETIRED)
CONFIRMERS = ("verifier", "owner")
SCOPE_ALL = "all"
FACT_ID_RE = re.compile(r"^F-\d{4,}$")
FACTS_FILE = "facts.md"  # in a task folder: the facts its prompts were given
MAX_FACT_CHARS = 1000  # a fact is short: a sentence or three
MAX_TAGS = 8
_EVIDENCE = re.compile(r"^Evidence:[ \t]*", re.MULTILINE)


class FactError(Exception):
    """A fact file that can't be read, or a change that isn't allowed."""


class FactNotFound(FactError):
    pass


@dataclass
class Fact:
    id: str
    status: str
    scope: str
    tags: list[str]
    source_task: str
    created: str  # YYYY-MM-DD
    text: str
    evidence: str = ""
    confirmed_by: str = ""  # verifier | owner, once confirmed
    updated: str = ""  # YYYY-MM-DD, when the librarian last changed it

    @property
    def summary(self) -> str:
        """Its first line."""
        return self.text.strip().splitlines()[0] if self.text.strip() else ""

    def to_markdown(self) -> str:
        meta = {
            "id": self.id,
            "status": self.status,
            "scope": self.scope,
            "tags": self.tags,
            "source_task": self.source_task,
            "created": self.created,
            "updated": self.updated or None,
            "confirmed_by": self.confirmed_by or None,
        }
        lines = ["---"]
        for key, value in meta.items():
            if key == "updated" and value is None:
                continue
            rendered = yaml_scalar(value)
            lines.append(f"{key}: {rendered}" if rendered else f"{key}:")
        lines += ["---", self.text.strip(), ""]
        if self.evidence.strip():
            lines += [f"Evidence: {self.evidence.strip()}", ""]
        return "\n".join(lines)

    @classmethod
    def from_markdown(cls, text: str) -> Fact:
        try:
            meta, body = split_front_matter(text)
        except TaskFileError as exc:
            raise FactError(str(exc)) from exc
        fact_id = str(meta.get("id") or "")
        if not FACT_ID_RE.match(fact_id):
            raise FactError(f"bad or missing id {fact_id!r} (expected F-0001)")
        status = str(meta.get("status") or "")
        if status not in FACT_STATUSES:
            raise FactError(f"status must be one of {', '.join(FACT_STATUSES)}")
        scope = str(meta.get("scope") or "")
        if not scope:
            raise FactError("scope is missing (a project name, or all)")
        tags = meta.get("tags") or []
        if not isinstance(tags, list):
            raise FactError("tags must be a list, e.g. [tests, setup]")
        confirmed_by = str(meta.get("confirmed_by") or "")
        if confirmed_by and confirmed_by not in CONFIRMERS:
            raise FactError(f"confirmed_by must be one of {', '.join(CONFIRMERS)}, or empty")
        statement, evidence = _split_evidence(body)
        if not statement:
            raise FactError("the fact itself is empty")
        return cls(
            id=fact_id,
            status=status,
            scope=scope,
            tags=clean_tags(str(tag) for tag in tags),
            source_task=str(meta.get("source_task") or ""),
            created=str(meta.get("created") or ""),
            text=statement,
            evidence=evidence,
            confirmed_by=confirmed_by,
            updated=str(meta.get("updated") or ""),
        )


def _split_evidence(body: str) -> tuple[str, str]:
    """The fact, and the "Evidence:" paragraph at its end (if any)."""
    marks = list(_EVIDENCE.finditer(body))
    if not marks:
        return body.strip(), ""
    last = marks[-1]
    return body[: last.start()].strip(), " ".join(body[last.end() :].split())


def clean_tags(tags) -> list[str]:
    """Lower-case tags, no repeats, no empty ones."""
    cleaned: list[str] = []
    for tag in tags:
        tag = re.sub(r"\s+", "-", printable(str(tag)).strip().lower()).strip("-")
        if tag and tag not in cleaned:
            cleaned.append(tag[:40])
    return cleaned[:MAX_TAGS]


def today() -> str:
    return now().date().isoformat()


# --- the knowledge folder -----------------------------------------------------------------


def fact_path(store: Store, fact_id: str) -> Path:
    return store.knowledge_dir / f"{fact_id}.md"


def read_fact(store: Store, fact_id: str) -> Fact:
    fact_id = fact_id.strip().upper()
    path = fact_path(store, fact_id)
    if not FACT_ID_RE.match(fact_id) or not path.is_file():
        raise FactNotFound(fact_id)
    fact = Fact.from_markdown(path.read_text(encoding="utf-8", errors="replace"))
    if fact.id != fact_id:
        raise FactError(f"{path.name} says its id is {fact.id}")
    return fact


def all_facts(store: Store) -> tuple[list[Fact], list[str]]:
    """Every fact in the knowledge folder, oldest first, and a line for each file that can't
    be read (you may have edited it by hand)."""
    facts: list[Fact] = []
    problems: list[str] = []
    folder = store.knowledge_dir
    for path in sorted(folder.glob("F-*.md"), key=lambda p: _number(p.stem)):
        try:
            fact = Fact.from_markdown(path.read_text(encoding="utf-8", errors="replace"))
        except (FactError, OSError) as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        if fact.id != path.stem:
            problems.append(f"{path.name}: its id says {fact.id}")
            continue
        facts.append(fact)
    return facts, problems


def save_fact(store: Store, fact: Fact) -> Path:
    """Write a fact file in one go, so nobody reads half of it."""
    folder = store.knowledge_dir
    folder.mkdir(parents=True, exist_ok=True)
    path = fact_path(store, fact.id)
    temporary = folder / f".{fact.id}.md.tmp"
    temporary.write_text(fact.to_markdown(), encoding="utf-8", newline="\n")
    os.replace(temporary, path)
    return path


def new_fact_id(store: Store) -> str:
    highest = max((_number(p.stem) for p in store.knowledge_dir.glob("F-*.md")), default=0)
    return f"F-{store.next_fact_number(highest):04d}"


def _number(fact_id: str) -> int:
    digits = fact_id.removeprefix("F-")
    return int(digits) if digits.isdigit() else 0


# --- trust: which facts may be used ---------------------------------------------------------


def source_trust(store: Store, fact: Fact) -> str | None:
    """The trust of the task a fact came from; None if that task is unknown."""
    try:
        return store.get_task(fact.source_task).trust
    except TaskNotFound:
        return None


def hidden_because(store: Store, fact: Fact) -> str:
    """Why lookups don't use a fact (whatever its project), or "" if they do."""
    if fact.status == RETIRED:
        return "retired"
    if fact.status == DRAFT and source_trust(store, fact) != "trusted":
        return "a draft from an untrusted task: hidden until you confirm it"
    return ""


def usable(store: Store, fact: Fact, project: str) -> bool:
    """Lookups for a task in `project` may use this fact."""
    return fact.scope in (project, SCOPE_ALL) and not hidden_because(store, fact)


# --- lookup -------------------------------------------------------------------------------

_COMMON_WORDS = """
about above after again also and any are because been before being below between both but can
cannot could did does doing done down during each few for from further had has have having
her here hers him his how into its itself just more most must need needs nor not now off once
only other our ours out over own same she should some such than that the their them then
there these they this those through too under until upon very was way were what when where
which while who whom why will with would yet you your yours add new make makes made use used
using one two get gets task tasks work works item items
"""
STOP_WORDS = frozenset(_COMMON_WORDS.split())


def _stem(word: str) -> str:
    """A rough stem, so "tests" finds "test" and "fixes" finds "fix"."""
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes", "zes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def terms(text: str) -> set[str]:
    """The words worth searching for: three letters or more, not common English."""
    words = re.findall(r"[a-z0-9_]+", text.lower())
    return {_stem(w) for w in words if len(w) >= 3 and w not in STOP_WORDS and not w.isdigit()}


def score(fact: Fact, query: set[str]) -> int:
    tags = terms(" ".join(tag.replace("-", " ") for tag in fact.tags))
    first, _, rest = fact.text.strip().partition("\n")
    title = terms(first)
    body = terms(f"{rest}\n{fact.evidence}")
    total = 0
    for term in query:
        if term in tags:
            total += 3
        elif term in title:
            total += 2
        elif term in body:
            total += 1
    return total


@dataclass
class Found:
    fact: Fact
    score: int


@dataclass
class Lookup:
    facts: list[Fact] = field(default_factory=list)  # confirmed first, then drafts

    def block(self) -> str:
        """The facts for a prompt, drafts marked as unconfirmed."""
        lines = []
        for fact in self.facts:
            label = (
                "confirmed"
                if fact.status == CONFIRMED
                else "UNCONFIRMED draft: check it before relying on it"
            )
            text = "\n  ".join(fact.text.strip().splitlines())
            lines.append(f"- {fact.id} ({label}): {text}")
            if fact.evidence:
                lines.append(f"  Evidence: {fact.evidence}")
        return "\n".join(lines)


def lookup(store: Store, project: str, text: str, limit: int) -> Lookup:
    """The facts that best match `text`, for a task in `project`: the top `limit` by score,
    then confirmed facts first (SPEC.md 6.9)."""
    query = terms(text)
    if not query or limit <= 0:
        return Lookup()
    found = [
        Found(fact, score(fact, query))
        for fact in all_facts(store)[0]
        if usable(store, fact, project)
    ]
    found = [item for item in found if item.score > 0]
    found.sort(
        key=lambda item: (-item.score, item.fact.status != CONFIRMED, -_number(item.fact.id))
    )
    top = [item.fact for item in found[:limit]]
    top.sort(key=lambda fact: fact.status != CONFIRMED)  # stable: by score within each
    return Lookup(top)


def task_query(task: Task) -> str:
    return "\n".join((task.title, task.what, task.done_when))


def facts_for_task(store: Store, task_id: str, limit: int) -> Lookup:
    """Look up the facts for a task's prompts, and keep the list in its `facts.md`."""
    row = store.get_task(task_id)
    task = Task.from_markdown(store.task_file(task_id).read_text(encoding="utf-8"))
    found = lookup(store, row.project, task_query(task), limit)
    path = store.task_dir(task_id) / FACTS_FILE
    if found.facts:
        listed = found.block()
        path.write_text(
            f"Facts from the knowledge base given to this task ({today()}):\n\n{listed}\n",
            encoding="utf-8",
            newline="\n",
        )
    else:
        path.unlink(missing_ok=True)
    return found


# --- your changes (`ai-taskyard facts confirm / retire`) ------------------------------------


def confirm(store: Store, fact_id: str) -> Fact:
    fact = read_fact(store, fact_id)
    if fact.status == RETIRED:
        raise FactError(f"{fact.id} is retired, so it can't be confirmed")
    if fact.status == CONFIRMED and fact.confirmed_by == "owner":
        raise FactError(f"{fact.id} is already confirmed by you")
    fact.status, fact.confirmed_by = CONFIRMED, "owner"
    save_fact(store, fact)
    return fact


def retire(store: Store, fact_id: str) -> Fact:
    fact = read_fact(store, fact_id)
    if fact.status == RETIRED:
        raise FactError(f"{fact.id} is already retired")
    fact.status = RETIRED
    save_fact(store, fact)
    return fact
