"""Task state in SQLite (`state.db`) and task folders in the workspace (SPEC.md 9.2)."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ai_taskyard.models import (
    STATES,
    Task,
    can_move,
    format_source_id,
    format_task_id,
)

SCHEMA_VERSION = 1

# Folders inside the workspace (SPEC.md 9.2).
WORKSPACE_DIRS = ("inbox", "inbox/processed", "tasks", "worktrees", "knowledge", "daily")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    seq           INTEGER PRIMARY KEY,
    id            TEXT NOT NULL UNIQUE,      -- S-0001
    adapter       TEXT NOT NULL,             -- cli | folder | ...
    original_name TEXT NOT NULL DEFAULT '',
    stored_path   TEXT NOT NULL DEFAULT '',  -- where the original now lives
    status        TEXT NOT NULL,             -- received | done
    received      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    seq       INTEGER PRIMARY KEY,
    id        TEXT NOT NULL UNIQUE,          -- T-0001
    title     TEXT NOT NULL,
    project   TEXT NOT NULL,
    source    TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES sources(id),
    trust     TEXT NOT NULL,
    risk      TEXT,
    priority  TEXT NOT NULL,
    state     TEXT NOT NULL,
    created   TEXT NOT NULL,
    updated   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq        INTEGER PRIMARY KEY,
    task_id    TEXT NOT NULL REFERENCES tasks(id),
    at         TEXT NOT NULL,
    kind       TEXT NOT NULL,                -- created | state | note
    from_state TEXT,
    to_state   TEXT,
    message    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id);
"""


class WorkspaceError(Exception):
    """The workspace is missing or can't be used."""


class InvalidMove(Exception):
    """A task was asked to move to a state the state table doesn't allow."""


class TaskNotFound(Exception):
    pass


def now() -> datetime:
    return datetime.now().astimezone().replace(microsecond=0)


@dataclass
class TaskRow:
    """One task as recorded in state.db."""

    id: str
    title: str
    project: str
    source: str
    source_id: str
    trust: str
    risk: str | None
    priority: str
    state: str
    created: str
    updated: str


@dataclass
class Event:
    at: str
    kind: str
    from_state: str | None
    to_state: str | None
    message: str


@dataclass
class Source:
    id: str
    adapter: str
    original_name: str
    stored_path: str
    status: str
    received: str


