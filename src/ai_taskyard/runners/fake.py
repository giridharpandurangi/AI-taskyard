"""The fake runner: scripted answers, no AI and no network. Used for tests and dry runs.

Each call to `start()` uses the next scripted reply. A reply can print output, write files into
the working folder (as if the tool had edited them), take time, hang until stopped, stay
silent, or fail in any of the ways a real tool can.

Time comes from a clock you can swap for a `FakeClock`, so tests about waiting, stalls and
timeouts run instantly.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ai_taskyard.runners.base import (
    CheckResult,
    FailureKind,
    RunRequest,
    RunResult,
    find_pattern,
)


@dataclass
class FakeReply:
    output: str = ""
    exit_code: int = 0
    failure_kind: str | None = None  # default: "crash" if exit_code isn't 0
    duration_s: float = 0.0  # how long the run takes
    hang: bool = False  # never finishes on its own: runs until stopped or timed out
    silent: bool = False  # prints nothing while running (looks stalled)
    quiet_after_s: float | None = None  # stops showing activity after this long (stalls)
    files: dict[str, str] = field(default_factory=dict)  # written into the workdir at start
    cost: float | None = None
    # Called with the request at start, after `files` are written: for tests that need the
    # "tool" to do more, like committing its work or writing a verdict.
    action: Callable[[RunRequest], None] | None = None


class FakeClock:
    """A clock that only moves when told to. `sleep()` moves it forward instantly."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.001)

    advance = sleep


class FakeRunner:
    def __init__(
        self,
        name: str = "fake",
        replies: Iterable[FakeReply | str] = (),
        *,
        default: FakeReply | str | None = None,
        check_result: CheckResult | None = None,
        identity: str | None = None,
        startup_patterns: Iterable[str] = (),
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.name = name
        self.startup_patterns = list(startup_patterns)
        self.replies: deque[FakeReply] = deque(_reply(r) for r in replies)
        self.default = _reply(default) if default is not None else None
        self.check_result = check_result or CheckResult(ok=True, message="fake runner")
        self._identity = identity
        self.clock = clock
        self.sleep = sleep
        self.requests: list[RunRequest] = []  # every request, for tests to inspect
        self.checks = 0

    def identity(self) -> str:
        return self._identity or f"fake:{self.name}"

    def check(self) -> CheckResult:
        self.checks += 1
        return self.check_result

    def startup_block(self, output: str) -> str | None:
        return find_pattern(self.startup_patterns, output)

    def start(self, request: RunRequest) -> FakeHandle:
        self.requests.append(request)
        if self.replies:
            reply = self.replies.popleft()
        elif self.default is not None:
            reply = self.default
        else:
            raise RuntimeError(f"fake runner {self.name!r} has no scripted reply left")
        for relative, content in reply.files.items():
            path = request.workdir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        if reply.action is not None:
            reply.action(request)
        return FakeHandle(reply, request, self.clock, self.sleep)


class FakeHandle:
    def __init__(
        self,
        reply: FakeReply,
        request: RunRequest,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ):
        self.reply = reply
        self.request = request
        self._clock = clock
        self._sleep = sleep
        self._started = clock()
        self._wall_start = datetime.now().astimezone()
        self._ended_at: float | None = None
        self._end_kind: str | None = None  # "stopped" | "timeout" | "done"

    def _elapsed(self) -> float:
        end = self._ended_at if self._ended_at is not None else self._clock()
        return end - self._started

    def _update(self) -> None:
        if self._ended_at is not None:
            return
        elapsed = self._clock() - self._started
        timeout = self.request.timeout_s
        finishes_at = None if self.reply.hang else self.reply.duration_s
        if finishes_at is not None and elapsed >= finishes_at and finishes_at <= timeout:
            self._ended_at, self._end_kind = self._started + finishes_at, "done"
        elif elapsed >= timeout:
            self._ended_at, self._end_kind = self._started + timeout, "timeout"

    def is_running(self) -> bool:
        self._update()
        return self._ended_at is None

    def last_activity(self) -> datetime:
        self._update()
        active_for = 0.0 if self.reply.silent else self._elapsed()
        if self.reply.quiet_after_s is not None:
            active_for = min(active_for, self.reply.quiet_after_s)
        return self._wall_start + timedelta(seconds=active_for)

    def output_so_far(self) -> str:
        return "" if self.reply.silent and self.is_running() else self.reply.output

    def stop(self) -> None:
        self._update()
        if self._ended_at is None:
            self._ended_at, self._end_kind = self._clock(), "stopped"

    def result(self) -> RunResult:
        while self.is_running():
            self._sleep(0.01)
        duration = self._elapsed()
        if self._end_kind == "stopped":
            return RunResult(None, self.reply.output, duration, FailureKind.STOPPED)
        if self._end_kind == "timeout":
            return RunResult(None, self.reply.output, duration, FailureKind.TIMEOUT)
        kind = self.reply.failure_kind
        if kind is None and self.reply.exit_code != 0:
            kind = FailureKind.CRASH
        return RunResult(self.reply.exit_code, self.reply.output, duration, kind, self.reply.cost)


def _reply(value: FakeReply | str) -> FakeReply:
    return FakeReply(output=value) if isinstance(value, str) else value
