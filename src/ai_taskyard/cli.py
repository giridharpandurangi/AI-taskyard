"""Command-line entry point: `ai-taskyard` (SPEC.md 6.13)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ai_taskyard import __version__
from ai_taskyard.config import (
    Config,
    ConfigError,
    load_config,
    resolve_workspace,
    write_example_config,
)
from ai_taskyard.doctor import FAIL, OK, WARN, count, run_doctor
from ai_taskyard.intake.cli_input import AddError, add_from_cli
from ai_taskyard.loop import IntakeReport, RunReport, run_once
from ai_taskyard.models import FINAL_STATES, RISK_LEVELS, STATES
from ai_taskyard.store import InvalidMove, Store, TaskNotFound, TaskRow, WorkspaceError
from ai_taskyard.taskwork import cleanup
from ai_taskyard.worktrees import WorktreeError

DESCRIPTION = "Run AI coding agents on tasks, and check every result before it counts as done."


class CommandError(Exception):
    """A problem to report to the user, without a traceback."""


# --- commands -----------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    workspace = resolve_workspace(args.workspace)
    existed = Store.db_path(workspace).exists()
    Store.create(workspace).close()
    wrote_config = write_example_config(workspace)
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
    if not args.once:
        raise CommandError(
            "the full run loop comes in milestone M4. For now, check the inbox once with "
            "`ai-taskyard run --once`."
        )
    workspace = resolve_workspace(args.workspace)
    with Store.open(workspace) as store:
        config = load_config(workspace)
        report = run_once(store, config)
        _print_intake(store, report.intake)
        _print_preflight(report)
    return 0


def _print_intake(store: Store, intake: IntakeReport) -> None:
    if not intake.folder_enabled:
        print("Folder inbox is switched off in config.toml ([intake.folder] enabled).")
        return
    if not intake.tasks:
        print(f"Folder inbox: nothing new in {store.inbox_dir}")
        return
    print(f"Folder inbox: {_plural(len(intake.tasks), 'new task')}")
    for task in intake.tasks:
        print(f"  {task.id}  {intake.states[task.id]:<17}  {task.title}")
        if task.id in intake.waiting_because:
            print(f"           {intake.waiting_because[task.id]}")


def _print_preflight(report: RunReport) -> None:
    print()
    for task_id in report.interrupted:
        print(f"{task_id}: its last preflight was interrupted, so it went back to the queue.")
    if not report.preflight:
        if report.still_queued and not report.free_slots:
            print(
                f"Preflight: no free worker slots, {_plural(report.still_queued, 'task')} queued."
            )
        else:
            print("Preflight: no queued tasks.")
        return
    print(f"Preflight: {_plural(len(report.preflight), 'task')} checked")
    for result in report.preflight:
        print(f"  {result.task_id}  {result.next_state:<17}  {result.reason}")
    if any(result.next_state != "planning" for result in report.preflight):
        print("  Details are in each task's preflight.md (ai-taskyard show T-xxxx).")
        print("  Once you've fixed a problem: ai-taskyard retry T-xxxx")
    if report.still_queued:
        print(f"  {_plural(report.still_queued, 'task')} still queued.")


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
}


def cmd_task_control(args: argparse.Namespace) -> int:
    control = TASK_CONTROLS[args.command]
    workspace = resolve_workspace(args.workspace)
    with Store.open(workspace) as store:
        row = store.get_task(args.task_id)
        if row.state not in control.from_states:
            raise CommandError(
                f"{row.id} is {row.state}; `{args.command}` only works on {control.works_on}"
            )
        if control.to_state == "queued":
            _check_can_run(row, load_config(workspace))
        store.set_state(row.id, control.to_state, control.message)
    print(control.done.format(id=row.id))
    return 0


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
TASK_DETAIL_FILES = ("preflight.md", "plan.md", "progress.md", "questions.md", "report.md")


def cmd_show(args: argparse.Namespace) -> int:
    with Store.open(resolve_workspace(args.workspace)) as store:
        row = store.get_task(args.task_id)
        events = store.events(row.id)
        folder = store.task_dir(row.id)

    print(f"{row.id}  {row.title}")
    print(f"State:    {row.state} (since {_when(row.updated)})")
    print(f"Project:  {row.project or '-'}")
    print(f"Risk:     {row.risk or 'not set yet'}    Priority: {row.priority}")
    print(f"Source:   {row.source} ({row.source_id}), {row.trust}")
    print(f"Folder:   {folder}")
    originals = sorted(p.name for p in (folder / "source").glob("*")) if folder.exists() else []
    if originals:
        print(f"Original: {', '.join(originals)}")

    for name in ("task.md", *TASK_DETAIL_FILES):
        path = folder / name
        if path.is_file():
            print()
            print(f"--- {name} ---")
            print(path.read_text(encoding="utf-8").rstrip())
    for path in sorted(folder.glob("verdict-*.json")):
        print()
        print(f"--- {path.name} ---")
        print(path.read_text(encoding="utf-8").rstrip())

    print()
    print("History:")
    for event in events:
        if event.kind == "state":
            what = f"{event.from_state} -> {event.to_state}"
        elif event.kind == "created":
            what = "created"
        else:
            what = "note"
        message = f"  {event.message}" if event.message else ""
        print(f"  {_when(event.at)}  {what}{message}")
    return 0


def _when(stamp: str) -> str:
    """2026-12-01T10:15:00+05:30 -> 2026-12-01 10:15:00"""
    return stamp[:19].replace("T", " ")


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

    add = command("add", cmd_add, "add a task")
    add.add_argument("title", help="what the task is, in a few words")
    add.add_argument("--project", required=True, help="a project listed in config.toml")
    add.add_argument("--file", help="a file with the details (.txt or .md)")
    add.add_argument("--risk", choices=RISK_LEVELS, help="low, normal or high")

    list_ = command("list", cmd_list, "list tasks")
    list_.add_argument("--state", choices=STATES, help="only tasks in this state")

    show = command("show", cmd_show, "show a task, its files and its history")
    show.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")

    for name, help_text in (
        ("approve", "approve a task waiting for your OK; it joins the queue"),
        ("reject", "reject a task waiting for your OK; it's cancelled"),
        ("retry", "put a task that needs you, or has failed, back in the queue"),
        ("cancel", "cancel a task that isn't finished"),
    ):
        control = command(name, cmd_task_control, help_text)
        control.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")

    clean = command("cleanup", cmd_cleanup, "remove a task's worktree and branch")
    clean.add_argument("task_id", metavar="TASK", help="task ID, e.g. T-0012")

    run = command("run", cmd_run, "one pass: check the inbox, then preflight queued tasks")
    run.add_argument("--once", action="store_true", help="check once and exit")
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


if __name__ == "__main__":
    sys.exit(main())
