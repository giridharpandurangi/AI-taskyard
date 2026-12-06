"""Command-line entry point: `ai-taskyard` (SPEC.md 6.13)."""

from __future__ import annotations

import argparse
import builtins
import contextlib
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from ai_taskyard import __version__, dailylog, knowledge
from ai_taskyard.config import (
    Config,
    ConfigError,
    load_config,
    resolve_workspace,
    write_example_config,
)
from ai_taskyard.doctor import FAIL, OK, WARN, count, run_doctor
from ai_taskyard.intake.base import source_label
from ai_taskyard.intake.cli_input import AddError, add_from_cli
from ai_taskyard.intake.folder import ADAPTER as FOLDER
from ai_taskyard.knowledge import (
    DRAFT,
    FACT_STATUSES,
    FACTS_FILE,
    RETIRED,
    SCOPE_ALL,
    FactError,
    FactNotFound,
    all_facts,
    hidden_because,
)
from ai_taskyard.learning import LEARNING_STEPS
from ai_taskyard.loop import Engine, Step, StopSignal
from ai_taskyard.models import FINAL_STATES, RISK_LEVELS, STATES
from ai_taskyard.preflight import TASK_ROLES
from ai_taskyard.redact import printable
from ai_taskyard.roles.worker import add_note, answer_questions, open_questions
from ai_taskyard.runlock import RunLock
from ai_taskyard.runners import RunnerConfigError, load_runner_setup
from ai_taskyard.status import ANSWER_MOVE, YOUR_MOVE, plain_move, status_lines
from ai_taskyard.store import InvalidMove, Store, TaskNotFound, TaskRow, WorkspaceError, now
from ai_taskyard.taskwork import cleanup
from ai_taskyard.worktrees import WorktreeError


def print(*values: object, **options) -> None:
    """Everything the command line shows goes through here, so text from outside (an email's
    subject, a file's name, an error a mail server sent) can't send control codes to your
    terminal: no escape sequences, no bells, no changed window titles."""
    builtins.print(*(printable(str(value)) for value in values), **options)


DESCRIPTION = "Run AI coding agents on tasks, and check every result before it counts as done."


class CommandError(Exception):
    """A problem to report to the user, without a traceback."""


# --- commands -----------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    existed = Store.db_path(workspace).exists()
    with Store.create(workspace) as store:
        wrote_config = write_example_config(workspace)
        if not existed:
            # The inbox is made empty with the workspace: it's switched on from now, so a
            # file you drop in before the first `run` isn't skipped as "already there".
            with contextlib.suppress(ConfigError):
                if load_config(workspace).folder.enabled:
                    store.connect_source(FOLDER)
    print(f"{'Workspace ready' if existed else 'Created workspace'}: {workspace}")
    if wrote_config:
        print(f"Wrote example config: {workspace / 'config.toml'}")
    else:
        print(f"Kept your existing config: {workspace / 'config.toml'}")
    print()
    print("Next: list your projects in config.toml, then add a task:")
    print('  ai-taskyard add "Fix the login page" --project NAME')
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    print(f"Checking AI Taskyard in {workspace}")
    sections = run_doctor(workspace)
    marks = {OK: "ok  ", WARN: "WARN", FAIL: "FAIL"}
    for section in sections:
        print()
        print(section.title)
        for finding in section.findings:
            print(f"  {marks[finding.level]}  {finding.message}")
    problems, warnings = count(sections, FAIL), count(sections, WARN)
    print()
    if not problems and not warnings:
        print("All good.")
    else:
        parts = []
        if problems:
            parts.append(f"{problems} problem{'s' if problems != 1 else ''}")
        if warnings:
            parts.append(f"{warnings} warning{'s' if warnings != 1 else ''}")
        print(f"{', '.join(parts)}.")
    return 1 if problems else 0


