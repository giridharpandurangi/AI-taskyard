"""Running programs: start them in their own process group, read their output in the
background, and stop them together with anything they started."""

from __future__ import annotations

import codecs
import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

MAX_KEPT_OUTPUT = 200_000  # characters; the end of the output is kept, where results usually are

# The mailbox login is for AI Taskyard alone (SPEC.md 6.12): no program it starts gets it, not
# the project's commands, the AI tools or git. These are the default names; the email settings
# can name others, which config.py adds.
_HIDDEN = {"AI_TASKYARD_IMAP_USER", "AI_TASKYARD_IMAP_PASSWORD"}


def hide_from_children(*names: str) -> None:
    """Never pass these environment variables to a program AI Taskyard starts."""
    _HIDDEN.update(name.upper() for name in names)


def child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a program AI Taskyard starts: its own without the mailbox login,
    plus `extra`."""
    env = {name: value for name, value in os.environ.items() if name.upper() not in _HIDDEN}
    env.update(extra or {})
    return env


def new_process_group() -> dict:
    """Popen settings that put the program in its own group, so it can be stopped as a whole."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop a program and every program it started."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def start_reader(proc: subprocess.Popen, on_text: Callable[[str], None]) -> threading.Thread:
    """Read the program's output in the background, so it never blocks on a full pipe."""

    def read() -> None:
        assert proc.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = proc.stdout.read1(65536)
            text = decoder.decode(chunk, final=not chunk)
            if text:
                on_text(text)
            if not chunk:
                return

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread


@dataclass
class ShellOutcome:
    exit_code: int | None  # None if it never started or was stopped at the time limit
    output: str
    duration_s: float
    timed_out: bool = False
    start_error: str = ""  # why it couldn't start, if it couldn't
    stopped: bool = False  # stopped on request before it finished

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.stopped


def run_shell(
    command: str,
    cwd: Path,
    timeout_s: float,
    env: Mapping[str, str] | None = None,
    stop: threading.Event | None = None,
) -> ShellOutcome:
    """Run one of the project's own commands (like `make test`) through the system shell,
    with AI Taskyard's environment minus the mailbox login, plus `env`.

    Setting `stop` ends it early, with anything it started.
    """
    started = time.monotonic()
    chunks: list[str] = []
    size = 0
    lock = threading.Lock()

    def keep(text: str) -> None:
        nonlocal size
        with lock:
            chunks.append(text)
            size += len(text)
            while size > MAX_KEPT_OUTPUT and len(chunks) > 1:
                size -= len(chunks.pop(0))

    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=child_env(env),
            **new_process_group(),
        )
    except OSError as exc:
        return ShellOutcome(None, "", time.monotonic() - started, start_error=str(exc))

    reader = start_reader(proc, keep)
    deadline = started + timeout_s
    timed_out = stopped = False
    while True:
        remaining = max(deadline - time.monotonic(), 0)
        try:
            proc.wait(timeout=min(remaining, 0.2) if stop is not None else remaining)
            break
        except subprocess.TimeoutExpired:
            if stop is not None and stop.is_set():
                stopped = True
            elif time.monotonic() >= deadline:
                timed_out = True
            else:
                continue
            kill_tree(proc)
            break
    reader.join(timeout=10)
    with lock:
        output = "".join(chunks)
    return ShellOutcome(
        exit_code=None if timed_out or stopped else proc.returncode,
        output=output,
        duration_s=time.monotonic() - started,
        timed_out=timed_out,
        stopped=stopped,
    )
