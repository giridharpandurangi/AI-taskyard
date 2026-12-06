"""Task state in SQLite (`state.db`) and task folders in the workspace (SPEC.md 9.2)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from ai_taskyard.models import (
    RISK_LEVELS,
    STATES,
    Task,
    can_move,
    format_source_id,
    format_task_id,
)
from ai_taskyard.owner_only import make_owner_only
from ai_taskyard.redact import printable

SCHEMA_VERSION = 12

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

# Changes since version 1. Each step runs once, in order, when a workspace is opened.
_MIGRATIONS: dict[int, list[str]] = {
    2: [
        """CREATE TABLE IF NOT EXISTS runs (
            seq          INTEGER PRIMARY KEY,
            task_id      TEXT REFERENCES tasks(id),
            role         TEXT NOT NULL,
            runner       TEXT NOT NULL,
            started      TEXT NOT NULL,
            duration_s   REAL NOT NULL DEFAULT 0,
            exit_code    INTEGER,
            failure_kind TEXT,
            cost         REAL
        )""",
        "CREATE INDEX IF NOT EXISTS runs_started ON runs(started)",
        """CREATE TABLE IF NOT EXISTS baselines (
            project      TEXT NOT NULL,
            commit_sha   TEXT NOT NULL,
            test_command TEXT NOT NULL,
            ran_at       TEXT NOT NULL,
            status       TEXT NOT NULL,
            exit_code    INTEGER,
            failing      TEXT NOT NULL DEFAULT '[]',
            duration_s   REAL NOT NULL DEFAULT 0,
            output_tail  TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (project, commit_sha, test_command)
        )""",
        "ALTER TABLE tasks ADD COLUMN preflight_tries INTEGER NOT NULL DEFAULT 0",
    ],
    3: [
        # Each task's own worktree and branch, once its first worker starts.
        """CREATE TABLE IF NOT EXISTS task_work (
            task_id     TEXT PRIMARY KEY REFERENCES tasks(id),
            project     TEXT NOT NULL,
            base_commit TEXT NOT NULL,
            branch      TEXT NOT NULL,
            worktree    TEXT NOT NULL,
            created     TEXT NOT NULL
        )""",
        # Results of the checks on a worker's result (SPEC.md 6.8), one row per check per round.
        """CREATE TABLE IF NOT EXISTS checks (
            seq     INTEGER PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id),
            round   INTEGER NOT NULL,
            kind    TEXT NOT NULL,              -- evidence | verifier | tests | signoff
            passed  INTEGER NOT NULL,
            detail  TEXT NOT NULL DEFAULT '',
            at      TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS checks_task ON checks(task_id)",
        # AI runs and test runs in progress, so a restart can tell what was interrupted.
        """CREATE TABLE IF NOT EXISTS jobs (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id),
            kind    TEXT NOT NULL,              -- worker | verifier | tests
            started TEXT NOT NULL
        )""",
    ],
    4: [
        # Which runner a job uses, so a run cut short by a crash can still be recorded.
        "ALTER TABLE jobs ADD COLUMN runner TEXT NOT NULL DEFAULT ''",
        # AI Taskyard's own retries of a task are counted from these points on (the runs
        # table's seq and the checks' round). `ai-taskyard retry` moves them on.
        "ALTER TABLE tasks ADD COLUMN retries_from_run INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tasks ADD COLUMN retries_from_round INTEGER NOT NULL DEFAULT 0",
        # Runners stopped for every task until you fix them (SPEC.md 6.7): a sign-in, trust or
        # permission prompt, an expired login, or a missing tool.
        """CREATE TABLE IF NOT EXISTS paused_runners (
            name   TEXT PRIMARY KEY,
            reason TEXT NOT NULL,
            since  TEXT NOT NULL
        )""",
    ],
    5: [
        # The decision queue (SPEC.md 6.4): what waits for the orchestrator's judgement.
        """CREATE TABLE IF NOT EXISTS decisions (
            seq      INTEGER PRIMARY KEY,
            task_id  TEXT NOT NULL REFERENCES tasks(id),
            kind     TEXT NOT NULL,   -- plan | plan_fix | question | failure | stalled | checkin
            detail   TEXT NOT NULL DEFAULT '',
            status   TEXT NOT NULL,   -- waiting | taken | done | dropped
            created  TEXT NOT NULL,
            call     INTEGER,         -- the orchestrator call that took it
            taken_at TEXT,
            tries    INTEGER NOT NULL DEFAULT 0,  -- unusable answers from the orchestrator
            outcome  TEXT NOT NULL DEFAULT '',    -- what was decided, or why it was dropped
            finished TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS decisions_status ON decisions(status)",
        # Child tasks (SPEC.md 6.4): the task they belong to, and the commit a child's branch
        # starts from (the previous child's verified work). Empty: the project's base branch.
        "ALTER TABLE tasks ADD COLUMN parent_id TEXT",
        "ALTER TABLE tasks ADD COLUMN start_commit TEXT",
        # The runner the orchestrator switched the task's worker to (SPEC.md 6.7).
        "ALTER TABLE tasks ADD COLUMN worker_runner TEXT",
        "ALTER TABLE tasks ADD COLUMN retries_from_decision INTEGER NOT NULL DEFAULT 0",
    ],
    6: [
        # The librarian's queue (SPEC.md 6.9): tasks it still has to learn from. A row is added
        # when a task ends after new worker or verifier runs (through_run is the last of them).
        """CREATE TABLE IF NOT EXISTS learning (
            seq         INTEGER PRIMARY KEY,
            task_id     TEXT NOT NULL REFERENCES tasks(id),
            through_run INTEGER NOT NULL,
            step        TEXT NOT NULL,   -- librarian | confirm | done | dropped
            facts       TEXT NOT NULL DEFAULT '',  -- draft fact ids waiting for the verifier
            tries       INTEGER NOT NULL DEFAULT 0,
            created     TEXT NOT NULL,
            started     TEXT,
            finished    TEXT,
            outcome     TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS learning_step ON learning(step)",
        # Tasks that ended before there was a librarian aren't learned from all at once.
        """INSERT INTO learning (task_id, through_run, step, created, finished, outcome)
        SELECT r.task_id, MAX(r.seq), 'dropped', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
            strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'), 'ended before AI Taskyard had a librarian'
        FROM runs r JOIN tasks t ON t.id = r.task_id
        WHERE r.role IN ('worker', 'verifier') AND t.state IN ('done', 'failed', 'needs_you')
        GROUP BY r.task_id""",
    ],
    7: [
        # Intake sources (SPEC.md 6.1): when each was first switched on, and its health.
        """CREATE TABLE IF NOT EXISTS intake_sources (
            adapter         TEXT PRIMARY KEY,          -- folder | email | ...
            connected       TEXT NOT NULL DEFAULT '',  -- when it was first switched on
            failed_in_row   INTEGER NOT NULL DEFAULT 0,
            last_check      TEXT NOT NULL DEFAULT '',
            last_ok         TEXT NOT NULL DEFAULT '',
            last_error      TEXT NOT NULL DEFAULT '',
            unhealthy_since TEXT NOT NULL DEFAULT ''   -- set after failed checks in a row
        )""",
        # Every check of every source, counted per day (local date).
        """CREATE TABLE IF NOT EXISTS source_checks (
            day     TEXT NOT NULL,
            adapter TEXT NOT NULL,
            ok      INTEGER NOT NULL DEFAULT 0,
            failed  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, adapter)
        )""",
        # A workspace that has had input before this version has been using its inbox.
        """INSERT INTO intake_sources (adapter, connected)
        SELECT 'folder', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
        WHERE EXISTS (SELECT 1 FROM sources)""",
    ],
    8: [
        # The splitter's queue (SPEC.md 6.1): inputs to check for several requests. A task
        # with a waiting row doesn't leave the queue until the splitter is done with it.
        """CREATE TABLE IF NOT EXISTS splits (
            seq      INTEGER PRIMARY KEY,
            task_id  TEXT NOT NULL REFERENCES tasks(id),
            step     TEXT NOT NULL DEFAULT 'waiting',  -- waiting | done | dropped
            tries    INTEGER NOT NULL DEFAULT 0,       -- answers that couldn't be used
            created  TEXT NOT NULL,
            started  TEXT,                             -- set while the splitter runs
            finished TEXT,
            outcome  TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS splits_step ON splits(step)",
    ],
    9: [
        # Where an intake adapter got to in its source, so it never takes an input twice. The
        # email adapter keeps the mail folder's UIDVALIDITY and the last UID it looked at.
        """CREATE TABLE IF NOT EXISTS source_positions (
            adapter  TEXT PRIMARY KEY,
            position TEXT NOT NULL DEFAULT ''
        )""",
    ],
    10: [
        # News about AI Taskyard as a whole rather than one task, like a paused runner or an
        # intake source's problem, kept for the daily log (SPEC.md 6.10).
        """CREATE TABLE IF NOT EXISTS news (
            seq     INTEGER PRIMARY KEY,
            at      TEXT NOT NULL,
            message TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS news_at ON news(at)",
        "CREATE INDEX IF NOT EXISTS events_at ON events(at)",
        # Each day's log summary as it was finalised at the end of the day (SPEC.md 6.10).
        # `late`: AI Taskyard wasn't running then, so it was finalised when it next ran.
        """CREATE TABLE IF NOT EXISTS daily_logs (
            day       TEXT PRIMARY KEY,
            summary   TEXT NOT NULL,
            finalised TEXT NOT NULL,
            late      INTEGER NOT NULL DEFAULT 0
        )""",
        # When a running job last printed something or changed a file, for `status`.
        """CREATE TABLE IF NOT EXISTS job_activity (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id),
            at      TEXT NOT NULL
        )""",
    ],
    11: [
        # The commit a round of checks looked at (on its evidence row), so a task closes only
        # if its branch is still at the commit its checks passed.
        "ALTER TABLE checks ADD COLUMN head TEXT NOT NULL DEFAULT ''",
    ],
    12: [
        # The process of each AI run and when it started, so a restart after a crash can stop
        # a run the crash left going (and never a later program given the same number).
        "ALTER TABLE jobs ADD COLUMN pid INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE jobs ADD COLUMN pid_started TEXT NOT NULL DEFAULT ''",
    ],
}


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
    parent_id: str | None = None  # set on a child task (SPEC.md 6.4)


@dataclass
class Event:
    at: str
    kind: str
    from_state: str | None
    to_state: str | None
    message: str
    task_id: str = ""


@dataclass
class News:
    """Something that happened to AI Taskyard as a whole, not to one task."""

    at: str
    message: str


@dataclass
class RunRecord:
    """One AI run, as recorded in the runs table."""

    task_id: str | None  # None for a run on behalf of several tasks, like an orchestrator call
    role: str
    runner: str
    started: str
    duration_s: float
    exit_code: int | None
    failure_kind: str | None
    cost: float | None


@dataclass
class DailySummary:
    """A day's log summary, finalised at the end of the day (SPEC.md 6.10)."""

    day: str
    summary: str
    finalised: str
    late: bool  # AI Taskyard wasn't running at the end of the day; finalised when it next ran


@dataclass
class Baseline:
    """The project's tests, run on the base branch before any change (SPEC.md 6.3)."""

    project: str
    commit_sha: str
    test_command: str
    ran_at: str
    status: str  # passed | failed | unknown_failures | timeout | error
    exit_code: int | None = None
    failing: list[str] = field(default_factory=list)  # names of tests that already fail
    duration_s: float = 0.0
    output_tail: str = ""


@dataclass
class TaskWork:
    """A task's worktree and branch."""

    task_id: str
    project: str
    base_commit: str  # the base-branch commit the branch started from
    branch: str
    worktree: Path
    created: str


@dataclass
class CheckRecord:
    task_id: str
    round: int
    kind: str
    passed: bool
    detail: str
    at: str
    head: str = ""  # the commit checked (recorded on the evidence check)


@dataclass
class JobRecord:
    """An AI run or test run recorded as in progress."""

    task_id: str
    kind: str  # worker | verifier | tests
    started: str
    runner: str  # empty for tests
    last_activity: str = ""  # when it last printed something or changed a file
    pid: int = 0  # its program's process number, if it has one
    pid_started: str = ""  # when that process started (procs.process_started)


@dataclass
class DecisionItem:
    """One thing waiting for, or handled by, the orchestrator (SPEC.md 6.4)."""

    seq: int
    task_id: str
    kind: str  # plan | plan_fix | question | failure | stalled | checkin
    detail: str
    status: str  # waiting | taken | done | dropped
    created: str
    call: int | None
    taken_at: str | None
    tries: int
    outcome: str
    finished: str | None


@dataclass
class PausedRunner:
    name: str
    reason: str
    since: str


@dataclass
class LearningItem:
    """A task the librarian learns from (SPEC.md 6.9), and how far it has got."""

    seq: int
    task_id: str
    through_run: int  # the last worker or verifier run it covers
    step: str  # librarian | confirm | done | dropped
    facts: list[str]  # draft facts waiting for the verifier to confirm them
    tries: int  # unusable answers so far at this step
    created: str
    started: str | None  # set while a run for it is going
    finished: str | None
    outcome: str


@dataclass
class SplitItem:
    """An input the splitter checks for several requests (SPEC.md 6.1)."""

    seq: int
    task_id: str  # the task the input became
    step: str  # waiting | done | dropped
    tries: int  # answers so far that couldn't be used
    created: str
    started: str | None  # set while the splitter runs
    finished: str | None
    outcome: str


@dataclass
class Usage:
    """AI runs on one day, for the daily limits."""

    runs: int
    runtime_s: float
    cost: float


@dataclass
class Source:
    id: str
    adapter: str
    original_name: str
    stored_path: str
    status: str
    received: str


@dataclass
class SourceHealth:
    """An intake source's connection and health (SPEC.md 6.1)."""

    adapter: str
    connected: str  # when it was first switched on; empty until then
    failed_in_row: int
    last_check: str
    last_ok: str
    last_error: str
    unhealthy_since: str  # empty while healthy

    @property
    def healthy(self) -> bool:
        return not self.unhealthy_since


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
        """Create the workspace folders and database if missing. Safe to run again. A new
        workspace folder is made yours alone; one that's already there is left as it is (the
        doctor tells you if other accounts can change it)."""
        new = not workspace.exists()
        workspace.mkdir(parents=True, exist_ok=True)
        if new:
            make_owner_only(workspace)
        for name in WORKSPACE_DIRS:
            (workspace / name).mkdir(parents=True, exist_ok=True)
        store = cls(workspace, _connect(cls.db_path(workspace)))
        store._db.executescript(_SCHEMA)
        store._db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', '1')")
        store._upgrade()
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
        try:
            store._upgrade()
        except WorkspaceError:
            store.close()
            raise
        return store

    def _upgrade(self) -> None:
        """Bring an older state.db up to date. Refuse one made by a newer AI Taskyard."""
        db_file = self.db_path(self.workspace)
        try:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        except sqlite3.DatabaseError:
            row = None
        version = int(row[0]) if row else 0
        if version < 1:
            raise WorkspaceError(f"{db_file} is not an AI Taskyard database.")
        if version > SCHEMA_VERSION:
            raise WorkspaceError(
                f"{db_file} was made by a newer version of AI Taskyard. Update AI Taskyard."
            )
        for step in range(version + 1, SCHEMA_VERSION + 1):
            with self._transaction():
                for statement in _MIGRATIONS[step]:
                    if not self._has_added_column(statement):
                        self._db.execute(statement)
                self._db.execute(
                    "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(step),)
                )

    def _has_added_column(self, statement: str) -> bool:
        """Whether `statement` adds a column the table has already. So, like the steps that
        create a table only if it isn't there, every step can safely run again."""
        words = statement.split()
        if [w.upper() for w in words[:2] + words[3:5]] != ["ALTER", "TABLE", "ADD", "COLUMN"]:
            return False
        table, column = words[2], words[5]
        return any(row[1] == column for row in self._db.execute(f"PRAGMA table_info({table})"))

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
    def knowledge_dir(self) -> Path:
        return self.workspace / "knowledge"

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

    def drop_source(self, source_id: str) -> None:
        """Forget an input that was never taken in (its file couldn't be moved), so its ID is
        used again. Refused once any task came from it."""
        with self._transaction():
            if self.tasks_for_source(source_id):
                raise ValueError(f"{source_id} has tasks; it can't be dropped")
            self._db.execute("DELETE FROM sources WHERE id = ?", (source_id,))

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

    # --- intake sources: first connection and health (SPEC.md 6.1) -------------------------

    def connect_source(self, adapter: str) -> None:
        """Record that an adapter has been switched on. Only the first time counts."""
        with self._transaction():
            self._db.execute(
                "INSERT INTO intake_sources (adapter, connected) VALUES (?, ?)"
                " ON CONFLICT (adapter) DO UPDATE SET connected = excluded.connected"
                " WHERE connected = ''",
                (adapter, now().isoformat()),
            )

    def is_connected(self, adapter: str) -> bool:
        health = self.source_health().get(adapter)
        return health is not None and bool(health.connected)

    def source_health(self) -> dict[str, SourceHealth]:
        """Every adapter that has been switched on or checked, by name."""
        rows = self._db.execute(
            "SELECT adapter, connected, failed_in_row, last_check, last_ok, last_error,"
            " unhealthy_since FROM intake_sources ORDER BY adapter"
        ).fetchall()
        return {row[0]: SourceHealth(*row) for row in rows}

    def record_source_check(
        self, adapter: str, error: str = "", *, unhealthy_after: int
    ) -> SourceHealth:
        """Record one check of a source: OK, or failed with `error`. After `unhealthy_after`
        failed checks in a row the source is unhealthy, until a check succeeds."""
        stamp = now()
        at = stamp.isoformat()
        with self._transaction():
            self._db.execute(
                "INSERT OR IGNORE INTO intake_sources (adapter) VALUES (?)", (adapter,)
            )
            row = self._db.execute(
                "SELECT failed_in_row, unhealthy_since FROM intake_sources WHERE adapter = ?",
                (adapter,),
            ).fetchone()
            if error:
                failed = row[0] + 1
                since = row[1] or (at if failed >= unhealthy_after else "")
                self._db.execute(
                    "UPDATE intake_sources SET failed_in_row = ?, last_check = ?, last_error = ?,"
                    " unhealthy_since = ? WHERE adapter = ?",
                    (failed, at, printable(error), since, adapter),
                )
            else:
                self._db.execute(
                    "UPDATE intake_sources SET failed_in_row = 0, last_check = ?, last_ok = ?,"
                    " unhealthy_since = '' WHERE adapter = ?",
                    (at, at, adapter),
                )
            failed_now = 1 if error else 0
            self._db.execute(
                "INSERT INTO source_checks (day, adapter, ok, failed) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (day, adapter) DO UPDATE SET ok = ok + excluded.ok,"
                " failed = failed + excluded.failed",
                (stamp.date().isoformat(), adapter, 1 - failed_now, failed_now),
            )
        return self.source_health()[adapter]

    def source_position(self, adapter: str) -> str:
        """Where an adapter got to in its source; empty if it hasn't recorded anything."""
        row = self._db.execute(
            "SELECT position FROM source_positions WHERE adapter = ?", (adapter,)
        ).fetchone()
        return row[0] if row else ""

    def set_source_position(self, adapter: str, position: str) -> None:
        with self._transaction():
            self._db.execute(
                "INSERT INTO source_positions (adapter, position) VALUES (?, ?)"
                " ON CONFLICT (adapter) DO UPDATE SET position = excluded.position",
                (adapter, position),
            )

    def source_checks_on(self, day: date) -> dict[str, tuple[int, int]]:
        """Checks of each source on one day: (ok, failed)."""
        rows = self._db.execute(
            "SELECT adapter, ok, failed FROM source_checks WHERE day = ? ORDER BY adapter",
            (day.isoformat(),),
        ).fetchall()
        return {row[0]: (row[1], row[2]) for row in rows}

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
        parent_id: str | None = None,
    ) -> Task:
        """Create a task: its folder, its task.md, the original input in `source/`, and its row
        in state.db (state `new`). All or nothing: if anything fails, no task is recorded."""
        created = now()
        with self._transaction():
            seq = self._next_seq("tasks")
            task = Task(
                id=format_task_id(seq),
                title=printable(title).strip(),
                project=project,
                source=source,
                source_id=source_id,
                trust=trust,
                risk=risk,
                priority=priority,
                created=created,
                what=what,
                done_when=done_when,
                parent=parent_id,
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
                " priority, state, created, updated, parent_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)",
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
                    parent_id,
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

    def children(self, parent_id: str) -> list[TaskRow]:
        """A task's child tasks, in the order they run."""
        rows = self._db.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE parent_id = ? ORDER BY seq", (parent_id,)
        ).fetchall()
        return [TaskRow(*row) for row in rows]

    def start_commit(self, task_id: str) -> str | None:
        """Where a child task's branch starts; None means the project's base branch."""
        return self._task_value(task_id, "start_commit")

    def set_start_commit(self, task_id: str, commit: str) -> None:
        with self._transaction():
            self._state_of(task_id)
            self._db.execute("UPDATE tasks SET start_commit = ? WHERE id = ?", (commit, task_id))

    def worker_runner(self, task_id: str) -> str | None:
        """The runner the orchestrator switched this task's worker to, if it did."""
        return self._task_value(task_id, "worker_runner")

    def set_worker_runner(self, task_id: str, runner: str) -> None:
        with self._transaction():
            self._state_of(task_id)
            self._db.execute("UPDATE tasks SET worker_runner = ? WHERE id = ?", (runner, task_id))

    def _task_value(self, task_id: str, column: str) -> str | None:
        row = self._db.execute(f"SELECT {column} FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
        return row[0] or None

    def events(self, task_id: str) -> list[Event]:
        rows = self._db.execute(
            "SELECT at, kind, from_state, to_state, message FROM events"
            " WHERE task_id = ? ORDER BY seq",
            (task_id.upper(),),
        ).fetchall()
        return [Event(*row) for row in rows]

    # --- preflight tries ---------------------------------------------------------------------

    def bump_preflight_tries(self, task_id: str) -> int:
        """Count one more preflight that had to wait (e.g. a runner not answering)."""
        with self._transaction():
            self._db.execute(
                "UPDATE tasks SET preflight_tries = preflight_tries + 1 WHERE id = ?", (task_id,)
            )
            row = self._db.execute(
                "SELECT preflight_tries FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
        return int(row[0])

    def reset_preflight_tries(self, task_id: str) -> None:
        with self._transaction():
            self._db.execute("UPDATE tasks SET preflight_tries = 0 WHERE id = ?", (task_id,))

    # --- AI runs and usage ------------------------------------------------------------------

    def record_run(
        self,
        *,
        task_id: str | None,
        role: str,
        runner: str,
        started: datetime,
        duration_s: float,
        exit_code: int | None,
        failure_kind: str | None,
        cost: float | None,
    ) -> int:
        """Record one AI run. Returns its number, used to name its log file."""
        with self._transaction():
            cursor = self._db.execute(
                "INSERT INTO runs (task_id, role, runner, started, duration_s, exit_code,"
                " failure_kind, cost) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    role,
                    runner,
                    started.isoformat(timespec="seconds"),
                    duration_s,
                    exit_code,
                    failure_kind,
                    cost,
                ),
            )
        return int(cursor.lastrowid or 0)

    def task_runs(self, task_id: str) -> int:
        """How many AI runs a task has had, of any role."""
        row = self._db.execute("SELECT COUNT(*) FROM runs WHERE task_id = ?", (task_id,)).fetchone()
        return int(row[0])

    def worker_attempts(self, task_id: str, not_counted: Iterable[str] = ()) -> int:
        """Worker runs since you last retried the task, leaving out the failure kinds listed
        (runs where the tool never got to work, like a rate limit)."""
        skip = tuple(not_counted)
        marks = ",".join("?" * len(skip))
        query = (
            "SELECT COUNT(*) FROM runs WHERE task_id = ? AND role = 'worker' AND seq > "
            "(SELECT retries_from_run FROM tasks WHERE id = ?)"
        )
        if skip:
            query += f" AND (failure_kind IS NULL OR failure_kind NOT IN ({marks}))"
        row = self._db.execute(query, (task_id, task_id, *skip)).fetchone()
        return int(row[0])

    def failed_checks(self, task_id: str, kind: str) -> int:
        """How many rounds of one check failed since you last retried the task."""
        row = self._db.execute(
            "SELECT COUNT(DISTINCT round) FROM checks WHERE task_id = ? AND kind = ? AND passed = 0"
            " AND round > (SELECT retries_from_round FROM tasks WHERE id = ?)",
            (task_id, kind, task_id),
        ).fetchone()
        return int(row[0])

    def reset_retries(self, task_id: str) -> None:
        """Start counting AI Taskyard's own retries afresh: you've stepped in."""
        with self._transaction():
            self._state_of(task_id)
            self._db.execute(
                "UPDATE tasks SET"
                " retries_from_run = (SELECT COALESCE(MAX(seq), 0) FROM runs WHERE task_id = ?),"
                " retries_from_round = (SELECT COALESCE(MAX(round), 0) FROM checks"
                " WHERE task_id = ?),"
                " retries_from_decision = (SELECT COALESCE(MAX(seq), 0) FROM decisions"
                " WHERE task_id = ?) WHERE id = ?",
                (task_id, task_id, task_id, task_id),
            )

    def worker_runs(self, task_id: str) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) FROM runs WHERE task_id = ? AND role = 'worker'", (task_id,)
        ).fetchone()
        return int(row[0])

    def usage_on(self, day: date) -> Usage:
        row = self._db.execute(
            "SELECT COUNT(*), COALESCE(SUM(duration_s), 0), COALESCE(SUM(cost), 0) FROM runs"
            " WHERE substr(started, 1, 10) = ?",
            (day.isoformat(),),
        ).fetchone()
        return Usage(runs=int(row[0]), runtime_s=float(row[1]), cost=float(row[2]))

    def runs_on(self, day: date) -> list[RunRecord]:
        rows = self._db.execute(
            "SELECT task_id, role, runner, started, duration_s, exit_code, failure_kind, cost"
            " FROM runs WHERE started >= ? AND started < ? ORDER BY seq",
            _day_range(day),
        ).fetchall()
        return [RunRecord(*row) for row in rows]

    # --- the daily log (SPEC.md 6.10) -------------------------------------------------------

    def add_news(self, message: str) -> None:
        with self._transaction():
            self._db.execute(
                "INSERT INTO news (at, message) VALUES (?, ?)",
                (now().isoformat(), printable(message)),
            )

    def news_on(self, day: date) -> list[News]:
        rows = self._db.execute(
            "SELECT at, message FROM news WHERE at >= ? AND at < ? ORDER BY seq", _day_range(day)
        ).fetchall()
        return [News(*row) for row in rows]

    def events_on(self, day: date) -> list[Event]:
        """Every task's events on one day, in the order they happened."""
        rows = self._db.execute(
            "SELECT at, kind, from_state, to_state, message, task_id FROM events"
            " WHERE at >= ? AND at < ? ORDER BY seq",
            _day_range(day),
        ).fetchall()
        return [Event(*row) for row in rows]

    def checks_on(self, day: date) -> list[CheckRecord]:
        rows = self._db.execute(
            "SELECT task_id, round, kind, passed, detail, at FROM checks"
            " WHERE at >= ? AND at < ? ORDER BY seq",
            _day_range(day),
        ).fetchall()
        return [CheckRecord(row[0], row[1], row[2], bool(row[3]), row[4], row[5]) for row in rows]

    def decisions_on(self, day: date) -> list[DecisionItem]:
        """Decision items added on one day."""
        rows = self._db.execute(
            f"SELECT {_DECISION_COLUMNS} FROM decisions WHERE created >= ? AND created < ?"
            " ORDER BY seq",
            _day_range(day),
        ).fetchall()
        return [DecisionItem(*row) for row in rows]

    def active_days(self, since: date, before: date) -> list[date]:
        """Days from `since` up to (not including) `before` on which anything was recorded."""
        start, end = since.isoformat(), before.isoformat()
        rows = self._db.execute(
            "SELECT DISTINCT substr(at, 1, 10) FROM events WHERE at >= ? AND at < ?"
            " UNION SELECT substr(at, 1, 10) FROM news WHERE at >= ? AND at < ?"
            " UNION SELECT substr(started, 1, 10) FROM runs WHERE started >= ? AND started < ?",
            (start, end, start, end, start, end),
        ).fetchall()
        return sorted(date.fromisoformat(row[0]) for row in rows)

    def last_move(self, task_id: str) -> Event | None:
        """The event that put the task in the state it's in now: when, and why."""
        row = self._db.execute(
            "SELECT at, kind, from_state, to_state, message, task_id FROM events"
            " WHERE task_id = ? AND kind IN ('created', 'state') ORDER BY seq DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return Event(*row) if row else None

    def daily_summary(self, day: date) -> DailySummary | None:
        row = self._db.execute(
            "SELECT day, summary, finalised, late FROM daily_logs WHERE day = ?",
            (day.isoformat(),),
        ).fetchone()
        return DailySummary(row[0], row[1], row[2], bool(row[3])) if row else None

    def save_daily_summary(self, day: date, summary: str, finalised: datetime, late: bool) -> None:
        """Keep a day's finalised summary. A day is finalised once; later calls change nothing."""
        with self._transaction():
            self._db.execute(
                "INSERT OR IGNORE INTO daily_logs (day, summary, finalised, late)"
                " VALUES (?, ?, ?, ?)",
                (day.isoformat(), summary, finalised.isoformat(timespec="seconds"), int(late)),
            )

    def meta(self, key: str) -> str:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else ""

    def set_meta(self, key: str, value: str) -> None:
        with self._transaction():
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # --- baselines --------------------------------------------------------------------------

    def get_baseline(self, project: str, commit_sha: str, test_command: str) -> Baseline | None:
        row = self._db.execute(
            "SELECT project, commit_sha, test_command, ran_at, status, exit_code, failing,"
            " duration_s, output_tail FROM baselines"
            " WHERE project = ? AND commit_sha = ? AND test_command = ?",
            (project, commit_sha, test_command),
        ).fetchone()
        if row is None:
            return None
        values = list(row)
        values[6] = json.loads(values[6])
        return Baseline(*values)

    def save_baseline(self, baseline: Baseline) -> None:
        with self._transaction():
            self._db.execute(
                "INSERT OR REPLACE INTO baselines (project, commit_sha, test_command, ran_at,"
                " status, exit_code, failing, duration_s, output_tail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    baseline.project,
                    baseline.commit_sha,
                    baseline.test_command,
                    baseline.ran_at,
                    baseline.status,
                    baseline.exit_code,
                    json.dumps(baseline.failing),
                    baseline.duration_s,
                    baseline.output_tail,
                ),
            )

    # --- task worktrees, checks and jobs -----------------------------------------------------

    def get_work(self, task_id: str) -> TaskWork | None:
        row = self._db.execute(
            "SELECT task_id, project, base_commit, branch, worktree, created FROM task_work"
            " WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        values = list(row)
        values[4] = Path(values[4])
        return TaskWork(*values)

    def save_work(self, work: TaskWork) -> None:
        with self._transaction():
            self._db.execute(
                "INSERT OR REPLACE INTO task_work (task_id, project, base_commit, branch,"
                " worktree, created) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    work.task_id,
                    work.project,
                    work.base_commit,
                    work.branch,
                    str(work.worktree),
                    work.created,
                ),
            )

    def delete_work(self, task_id: str) -> None:
        with self._transaction():
            self._db.execute("DELETE FROM task_work WHERE task_id = ?", (task_id,))

    def add_check(
        self, task_id: str, round_: int, kind: str, passed: bool, detail: str, head: str = ""
    ) -> None:
        with self._transaction():
            self._state_of(task_id)
            self._db.execute(
                "INSERT INTO checks (task_id, round, kind, passed, detail, at, head)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, round_, kind, int(passed), detail, now().isoformat(), head),
            )

    def checked_commit(self, task_id: str) -> str | None:
        """The latest commit of the task's branch that passed the evidence check, if any."""
        for check in reversed(self.checks_for(task_id)):
            if check.kind == "evidence" and check.passed and check.head:
                return check.head
        return None

    def checks_for(self, task_id: str, round_: int | None = None) -> list[CheckRecord]:
        query = (
            "SELECT task_id, round, kind, passed, detail, at, head FROM checks WHERE task_id = ?"
        )
        params: tuple = (task_id,)
        if round_ is not None:
            query += " AND round = ?"
            params += (round_,)
        rows = self._db.execute(query + " ORDER BY seq", params).fetchall()
        return [CheckRecord(r[0], r[1], r[2], bool(r[3]), r[4], r[5], r[6]) for r in rows]

    def latest_round(self, task_id: str) -> int:
        row = self._db.execute(
            "SELECT COALESCE(MAX(round), 0) FROM checks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return int(row[0])

    def start_job(
        self, task_id: str, kind: str, runner: str = "", process: tuple[int, str] = (0, "")
    ) -> None:
        """Record a job as running; `process` is its program's (pid, when it started)."""
        with self._transaction():
            self._db.execute(
                "INSERT OR REPLACE INTO jobs (task_id, kind, started, runner, pid, pid_started)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, kind, now().isoformat(), runner, *process),
            )
            self._db.execute("DELETE FROM job_activity WHERE task_id = ?", (task_id,))

    def end_job(self, task_id: str) -> None:
        with self._transaction():
            self._db.execute("DELETE FROM jobs WHERE task_id = ?", (task_id,))
            self._db.execute("DELETE FROM job_activity WHERE task_id = ?", (task_id,))

    def jobs(self) -> list[JobRecord]:
        """Every job recorded as running."""
        rows = self._db.execute(
            "SELECT j.task_id, j.kind, j.started, j.runner, COALESCE(a.at, ''), j.pid,"
            " j.pid_started FROM jobs j"
            " LEFT JOIN job_activity a ON a.task_id = j.task_id ORDER BY j.started"
        )
        return [JobRecord(*row) for row in rows.fetchall()]

    def set_job_activity(self, task_id: str, when: datetime) -> None:
        with self._transaction():
            self._db.execute(
                "INSERT INTO job_activity (task_id, at) VALUES (?, ?)"
                " ON CONFLICT (task_id) DO UPDATE SET at = excluded.at",
                (task_id, when.isoformat(timespec="seconds")),
            )

    # --- the decision queue (SPEC.md 6.4) -----------------------------------------------------

    def add_decision(self, task_id: str, kind: str, detail: str) -> int:
        """Queue something for the orchestrator. Returns its number."""
        with self._transaction():
            self._state_of(task_id)
            cursor = self._db.execute(
                "INSERT INTO decisions (task_id, kind, detail, status, created)"
                " VALUES (?, ?, ?, 'waiting', ?)",
                (task_id, kind, printable(detail), now().isoformat()),
            )
        return int(cursor.lastrowid or 0)

    def decisions(
        self, status: str | tuple[str, ...] | None = None, task_id: str | None = None
    ) -> list[DecisionItem]:
        """Decision items, oldest first, filtered by status and task."""
        query = f"SELECT {_DECISION_COLUMNS} FROM decisions WHERE 1 = 1"
        params: list = []
        if status is not None:
            wanted = (status,) if isinstance(status, str) else status
            query += f" AND status IN ({','.join('?' * len(wanted))})"
            params += wanted
        if task_id is not None:
            query += " AND task_id = ?"
            params.append(task_id)
        rows = self._db.execute(query + " ORDER BY seq", params).fetchall()
        return [DecisionItem(*row) for row in rows]

    def take_decisions(self, seqs: Iterable[int]) -> int:
        """Hand waiting items to a new orchestrator call. Returns the call's number."""
        with self._transaction():
            row = self._db.execute("SELECT value FROM meta WHERE key = 'last_call'").fetchone()
            call = int(row[0]) + 1 if row else 1
            self._db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_call', ?)", (str(call),)
            )
            for seq in seqs:
                self._db.execute(
                    "UPDATE decisions SET status = 'taken', call = ?, taken_at = ?"
                    " WHERE seq = ? AND status = 'waiting'",
                    (call, now().isoformat(), seq),
                )
        return call

    def release_decision(self, seq: int, unusable: bool = False) -> int:
        """Put a taken item back in the queue. `unusable` counts a try that gave no usable
        answer. Returns the item's tries so far."""
        with self._transaction():
            self._db.execute(
                "UPDATE decisions SET status = 'waiting', call = NULL, taken_at = NULL,"
                " tries = tries + ? WHERE seq = ?",
                (int(unusable), seq),
            )
            row = self._db.execute("SELECT tries FROM decisions WHERE seq = ?", (seq,)).fetchone()
        return int(row[0]) if row else 0

    def finish_decision(self, seq: int, status: str, outcome: str) -> None:
        """Mark an item done (decided) or dropped (no longer needed), and record what or why."""
        assert status in ("done", "dropped")
        with self._transaction():
            self._db.execute(
                "UPDATE decisions SET status = ?, outcome = ?, finished = ? WHERE seq = ?",
                (status, printable(outcome), now().isoformat(), seq),
            )

    def decided(self, task_id: str, kind: str, outcome: str | None = None) -> int:
        """How many items of one kind the orchestrator has decided for a task since you last
        retried it, optionally only those with one outcome."""
        query = (
            "SELECT COUNT(*) FROM decisions WHERE task_id = ? AND kind = ? AND status = 'done'"
            " AND seq > (SELECT retries_from_decision FROM tasks WHERE id = ?)"
        )
        params: list = [task_id, kind, task_id]
        if outcome is not None:
            query += " AND outcome LIKE ?"
            params.append(outcome + "%")
        row = self._db.execute(query, params).fetchone()
        return int(row[0])

    # --- paused runners -------------------------------------------------------------------------

    def pause_runner(self, name: str, reason: str) -> None:
        with self._transaction():
            self._db.execute(
                "INSERT OR REPLACE INTO paused_runners (name, reason, since) VALUES (?, ?, ?)",
                (name, reason, now().isoformat()),
            )

    def unpause_runner(self, name: str) -> bool:
        """Returns True if the runner was paused."""
        with self._transaction():
            cursor = self._db.execute("DELETE FROM paused_runners WHERE name = ?", (name,))
        return cursor.rowcount > 0

    def paused_runners(self) -> dict[str, PausedRunner]:
        rows = self._db.execute("SELECT name, reason, since FROM paused_runners ORDER BY name")
        return {row[0]: PausedRunner(*row) for row in rows.fetchall()}

    def set_risk(self, task_id: str, risk: str, reason: str) -> None:
        """Change a task's risk level, in state.db and in its task.md, and record why."""
        if risk not in RISK_LEVELS:
            raise ValueError(f"unknown risk level {risk!r}")
        path = self.task_file(task_id)
        task = Task.from_markdown(path.read_text(encoding="utf-8"))
        task.risk = risk
        with self._transaction():
            self._state_of(task_id)
            self._db.execute(
                "UPDATE tasks SET risk = ?, updated = ? WHERE id = ?",
                (risk, now().isoformat(), task_id),
            )
            self._add_event(task_id, "note", None, None, f"risk set to {risk}: {reason}")
            _write_text(path, task.to_markdown())

    # --- the librarian's queue and fact ids (SPEC.md 6.9) -------------------------------------

    def tasks_to_learn_from(self, never_started: Iterable[str] = ()) -> list[tuple[str, int]]:
        """Tasks that ended (done, failed or needs_you) after worker or verifier runs the
        librarian hasn't looked at yet, with the last of those runs. Runs that failed in one of
        the `never_started` ways did no work, so they don't count."""
        skip = tuple(never_started)
        marks = ",".join("?" * len(skip))
        worked = f" AND (r.failure_kind IS NULL OR r.failure_kind NOT IN ({marks}))" if skip else ""
        rows = self._db.execute(
            "SELECT r.task_id, MAX(r.seq) FROM runs r JOIN tasks t ON t.id = r.task_id"
            " WHERE r.role IN ('worker', 'verifier') AND t.state IN ('done', 'failed', 'needs_you')"
            f"{worked} GROUP BY r.task_id HAVING MAX(r.seq) > COALESCE("
            "(SELECT MAX(l.through_run) FROM learning l WHERE l.task_id = r.task_id), 0)"
            " ORDER BY MIN(t.seq)",
            skip,
        ).fetchall()
        return [(str(row[0]), int(row[1])) for row in rows]

    def add_learning(self, task_id: str, through_run: int) -> int:
        with self._transaction():
            self._state_of(task_id)
            cursor = self._db.execute(
                "INSERT INTO learning (task_id, through_run, step, created)"
                " VALUES (?, ?, 'librarian', ?)",
                (task_id, through_run, now().isoformat()),
            )
        return int(cursor.lastrowid or 0)

    def learning(
        self, step: str | tuple[str, ...] | None = None, task_id: str | None = None
    ) -> list[LearningItem]:
        """Learning items, oldest first, filtered by step and task."""
        query = f"SELECT {_LEARNING_COLUMNS} FROM learning WHERE 1 = 1"
        params: list = []
        if step is not None:
            wanted = (step,) if isinstance(step, str) else step
            query += f" AND step IN ({','.join('?' * len(wanted))})"
            params += wanted
        if task_id is not None:
            query += " AND task_id = ?"
            params.append(task_id)
        rows = self._db.execute(query + " ORDER BY seq", params).fetchall()
        return [_learning_item(row) for row in rows]

    def get_learning(self, seq: int) -> LearningItem:
        row = self._db.execute(
            f"SELECT {_LEARNING_COLUMNS} FROM learning WHERE seq = ?", (seq,)
        ).fetchone()
        if row is None:
            raise KeyError(seq)
        return _learning_item(row)

    def start_learning(self, seq: int) -> None:
        with self._transaction():
            self._db.execute(
                "UPDATE learning SET started = ? WHERE seq = ?", (now().isoformat(), seq)
            )

    def release_learning(self, seq: int, unusable: bool = False) -> int:
        """Its run ended without a usable answer: it waits to be tried again. `unusable`
        counts the try. Returns its tries so far at this step."""
        with self._transaction():
            self._db.execute(
                "UPDATE learning SET started = NULL, tries = tries + ? WHERE seq = ?",
                (int(unusable), seq),
            )
            row = self._db.execute("SELECT tries FROM learning WHERE seq = ?", (seq,)).fetchone()
        return int(row[0]) if row else 0

    def to_confirm(self, seq: int, facts: list[str]) -> None:
        """The librarian is done; the verifier checks these draft facts next."""
        with self._transaction():
            self._db.execute(
                "UPDATE learning SET step = 'confirm', facts = ?, tries = 0, started = NULL"
                " WHERE seq = ?",
                (",".join(facts), seq),
            )

    def finish_learning(self, seq: int, step: str, outcome: str) -> None:
        assert step in ("done", "dropped")
        with self._transaction():
            self._db.execute(
                "UPDATE learning SET step = ?, started = NULL, finished = ?, outcome = ?"
                " WHERE seq = ?",
                (step, now().isoformat(), printable(outcome), seq),
            )

    def next_fact_number(self, at_least: int = 0) -> int:
        """A number for a new fact (F-0007): one more than any handed out, or than
        `at_least` (the highest found in the knowledge folder)."""
        with self._transaction():
            row = self._db.execute("SELECT value FROM meta WHERE key = 'last_fact'").fetchone()
            number = max(int(row[0]) if row else 0, at_least) + 1
            self._db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_fact', ?)", (str(number),)
            )
        return number

    # --- the splitter's queue (SPEC.md 6.1) ---------------------------------------------------

    def add_split(self, task_id: str) -> int:
        with self._transaction():
            self._state_of(task_id)
            cursor = self._db.execute(
                "INSERT INTO splits (task_id, created) VALUES (?, ?)", (task_id, now().isoformat())
            )
        return int(cursor.lastrowid or 0)

    def splits(self, step: str | None = None, task_id: str | None = None) -> list[SplitItem]:
        """Splitter items, oldest first, filtered by step and task."""
        query = f"SELECT {_SPLIT_COLUMNS} FROM splits WHERE 1 = 1"
        params: list = []
        if step is not None:
            query += " AND step = ?"
            params.append(step)
        if task_id is not None:
            query += " AND task_id = ?"
            params.append(task_id)
        rows = self._db.execute(query + " ORDER BY seq", params).fetchall()
        return [SplitItem(*row) for row in rows]

    def split_waiting(self, task_id: str) -> bool:
        """True while the splitter still has to look at the task's input."""
        row = self._db.execute(
            "SELECT 1 FROM splits WHERE task_id = ? AND step = 'waiting'", (task_id,)
        ).fetchone()
        return row is not None

    def start_split(self, seq: int) -> None:
        with self._transaction():
            self._db.execute(
                "UPDATE splits SET started = ? WHERE seq = ?", (now().isoformat(), seq)
            )

    def release_split(self, seq: int, unusable: bool = False) -> int:
        """Its run ended without a usable answer: it waits to be tried again. `unusable`
        counts the try. Returns its tries so far."""
        with self._transaction():
            self._db.execute(
                "UPDATE splits SET started = NULL, tries = tries + ? WHERE seq = ?",
                (int(unusable), seq),
            )
            row = self._db.execute("SELECT tries FROM splits WHERE seq = ?", (seq,)).fetchone()
        return int(row[0]) if row else 0

    def finish_split(self, seq: int, step: str, outcome: str) -> None:
        assert step in ("done", "dropped")
        with self._transaction():
            self._db.execute(
                "UPDATE splits SET step = ?, started = NULL, finished = ?, outcome = ?"
                " WHERE seq = ?",
                (step, now().isoformat(), printable(outcome), seq),
            )

    def rewrite_task(
        self, task_id: str, *, title: str, what: str, done_when: str, reason: str
    ) -> None:
        """Give a task a new title and text, in state.db and its task.md, and record why."""
        path = self.task_file(task_id)
        task = Task.from_markdown(path.read_text(encoding="utf-8"))
        task.title, task.what, task.done_when = title.strip(), what, done_when
        text = task.to_markdown()  # validates the fields
        with self._transaction():
            self._state_of(task_id)
            self._db.execute(
                "UPDATE tasks SET title = ?, updated = ? WHERE id = ?",
                (task.title, now().isoformat(), task_id),
            )
            self._add_event(task_id, "note", None, None, reason)
            _write_text(path, text)

    def transaction(self) -> _Transaction:
        """Several changes to state.db that are recorded together, or not at all."""
        return self._transaction()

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
            (task_id, now().isoformat(), kind, from_state, to_state, printable(message)),
        )


_TASK_COLUMNS = (
    "id, title, project, source, source_id, trust, risk, priority, state, created, updated,"
    " parent_id"
)
_DECISION_COLUMNS = (
    "seq, task_id, kind, detail, status, created, call, taken_at, tries, outcome, finished"
)
_LEARNING_COLUMNS = (
    "seq, task_id, through_run, step, facts, tries, created, started, finished, outcome"
)
_SPLIT_COLUMNS = "seq, task_id, step, tries, created, started, finished, outcome"


def _learning_item(row: tuple) -> LearningItem:
    values = list(row)
    values[4] = [fact for fact in str(values[4]).split(",") if fact]
    return LearningItem(*values)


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


def _day_range(day: date) -> tuple[str, str]:
    """Timestamps on a day (local time, as recorded) sort between these two strings."""
    return day.isoformat(), (day + timedelta(days=1)).isoformat()


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 30000")
    return db


def _write_text(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
