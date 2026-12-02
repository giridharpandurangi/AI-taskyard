"""A stand-in for a command-line AI tool, used by the command runner tests. No AI, no network.

python agent_stub.py [--version] [--read-stdin] [--read-file] [--say TEXT]... [--write NAME=TEXT]
                     [--child SECONDS] [--sleep SECONDS] [--exit CODE] [PROMPT_OR_FILE...]
"""

import argparse
import subprocess
import sys
import time
from pathlib import Path


def say(text: str) -> None:
    print(text, flush=True)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # real agent tools print UTF-8
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--read-stdin", action="store_true")
    parser.add_argument("--read-file", action="store_true")
    parser.add_argument("--say", action="append", default=[])
    parser.add_argument("--write", action="append", default=[])
    parser.add_argument("--child", type=float, default=0.0)
    parser.add_argument("--sleep", type=float, default=0.0)
    parser.add_argument("--exit", type=int, default=0)
    parser.add_argument("rest", nargs="*")
    args = parser.parse_args()

    if args.version:
        say("agent-stub 1.2.3")
        return 0
    if args.read_stdin:
        say("stdin: " + sys.stdin.buffer.read().decode("utf-8"))
    if args.read_file:
        say("file: " + Path(args.rest[-1]).read_text(encoding="utf-8"))
    elif args.rest:
        say("arg: " + " | ".join(args.rest))
    for text in args.say:
        say(text)
    for item in args.write:
        name, _, content = item.partition("=")
        Path(name).write_text(content, encoding="utf-8")
    if args.child:
        # A program started by the tool that shares its output, like a real agent's helpers.
        subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({args.child})"])
    if args.sleep:
        time.sleep(args.sleep)
    return args.exit


if __name__ == "__main__":
    sys.exit(main())
