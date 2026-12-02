"""Command-line entry point: `ai-taskyard`."""

from __future__ import annotations

import argparse
import sys

from ai_taskyard import __version__

DESCRIPTION = "Run AI coding agents on tasks, and check every result before it counts as done."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-taskyard", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"ai-taskyard {__version__}")
    parser.add_subparsers(dest="command", metavar="COMMAND")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
