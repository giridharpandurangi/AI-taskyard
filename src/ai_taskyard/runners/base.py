"""The runner interface: every AI call goes through a runner (SPEC.md 6.11)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

ROLES = ("orchestrator", "worker", "worker_fallback", "verifier", "librarian", "splitter")
REQUIRED_ROLES = ("orchestrator", "worker", "verifier", "librarian", "splitter")


class FailureKind:
    """Why a run failed. Mechanical failures are handled by code (SPEC.md 6.7)."""

    CRASH = "crash"  # the tool exited with an error
    TIMEOUT = "timeout"  # it ran longer than allowed and was stopped
    STARTUP = "startup"  # it stopped at a sign-in, trust or permission prompt
    RATE_LIMIT = "rate_limit"  # the provider said "too many requests"
    AUTH = "auth"  # login missing or expired
    MISSING = "missing"  # the tool isn't installed
    STOPPED = "stopped"  # AI Taskyard stopped it on purpose
    STALLED = "stalled"  # no output and no file change for too long; the watcher stopped it
    INTERRUPTED = "interrupted"  # AI Taskyard itself stopped (crash, reboot) during the run
    # Not a failure: the worker stopped to ask questions. Recorded so the run isn't counted
    # as one of its attempts (SPEC.md 6.5).
    QUESTIONS = "questions"


@dataclass
class CheckResult:
    """Is the runner's tool installed and does it respond? Used by doctor and preflight."""

    ok: bool
    message: str  # the version on success, otherwise what's wrong


@dataclass
class RunRequest:
    role: str  # orchestrator | worker | verifier | librarian | splitter
    prompt: str
    workdir: Path  # where the tool may work
    timeout_s: int


@dataclass
class RunResult:
    exit_code: int | None  # None if the tool never started
    output: str
    duration_s: float
    failure_kind: str | None  # None when the run succeeded; otherwise a FailureKind
    cost: float | None = None  # only if the tool reports it

    @property
    def ok(self) -> bool:
        return self.failure_kind is None


class RunHandle(Protocol):
    def is_running(self) -> bool: ...

    def last_activity(self) -> datetime:
        """When the tool last printed anything (or started). Used by the watcher."""
        ...

    def output_so_far(self) -> str: ...

    def stop(self) -> None: ...

    def result(self) -> RunResult:
        """Wait for the run to end and return what happened."""
        ...


class Runner(Protocol):
    name: str

    def identity(self) -> str:
        """What tool and model this runner uses, to spot two roles sharing one model."""
        ...

    def check(self) -> CheckResult: ...

    def start(self, request: RunRequest) -> RunHandle: ...

    def startup_block(self, output: str) -> str | None:
        """The sign-in, trust or permission prompt in `output`, if it shows one. Used by the
        watcher's startup check while a run has gone quiet in its first minutes."""
        ...


TOOL_MESSAGE_LINES = 30


def last_lines(text: str, count: int = TOOL_MESSAGE_LINES) -> str:
    """The end of a tool's output, where it prints its own errors and prompts. The same words
    earlier on (a failing test's "401 Unauthorized", say) are about the work, not the tool."""
    return "\n".join(text.rstrip().rsplit("\n", count)[-count:])


def find_pattern(patterns: list[str], text: str) -> str | None:
    """The text matched by the first of `patterns` (regular expressions, any case) found."""
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(0)
    return None


def run_and_wait(runner: Runner, request: RunRequest) -> RunResult:
    """Start a run and wait for it to finish."""
    return runner.start(request).result()


def wait_until_done(handle: RunHandle, poll_s: float = 0.05, limit_s: float | None = None) -> bool:
    """Wait until a run ends. Returns False if `limit_s` passed first."""
    deadline = None if limit_s is None else time.monotonic() + limit_s
    while handle.is_running():
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)
    return True