def cmd_add(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    with Store.open(workspace) as store:
        config = load_config(workspace)
        task = add_from_cli(
            store,
            config,
            title=args.title,
            project=args.project,
            file=Path(args.file) if args.file else None,
            risk=args.risk,
        )
        row = store.get_task(task.id)
        print(f"Added {task.id}: {task.title}")
        print(f"  project: {task.project}  risk: {task.risk or 'not set yet'}  state: {row.state}")
        if row.state == "awaiting_approval":
            print(f"  waiting for your OK: {store.events(task.id)[-1].message}")
            print(f"  decide with: ai-taskyard approve {task.id}  (or reject {task.id})")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    with Store.open(workspace) as store:
        config = load_config(workspace)
        lock = RunLock(workspace)
        if not lock.acquire():
            raise CommandError("another `ai-taskyard run` is already working on this workspace")
        with lock, _stop_on_sigterm():
            engine = Engine(store, config, on_step=_print_step)
            if not config.folder.enabled:
                print("The folder inbox is switched off in config.toml ([intake.folder] enabled).")
            if args.once:
                engine.run_until_idle()
                _print_summary(store)
            else:
                print(f"AI Taskyard is running on {workspace}. Press Ctrl-C to stop.", flush=True)
                engine.run_forever()
                print("Stopped.")
    return 0


@contextlib.contextmanager
def _stop_on_sigterm():
    """While `run` runs, SIGTERM (how systemd and launchd stop a service) stops it the way
    Ctrl-C does: the AI tools it started are stopped too, and their tasks put back."""

    def stop(signum, frame):
        raise StopSignal

    try:
        previous = signal.signal(signal.SIGTERM, stop)
    except ValueError:  # not the main thread: leave signals alone
        previous = stop = None
    try:
        yield
    finally:
        if stop is not None:
            # None means a handler set outside Python, which Python can't put back.
            signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


def cmd_status(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    config, problem = _config_or_problem(workspace)
    with Store.open(workspace) as store:
        for line in status_lines(store, config, config_problem=problem):
            print(line)
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    day = _day(args.date)
    with Store.open(workspace) as store:
        path = dailylog.log_path(store, day)
        finalised = store.daily_summary(day) is not None
        if finalised and path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
        elif day > now().date():
            raise CommandError(f"{day.isoformat()} hasn't happened yet")
        elif (
            finalised
            or day == now().date()
            or path.is_file()
            or store.active_days(day, day + timedelta(days=1))
        ):
            config, _ = _config_or_problem(workspace)
            text = dailylog.render(store, config, day)
        else:
            raise CommandError(f"nothing was recorded on {day.isoformat()}")
    print(printable(text).rstrip())
    return 0


def _day(text: str | None) -> date:
    """A date for `log`: YYYY-MM-DD, today or yesterday."""
    today = now().date()
    if text is None or text.lower() == "today":
        return today
    if text.lower() == "yesterday":
        return today - timedelta(days=1)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise CommandError(f"{text!r} isn't a date: use YYYY-MM-DD, today or yesterday") from None


def _config_or_problem(workspace: Path) -> tuple[Config | None, str]:
    """The config, or None and what's wrong with it: `status` and `log` still work."""
    try:
        return load_config(workspace), ""
    except ConfigError as exc:
        return None, str(exc)


def _print_step(step: Step) -> None:
    first, *rest = step.text.splitlines() or [""]
    label = step.task_id or "*"  # news about AI Taskyard as a whole, like a paused runner
    print(f"{now():%H:%M:%S}  {label:<6}  {first}", flush=True)
    for line in rest:
        print(f"{'':18}{line}", flush=True)


def _print_summary(store: Store) -> None:
    rows = store.list_tasks()
    if not rows:
        print("No tasks yet.")
        _print_sources(store)
        return
    counts = {state: sum(1 for r in rows if r.state == state) for state in STATES}
    shown = ", ".join(f"{n} {state}" for state, n in counts.items() if n)
    print()
    print(f"Nothing more to do for now. Tasks: {shown}.")
    waiting = [r for r in rows if r.state in YOUR_MOVE]
    if waiting:
        print("Waiting for you:")
        for row in waiting:
            move = YOUR_MOVE[row.state]
            if row.state == "needs_you" and open_questions(store, row.id):
                move = ANSWER_MOVE
            print(f"  {row.id}  {row.state:<17}  {plain_move(move, row.id)}")
    _print_paused(store)
    _print_sources(store)
    _print_splits(store)
    _print_learning(store)


def _print_splits(store: Store) -> None:
    """Queued inputs the splitter hasn't looked at yet (ones waiting for your OK are above)."""
    left = [
        item.task_id
        for item in store.splits("waiting")
        if store.get_task(item.task_id).state == "queued"
    ]
    if left:
        print(
            f"The splitter still has {_plural(len(left), 'input')} to check for several "
            f"requests ({', '.join(left)}); `ai-taskyard run` goes on with it."
        )


def _print_sources(store: Store) -> None:
    unhealthy = [health for health in store.source_health().values() if not health.healthy]
    if unhealthy:
        print("Intake sources that need you (AI Taskyard keeps trying them):")
        for health in unhealthy:
            print(
                f"  {source_label(health.adapter)}: {health.failed_in_row} failed checks in a "
                f"row; last error: {health.last_error}"
            )


def _print_learning(store: Store) -> None:
    left = {item.task_id for item in store.learning(LEARNING_STEPS)}
    if left:
        print(
            f"The librarian still has {_plural(len(left), 'task')} to learn from "
            f"({', '.join(sorted(left))}); `ai-taskyard run` goes on with it."
        )
    drafts = [fact for fact in all_facts(store)[0] if fact.status == DRAFT]
    if drafts:
        print(
            f"Facts to review: {_plural(len(drafts), 'draft')}. See `ai-taskyard facts list "
            "--status draft`, then `facts confirm` or `facts retire` each."
        )


def _print_paused(store: Store) -> None:
    paused = store.paused_runners()
    if paused:
        print("Paused runners (fix them, then retry a task that uses them):")
        for runner in paused.values():
            print(f"  {runner.name}: {runner.reason}")


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'s' if count != 1 else ''}"


@dataclass(frozen=True)
class TaskControl:
    """A command that moves a task from one state to another on your say-so (SPEC.md 6.13)."""

    from_states: tuple[str, ...]
    to_state: str
    message: str  # recorded in the task's history
    works_on: str  # for the error when the task is in another state
    done: str  # printed afterwards; {id} is the task


UNFINISHED = tuple(state for state in STATES if state not in FINAL_STATES)
STOPPABLE = ("preflight", "planning", "working", "checking")

TASK_CONTROLS = {
    "approve": TaskControl(
        ("awaiting_approval",),
        "queued",
        "approved by you",
        "a task waiting for your approval",
        "Approved {id}. It's queued; `ai-taskyard run` picks it up.",
    ),
    "reject": TaskControl(
        ("awaiting_approval",),
        "cancelled",
        "rejected by you",
        "a task waiting for your approval",
        "Rejected {id}. It's cancelled and kept for the record.",
    ),
    "retry": TaskControl(
        ("needs_you", "failed"),
        "queued",
        "sent back to the queue by you",
        "a task that needs you or has failed",
        "{id} is back in the queue; `ai-taskyard run` picks it up.",
    ),
    "cancel": TaskControl(
        UNFINISHED,
        "cancelled",
        "cancelled by you",
        "a task that isn't finished",
        "Cancelled {id}. It's kept for the record.",
    ),
    "stop": TaskControl(
        STOPPABLE,
        "needs_you",
        "stopped by you. Its worktree and logs are kept; `ai-taskyard retry {id}` starts it again",
        "a task that is under way (preflight, planning, working or checking)",
        "Stopped {id}. If `ai-taskyard run` is working on it, the run stops within a few "
        "seconds. Its worktree and logs are kept; `ai-taskyard retry {id}` starts it again.",
    ),
    "fail": TaskControl(
        ("needs_you",),
        "failed",
        "given up by you",
        "a task that needs you",
        "Gave up on {id}: it's failed, and kept for the record. Its worktree, branch and logs, "
        "if it has any, stay until `ai-taskyard cleanup {id}`; `ai-taskyard retry {id}` brings "
        "it back.",
    ),
}


def cmd_task_control(args: argparse.Namespace) -> int:
    control = TASK_CONTROLS[args.command]
    reason = getattr(args, "reason", None)  # only `fail` takes one
    if reason is not None:
        reason = " ".join(reason.split())  # one line in the task's history and the daily log
        if not reason:
            raise CommandError("the reason is empty: say why, or leave --reason out")
    workspace = resolve_workspace(args.workspace)
    with Store.open(workspace) as store:
        row = store.get_task(args.task_id)
        if row.state not in control.from_states:
            raise CommandError(
                f"{row.id} is {row.state}; `{args.command}` only works on {control.works_on}"
            )
        if args.command == "fail":
            _check_children_stopped(store, row.id)
        message = control.message.format(id=row.id)
        if reason:
            message += f": {reason}"
        unpaused: list[str] = []
        if control.to_state == "queued":
            config = load_config(workspace)
            _check_can_run(row, config)
        if args.command == "retry":  # you've stepped in: AI Taskyard's own retries start afresh
            store.reset_retries(row.id)
            unpaused = _unpause_task_runners(store, config, row.id)
        store.set_state(row.id, control.to_state, message)
        children = _with_children(store, row.id, args.command)
        to_split = args.command == "approve" and store.split_waiting(row.id)
    print(control.done.format(id=row.id))
    if to_split:
        print(
            "First the splitter checks whether its input asks for several things; any tasks "
            "split from it are approved with it."
        )
    if children:
        print(f"Its child tasks too: {', '.join(children)}.")
    for name in unpaused:
        print(f"Runner {name} is no longer paused.")
    return 0


# What `stop` and `fail` on a parent task write in its child tasks' history. `retry` on the
# parent brings back the children that went with it, and no others.
STOPPED_WITH_PARENT = "stopped with its parent task"
FAILED_WITH_PARENT = "failed with its parent task"
_WENT_WITH_PARENT = {"needs_you": STOPPED_WITH_PARENT, "failed": FAILED_WITH_PARENT}


def _with_children(store: Store, task_id: str, command: str) -> list[str]:
    """`cancel`, `stop`, `fail` and `retry` on a task split into child tasks apply to them
    too. A child that hasn't started (`new`) waits for its turn, which comes only while its
    parent is working, so `stop` and `fail` leave it as it is."""
    done = []
    for child in store.children(task_id):
        if command == "cancel" and child.state not in FINAL_STATES:
            store.set_state(child.id, "cancelled", f"cancelled with its parent task {task_id}")
        elif command == "stop" and child.state in STOPPABLE:
            store.set_state(child.id, "needs_you", f"{STOPPED_WITH_PARENT} {task_id}")
        elif command == "fail" and child.state == "needs_you":
            store.set_state(child.id, "failed", f"{FAILED_WITH_PARENT} {task_id}")
        elif command == "retry" and _went_with_parent(store, child):
            store.reset_retries(child.id)
            store.set_state(child.id, "queued", f"retried with its parent task {task_id}")
        else:
            continue
        done.append(child.id)
    return done


def _went_with_parent(store: Store, child: TaskRow) -> bool:
    """True if `stop` or `fail` on its parent put the child task where it is now."""
    said = _WENT_WITH_PARENT.get(child.state)
    return said is not None and _last_move(store, child.id).startswith(said)


def _last_move(store: Store, task_id: str) -> str:
    """Why the task last changed state. Notes written since (the librarian's, say) don't count."""
    moves = [event for event in store.events(task_id) if event.kind == "state"]
    return moves[-1].message if moves else ""


def _check_children_stopped(store: Store, task_id: str) -> None:
    """`fail` gives up only on work that has stopped: a child task still under way would go on
    running, on work nobody wants any more."""
    for child in store.children(task_id):
        if child.state not in FINAL_STATES and child.state not in ("new", "needs_you"):
            raise CommandError(
                f"{task_id}'s child task {child.id} is {child.state}, so its work goes on. "
                f"Stop or cancel {child.id} first, or wait until it needs you or is finished."
            )


def _unpause_task_runners(store: Store, config: Config, task_id: str) -> list[str]:
    """A retry means you've fixed what paused the runners this task uses (SPEC.md 6.7)."""
    setup = load_runner_setup(config.raw)
    names = []
    for role in TASK_ROLES:
        with contextlib.suppress(RunnerConfigError):
            names.append(setup.runner_for(role).name)
    switched = store.worker_runner(task_id)  # the orchestrator moved its worker to another
    if switched:
        names.append(switched)
    return [name for name in dict.fromkeys(names) if store.unpause_runner(name)]


def cmd_answer(args: argparse.Namespace) -> int:
    if args.file:
        try:
            text = Path(args.file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CommandError(f"can't read {args.file}: {exc}") from None
    else:
        text = args.text
    text = text.strip()
    if not text:
        raise CommandError("the answer is empty")
    workspace = resolve_workspace(args.workspace)
    with Store.open(workspace) as store:
        row = store.get_task(args.task_id)
        if row.state != "needs_you":
            raise CommandError(
                f"{row.id} is {row.state}; `answer` works on a task waiting for your answer"
            )
        if not open_questions(store, row.id):
            raise CommandError(
                f"{row.id} has no open question. If it needs something else, fix that, then "
                f"`ai-taskyard retry {row.id}`."
            )
        _check_can_run(row, load_config(workspace))
        answer_questions(store, row.id, "the owner", text)
        store.set_state(row.id, "queued", f"answered by you: {text.splitlines()[0][:80]}")
    print(f"Answered {row.id}. It's back in the queue; `ai-taskyard run` picks it up.")
    return 0


def cmd_signoff(args: argparse.Namespace) -> int:
    with Store.open(resolve_workspace(args.workspace)) as store:
        row = _awaiting_signoff(store, args.task_id, "signoff")
        store.add_check(row.id, store.latest_round(row.id), "signoff", True, "signed off by you")
        store.set_state(row.id, "closing", "signed off by you")
    print(f"Signed off {row.id}. `ai-taskyard run` closes it.")
    return 0


def cmd_send_back(args: argparse.Namespace) -> int:
    notes = args.notes.strip()
    if not notes:
        raise CommandError("say what the worker should change, with --notes")
    with Store.open(resolve_workspace(args.workspace)) as store:
        row = _awaiting_signoff(store, args.task_id, "send-back")
        add_note(store, row.id, "Sent back by you", notes)
        store.set_state(row.id, "working", f"sent back by you: {notes.splitlines()[0]}")
    print(f"Sent {row.id} back to the worker with your notes. `ai-taskyard run` restarts it.")
    return 0


def _awaiting_signoff(store: Store, task_id: str, command: str) -> TaskRow:
    row = store.get_task(task_id)
    if row.state != "awaiting_signoff":
        raise CommandError(
            f"{row.id} is {row.state}; `{command}` only works on a task waiting for your sign-off"
        )
    return row


# While a task is in one of these states, its worktree is in use or waiting for your review.
BUSY_STATES = ("preflight", "planning", "working", "checking", "closing", "awaiting_signoff")


def cmd_cleanup(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    with Store.open(workspace) as store:
        row = store.get_task(args.task_id)
        if row.state in BUSY_STATES:
            raise CommandError(
                f"{row.id} is {row.state}, so its worktree is in use. "
                f"Stop or cancel it first (`ai-taskyard cancel {row.id}`)."
            )
        project = load_config(workspace).projects.get(row.project)
        try:
            removed = cleanup(store, project, row.id)
        except WorktreeError as exc:
            raise CommandError(str(exc)) from None
        if removed:
            store.add_note(row.id, "cleaned up by you: removed " + ", ".join(removed))
    if not removed:
        print(f"{row.id} has no worktree or branch to remove.")
    for item in removed:
        print(f"Removed {item}")
    return 0


def _check_can_run(row: TaskRow, config: Config) -> None:
    """Don't queue a task that can't run, when you could fix that first."""
    if not row.project:
        raise CommandError(
            f"{row.id} has no project, so it can't run. Reject or cancel it, then add it again "
            "with --project NAME."
        )
    if row.project not in config.projects:
        raise CommandError(
            f"{row.id}'s project {row.project!r} isn't in config.toml. "
            "Add it there, then try again."
        )


def cmd_list(args: argparse.Namespace) -> int:
    with Store.open(resolve_workspace(args.workspace)) as store:
        rows = store.list_tasks(args.state)
    if not rows:
        print(f"No tasks in state {args.state}." if args.state else "No tasks yet.")
        return 0
    table = [("ID", "STATE", "RISK", "PROJECT", "TITLE")]
    table += [(r.id, r.state, r.risk or "-", r.project or "-", r.title) for r in rows]
    widths = [max(len(line[i]) for line in table) for i in range(4)]
    for line in table:
        cells = [cell.ljust(width) for cell, width in zip(line[:4], widths, strict=True)]
        print("  ".join([*cells, line[4]]))
    return 0


# Files a task folder can hold (SPEC.md 9.2), shown by `show` when they exist.
TASK_DETAIL_FILES = (
    "preflight.md",
    "plan.md",
    "progress.md",
    "questions.md",
    "report.md",
    "notes.md",
    "decisions.md",
    FACTS_FILE,  # the knowledge-base facts its prompts were given
)


def cmd_show(args: argparse.Namespace) -> int:
    with Store.open(resolve_workspace(args.workspace)) as store:
        row = store.get_task(args.task_id)
        events = store.events(row.id)
        folder = store.task_dir(row.id)
        work = store.get_work(row.id)
        checks = store.checks_for(row.id)
        children = store.children(row.id)
        learned = _learned(store, row.id)
        same_input = store.tasks_for_source(row.source_id)
        to_split = store.split_waiting(row.id)

    print(f"{row.id}  {row.title}")
    print(f"State:    {row.state} (since {_when(row.updated)})")
    print(f"Project:  {row.project or '-'}")
    print(f"Risk:     {row.risk or 'not set yet'}    Priority: {row.priority}")
    print(f"Source:   {row.source} ({row.source_id}), {row.trust}")
    print(f"Folder:   {folder}")
    originals = sorted(p.name for p in (folder / "source").glob("*")) if folder.exists() else []
    if originals:
        print(f"Original: {', '.join(originals)}")
    if work is not None:
        where = f"worktree {work.worktree}" if work.worktree.exists() else "worktree removed"
        print(f"Branch:   {work.branch} ({where})")
    if row.parent_id:
        print(f"Parent:   {row.parent_id} (this is one of its child tasks)")
    if children:
        print(f"Children: {', '.join(f'{c.id} ({c.state})' for c in children)}")
    if len(same_input) > 1:
        print(f"Split:    its input became tasks {', '.join(same_input)}")
    if to_split:
        print(
            "Split:    waiting for the splitter to check whether its input asks for several things"
        )
    for line in learned:
        print(line)

    for name in ("task.md", *TASK_DETAIL_FILES):
        path = folder / name
        if path.is_file():
            print()
            print(f"--- {name} ---")
            print(printable(path.read_text(encoding="utf-8", errors="replace")).rstrip())
    for path in sorted(folder.glob("verdict-*.json")):
        print()
        print(f"--- {path.name} ---")
        print(printable(path.read_text(encoding="utf-8", errors="replace")).rstrip())

    if checks:
        print()
        print("Checks:")
        width = max(len(check.kind) for check in checks)
        for check in checks:
            result = "passed" if check.passed else "FAILED"
            detail = printable(check.detail)
            print(f"  round {check.round}  {check.kind:<{width}}  {result}  {detail}")

    print()
    print("History:")
    for event in events:
        if event.kind == "state":
            what = f"{event.from_state} -> {event.to_state}"
        elif event.kind == "created":
            what = "created"
        else:
            what = "note"
        message = f"  {printable(event.message)}" if event.message else ""
        print(f"  {_when(event.at)}  {what}{message}")
    return 0


def _when(stamp: str) -> str:
    """2026-12-01T10:15:00+05:30 -> 2026-12-01 10:15:00"""
    return stamp[:19].replace("T", " ")


def _learned(store: Store, task_id: str) -> list[str]:
    """Lines about what the librarian learned from a task, for `show`."""
    lines = []
    facts = [fact for fact in all_facts(store)[0] if fact.source_task == task_id]
    if facts:
        listed = ", ".join(f"{fact.id} ({fact.status})" for fact in facts)
        lines.append(f"Facts:    {listed}")
    pending = store.learning(LEARNING_STEPS, task_id=task_id)
    if pending:
        step = pending[-1].step
        waits = "the verifier to check its facts" if step == "confirm" else "the librarian"
        lines.append(f"Learning: waiting for {waits}")
    return lines


# --- the knowledge base (SPEC.md 6.9) -------------------------------------------------------


def cmd_facts(args: argparse.Namespace) -> int:
    with Store.open(resolve_workspace(args.workspace)) as store:
        try:
            if args.facts_command == "list":
                return _facts_list(store, args.status, args.project)
            if args.facts_command == "show":
                return _facts_show(store, args.fact_id)
            if args.facts_command == "confirm":
                fact = knowledge.confirm(store, args.fact_id)
                print(f"Confirmed {fact.id}. Lookups for {_scope_text(fact)} use it from now on.")
                return 0
            fact = knowledge.retire(store, args.fact_id)
            print(f"Retired {fact.id}. It's kept for the record, and never used again.")
            return 0
        except FactNotFound as exc:
            raise CommandError(f"no fact {exc}") from exc
        except FactError as exc:
            raise CommandError(str(exc)) from exc


def _facts_list(store: Store, status: str | None, project: str | None) -> int:
    facts, problems = all_facts(store)
    if status:
        facts = [fact for fact in facts if fact.status == status]
    else:
        facts = [fact for fact in facts if fact.status != RETIRED]
    if project:
        facts = [fact for fact in facts if fact.scope in (project, SCOPE_ALL)]
    if not facts:
        print("No facts yet." if not status and not project else "No facts match.")
    else:
        hidden = False
        table = [("ID", "STATUS", "SCOPE", "FROM", "TAGS", "FACT")]
        for fact in facts:
            mark = ""
            if fact.status == DRAFT and hidden_because(store, fact):
                mark, hidden = "*", True
            tags = ",".join(fact.tags) or "-"
            table.append(
                (fact.id, fact.status + mark, fact.scope, fact.source_task, tags, fact.summary)
            )
        widths = [max(len(line[i]) for line in table) for i in range(5)]
        for line in table:
            cells = [cell.ljust(width) for cell, width in zip(line[:5], widths, strict=True)]
            print(printable("  ".join([*cells, line[5]])))
        if hidden:
            print()
            print("* From a task with an untrusted source: lookups skip it until you confirm it.")
    for problem in problems:
        print(f"Can't read {problem}", file=sys.stderr)
    return 0


def _facts_show(store: Store, fact_id: str) -> int:
    fact = knowledge.read_fact(store, fact_id)
    trust = knowledge.source_trust(store, fact)
    print(f"{fact.id}  {fact.status}")
    print(f"Scope:     {_scope_text(fact)}")
    print(f"Tags:      {', '.join(fact.tags) or '-'}")
    print(f"From:      {fact.source_task} ({trust or 'task not found'})")
    updated = f"    Updated: {fact.updated}" if fact.updated else ""
    print(f"Created:   {fact.created}{updated}")
    by = {"verifier": "by the verifier", "owner": "by you"}.get(fact.confirmed_by, "")
    print(f"Confirmed: {by or 'not yet'}")
    hidden = hidden_because(store, fact)
    print(f"Used:      {'no: ' + hidden if hidden else 'yes, by lookups for ' + _scope_text(fact)}")
    print(f"File:      {knowledge.fact_path(store, fact.id)}")
    print()
    print(printable(fact.text))
    if fact.evidence:
        print()
        print(printable(f"Evidence: {fact.evidence}"))
    return 0


def _scope_text(fact: knowledge.Fact) -> str:
    return "every project" if fact.scope == SCOPE_ALL else f"project {fact.scope}"


# --- parser -------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    # --workspace works before or after the command name.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--workspace",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="workspace folder (default: $AI_TASKYARD_HOME, else ~/ai-taskyard-home)",
    )

    parser = argparse.ArgumentParser(prog="ai-taskyard", description=DESCRIPTION, parents=[common])
    parser.add_argument("--version", action="version", version=f"ai-taskyard {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    def command(name: str, handler: Callable[[argparse.Namespace], int], help_text: str):
        sub = commands.add_parser(name, help=help_text, description=help_text, parents=[common])
        sub.set_defaults(handler=handler)
        return sub

    command("init", cmd_init, "create the workspace and an example config")
    command("doctor", cmd_doctor, "check config, git, projects, runners and intake sources")
    command("status", cmd_status, "one screen: what needs you, what's running, today's usage")

    add = command("add", cmd_add, "add a task")
    add.add_argument("title", help="what the task is, in a few words")
    add.add_argument("--project", required=True, help="a project listed in config.toml")
    add.add_argument("--file", help="a file with the details (.txt or .md)")
    add.add_argument("--risk", choices=RISK_LEVELS, help="low, normal or high")

    list_ = command("list", cmd_list, "list tasks")
    list_.add_argument("--state", choices=STATES, help="only tasks in this state")

    show = command("show", cmd_show, "show a task, its files and its history")
    show.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")

    controls = {}
    for name, help_text in (
        ("approve", "approve a task waiting for your OK; it joins the queue"),
        ("reject", "reject a task waiting for your OK; it's cancelled"),
        ("retry", "put a task that needs you, or has failed, back in the queue"),
        ("cancel", "cancel a task that isn't finished"),
        ("stop", "stop a task that is under way; it waits for you, worktree kept"),
        ("fail", "give up on a task that needs you; it's kept as failed, worktree kept"),
    ):
        controls[name] = command(name, cmd_task_control, help_text)
        controls[name].add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")
    controls["fail"].add_argument(
        "--reason", help="why you're giving up, for its history and the daily log"
    )

    signoff = command("signoff", cmd_signoff, "sign off a high-risk task that passed its checks")
    signoff.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")
    send_back = command("send-back", cmd_send_back, "send a high-risk task back to the worker")
    send_back.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")
    send_back.add_argument("--notes", required=True, help="what the worker should change")

    answer = command(
        "answer", cmd_answer, "answer a task's open question; it goes back in the queue"
    )
    answer.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")
    given = answer.add_mutually_exclusive_group(required=True)
    given.add_argument("--text", help="your answer")
    given.add_argument("--file", help="a text file with your answer")

    clean = command("cleanup", cmd_cleanup, "remove a task's worktree and branch")
    clean.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")

    facts = command("facts", cmd_facts, "the knowledge base: list, show, confirm or retire facts")
    facts_commands = facts.add_subparsers(dest="facts_command", metavar="ACTION", required=True)

    def fact_command(name: str, help_text: str):
        return facts_commands.add_parser(
            name, help=help_text, description=help_text, parents=[common]
        )

    facts_list = fact_command("list", "list facts (retired ones only with --status retired)")
    facts_list.add_argument("--status", choices=FACT_STATUSES, help="only facts with this status")
    facts_list.add_argument("--project", help="only facts a task in this project can use")
    for name, help_text in (
        ("show", "show a fact, where it came from and whether lookups use it"),
        ("confirm", "confirm a fact: lookups use it, marked as checked"),
        ("retire", "retire a fact: kept for the record, never used again"),
    ):
        fact_command(name, help_text).add_argument(
            "fact_id", metavar="FACT", help="fact ID, e.g. F-0007"
        )

    run = command("run", cmd_run, "run tasks: intake, preflight, workers, checks (Ctrl-C stops)")
    run.add_argument(
        "--once", action="store_true", help="stop when nothing more can happen without new input"
    )

    log = command("log", cmd_log, "print a daily log (today's so far, by default)")
    log.add_argument(
        "date", nargs="?", metavar="DATE", help="YYYY-MM-DD, today or yesterday (default today)"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # never crash on characters the console lacks
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "workspace"):
        args.workspace = None
    if args.command is None:
        parser.print_help()
        return 0
    try:
        return args.handler(args)
    except (CommandError, ConfigError, WorkspaceError, InvalidMove, AddError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except TaskNotFound as exc:
        print(f"error: no task {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
