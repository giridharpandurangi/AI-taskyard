"""Command-line entry point: `ai-taskyard` (SPEC.md 6.13)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from ai_taskyard import __version__
from ai_taskyard.config import (
    ConfigError,
    load_config,
    resolve_workspace,
    write_example_config,
)
from ai_taskyard.intake.cli_input import AddError, add_from_cli
from ai_taskyard.models import RISK_LEVELS
from ai_taskyard.store import InvalidMove, Store, TaskNotFound, WorkspaceError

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
    return 0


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

    add = command("add", cmd_add, "add a task")
    add.add_argument("title", help="what the task is, in a few words")
    add.add_argument("--project", required=True, help="a project listed in config.toml")
    add.add_argument("--file", help="a file with the details (.txt or .md)")
    add.add_argument("--risk", choices=RISK_LEVELS, help="low, normal or high")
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