class Store:
    """The workspace's task folders and state database.

    Use as a context manager so the database is always closed:

        with Store.open(workspace) as store:
            ...
    """

    def __init__(self, workspace: Path, connection: sqlite3.Connection):
        self.workspace = workspace
        self._db = connection

    # --- opening ----------------------------------------------------------------------------

    @staticmethod
    def db_path(workspace: Path) -> Path:
        return workspace / "state.db"

    @classmethod
    def create(cls, workspace: Path) -> Store:
        """Create the workspace folders and database if missing. Safe to run again."""
        workspace.mkdir(parents=True, exist_ok=True)
        for name in WORKSPACE_DIRS:
            (workspace / name).mkdir(parents=True, exist_ok=True)
        store = cls(workspace, _connect(cls.db_path(workspace)))
        store._db.executescript(_SCHEMA)
        store._db.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        return store

    @classmethod
    def open(cls, workspace: Path) -> Store:
        """Open an existing workspace. Raises WorkspaceError if it hasn't been set up."""
        db_file = cls.db_path(workspace)
        if not db_file.is_file():
            raise WorkspaceError(
                f"No AI Taskyard workspace at {workspace}. Run `ai-taskyard init` first."
            )
        store = cls(workspace, _connect(db_file))
        row = store._db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None or int(row[0]) != SCHEMA_VERSION:
            store.close()
            raise WorkspaceError(f"{db_file} was made by a different version of AI Taskyard.")
        return store

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # --- paths ------------------------------------------------------------------------------

    @property
    def tasks_dir(self) -> Path:
        return self.workspace / "tasks"

    @property
    def inbox_dir(self) -> Path:
        return self.workspace / "inbox"

    @property
    def processed_dir(self) -> Path:
        return self.workspace / "inbox" / "processed"

    def task_dir(self, task_id: str) -> Path:
        return self.tasks_dir / task_id

    def task_file(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "task.md"

    # --- sources ----------------------------------------------------------------------------

    def new_source(self, adapter: str, original_name: str = "", stored_path: str = "") -> str:
        """Record one incoming input and return its source ID (S-0001)."""
        with self._transaction():
            seq = self._next_seq("sources")
            source_id = format_source_id(seq)
            self._db.execute(
                "INSERT INTO sources (seq, id, adapter, original_name, stored_path, status,"
                " received) VALUES (?, ?, ?, ?, ?, 'received', ?)",
                (seq, source_id, adapter, original_name, stored_path, now().isoformat()),
            )
        return source_id

    def set_source_path(self, source_id: str, stored_path: str) -> None:
        """Record where the original input now lives (relative to the workspace)."""
        with self._transaction():
            self._db.execute(
                "UPDATE sources SET stored_path = ? WHERE id = ?", (stored_path, source_id)
            )

    def finish_source(self, source_id: str) -> None:
        """Mark an input as fully turned into tasks."""
        with self._transaction():
            self._db.execute("UPDATE sources SET status = 'done' WHERE id = ?", (source_id,))

    def unfinished_sources(self, adapter: str) -> list[Source]:
        rows = self._db.execute(
            "SELECT id, adapter, original_name, stored_path, status, received FROM sources"
            " WHERE adapter = ? AND status != 'done' ORDER BY seq",
            (adapter,),
        ).fetchall()
        return [Source(*row) for row in rows]

    def tasks_for_source(self, source_id: str) -> list[str]:
        rows = self._db.execute(
            "SELECT id FROM tasks WHERE source_id = ? ORDER BY seq", (source_id,)
        ).fetchall()
        return [row[0] for row in rows]

    # --- tasks ------------------------------------------------------------------------------

    def create_task(
        self,
        *,
        title: str,
        project: str,
        source: str,
        source_id: str,
        trust: str,
        risk: str | None,
        priority: str = "normal",
        what: str = "",
        done_when: str = "",
        source_files: Mapping[str, Path] | None = None,
        source_texts: Mapping[str, str] | None = None,
        note: str = "",
    ) -> Task:
        """Create a task: its folder, its task.md, the original input in `source/`, and its row
        in state.db (state `new`). All or nothing: if anything fails, no task is recorded."""
        created = now()
        with self._transaction():
            seq = self._next_seq("tasks")
            task = Task(
                id=format_task_id(seq),
                title=title.strip(),
                project=project,
                source=source,
                source_id=source_id,
                trust=trust,
                risk=risk,
                priority=priority,
                created=created,
                what=what,
                done_when=done_when,
            )
            text = task.to_markdown()  # validates the fields
            folder = self.task_dir(task.id)
            source_folder = folder / "source"
            source_folder.mkdir(parents=True, exist_ok=True)
            for name, path in (source_files or {}).items():
                shutil.copy2(path, source_folder / name)
            for name, content in (source_texts or {}).items():
                _write_text(source_folder / name, content)
            _write_text(folder / "task.md", text)
            stamp = created.isoformat()
            self._db.execute(
                "INSERT INTO tasks (seq, id, title, project, source, source_id, trust, risk,"
                " priority, state, created, updated)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)",
                (
                    seq,
                    task.id,
                    task.title,
                    task.project,
                    task.source,
                    task.source_id,
                    task.trust,
                    task.risk,
                    task.priority,
                    stamp,
                    stamp,
                ),
            )
            self._add_event(task.id, "created", None, "new", note or f"from {source}")
        return task

    def set_state(self, task_id: str, to_state: str, message: str = "") -> None:
        """Move a task to another state, if the state table allows it, and record why."""
        if to_state not in STATES:
            raise InvalidMove(f"unknown state {to_state!r}")
        with self._transaction():
            current = self._state_of(task_id)
            if not can_move(current, to_state):
                raise InvalidMove(f"{task_id} can't move from {current} to {to_state}")
            self._db.execute(
                "UPDATE tasks SET state = ?, updated = ? WHERE id = ?",
                (to_state, now().isoformat(), task_id),
            )
            self._add_event(task_id, "state", current, to_state, message)

    def add_note(self, task_id: str, message: str) -> None:
        with self._transaction():
            self._state_of(task_id)
            self._add_event(task_id, "note", None, None, message)

    def get_task(self, task_id: str) -> TaskRow:
        row = self._db.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id.upper(),)
        ).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
        return TaskRow(*row)

    def list_tasks(self, state: str | None = None) -> list[TaskRow]:
        if state is None:
            rows = self._db.execute(f"SELECT {_TASK_COLUMNS} FROM tasks ORDER BY seq").fetchall()
        else:
            rows = self._db.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE state = ? ORDER BY seq", (state,)
            ).fetchall()
        return [TaskRow(*row) for row in rows]

    def events(self, task_id: str) -> list[Event]:
        rows = self._db.execute(
            "SELECT at, kind, from_state, to_state, message FROM events"
            " WHERE task_id = ? ORDER BY seq",
            (task_id.upper(),),
        ).fetchall()
        return [Event(*row) for row in rows]

    # --- internals --------------------------------------------------------------------------

    def _transaction(self) -> _Transaction:
        return _Transaction(self._db)

    def _next_seq(self, table: str) -> int:
        row = self._db.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}").fetchone()
        return int(row[0])

    def _state_of(self, task_id: str) -> str:
        row = self._db.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
        return str(row[0])

    def _add_event(
        self,
        task_id: str,
        kind: str,
        from_state: str | None,
        to_state: str | None,
        message: str,
    ) -> None:
        self._db.execute(
            "INSERT INTO events (task_id, at, kind, from_state, to_state, message)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, now().isoformat(), kind, from_state, to_state, message),
        )


_TASK_COLUMNS = (
    "id, title, project, source, source_id, trust, risk, priority, state, created, updated"
)


class _Transaction:
    """`BEGIN IMMEDIATE` ... `COMMIT`, or `ROLLBACK` on error.

    IMMEDIATE takes the write lock at the start, so two processes (`run` and `add`) can't hand
    out the same task ID. Nested use joins the outer transaction.
    """

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._outer = False

    def __enter__(self) -> None:
        if not self._db.in_transaction:
            self._db.execute("BEGIN IMMEDIATE")
            self._outer = True

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._outer:
            return
        if exc_type is None:
            self._db.execute("COMMIT")
        else:
            self._db.execute("ROLLBACK")


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 30000")
    return db


def _write_text(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
