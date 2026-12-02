"""The watcher (SPEC.md 6.5 and 6.6): plain code that keeps an eye on each running AI run.

- **Startup check.** Within `worker_startup_seconds` (2 minutes) of starting, a run must print
  something or change a file. A run that printed a sign-in, trust or permission prompt (the
  runner's `startup_block_patterns`) and then went quiet is stuck at it. Either way it's a
  mechanical failure: the runner is paused and you're asked.
- **Stalls.** After that, it looks every 2 minutes. No output and no file change in the
  working folder for 10 minutes means the run has stalled. It says so once per quiet spell;
  the run loop asks the orchestrator what to do about a stalled worker.
- **Check-ins.** Every 30 minutes of a worker's runtime, a check-in is due: the orchestrator
  reads its progress and decides whether it carries on (SPEC.md 6.6).
- **Runtime.** The runner itself stops a run at its time limit (`worker_run_minutes`).

Times are on the engine's clock, so tests can move time on without waiting.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

from ai_taskyard.runners.base import FailureKind, RunHandle, Runner

WATCH_EVERY_S = 120  # SPEC.md section 12
STALL_AFTER_S = 600
PROMPT_QUIET_S = 30  # how long a run must sit after printing a prompt to count as stuck at it
CHECKIN_EVERY_S = 30 * 60  # SPEC.md section 12
MAX_SCAN_ENTRIES = 200_000  # beyond this, a working folder counts as changed (never "stalled")


@dataclass
class Alarm:
    kind: str  # FailureKind.STARTUP or FailureKind.STALLED
    detail: str  # reads after "the worker" or "the verifier"


class Watch:
    """Watches one AI run. Call `check()` often; it does the slower file scans only when needed."""

    def __init__(
        self,
        handle: RunHandle,
        runner: Runner,
        workdir: Path,
        *,
        started: float,
        startup_s: float,
        checkin_every_s: float | None = None,
    ):
        self.handle = handle
        self.runner = runner
        self.workdir = workdir
        self.started = started
        self.startup_s = startup_s
        self.last_active = started
        self.seen_activity = False
        self._activity_stamp = handle.last_activity()
        self._files_stamp = latest_change(workdir)
        self._startup_over = False
        self._next_look = started + startup_s
        self._stall_told = False  # a stall has been reported; quiet until activity resumes
        self.checkin_every_s = checkin_every_s
        self._next_checkin = started + checkin_every_s if checkin_every_s else None

    def checkin_due(self, now: float) -> bool:
        """True once each time another `checkin_every_s` of runtime has passed."""
        if self._next_checkin is None or now < self._next_checkin:
            return False
        assert self.checkin_every_s
        while self._next_checkin <= now:
            self._next_checkin += self.checkin_every_s
        return True

    def runtime(self, now: float) -> float:
        return now - self.started

    def check(self, now: float) -> Alarm | None:
        stamp = self.handle.last_activity()
        if stamp != self._activity_stamp:
            self._activity_stamp = stamp
            self._active(now)
        if now < self.started + self.startup_s:
            return self._during_startup(now)
        if not self._startup_over:
            self._startup_over = True
            self._next_look = now + WATCH_EVERY_S
            if not self.seen_activity and not self._output() and not self._files_changed(now):
                seconds = round(self.startup_s)
                return Alarm(
                    FailureKind.STARTUP,
                    f"printed nothing and changed no file in its first {seconds} seconds",
                )
            return None
        if now < self._next_look:
            return None
        self._next_look = now + WATCH_EVERY_S
        if now - self.last_active >= WATCH_EVERY_S:  # quiet for a while: look at the files
            self._files_changed(now)
        if now - self.last_active >= STALL_AFTER_S and not self._stall_told:
            self._stall_told = True
            minutes = round(STALL_AFTER_S / 60)
            return Alarm(
                FailureKind.STALLED, f"stalled: no output and no file change for {minutes} minutes"
            )
        return None

    def _during_startup(self, now: float) -> Alarm | None:
        output = self._output()
        if output and not self.seen_activity:
            self._active(now)
        if not output or now - self.last_active < PROMPT_QUIET_S:
            return None
        prompt = self.runner.startup_block(output)
        if prompt and not self._files_changed(now):
            return Alarm(
                FailureKind.STARTUP, f'showed "{prompt.strip()}" and has waited there since'
            )
        return None

    def _output(self) -> str:
        return self.handle.output_so_far()

    def _active(self, now: float) -> None:
        self.last_active = now
        self.seen_activity = True
        self._stall_told = False

    def _files_changed(self, now: float) -> bool:
        latest = latest_change(self.workdir, newer_than=self._files_stamp)
        if latest > self._files_stamp:
            self._files_stamp = latest
            self._active(now)
            return True
        return False


def latest_change(folder: Path, newer_than: float | None = None) -> float:
    """The newest modification time of anything under `folder`, leaving out `.git`.

    With `newer_than`, it stops at the first newer one, so an active folder is quick to check.
    """
    latest = 0.0
    seen = 0
    pending = [folder]
    while pending:
        try:
            entries = os.scandir(pending.pop())
        except OSError:
            continue
        with entries:
            for entry in entries:
                if entry.name == ".git":
                    continue
                seen += 1
                if seen > MAX_SCAN_ENTRIES:
                    return max(latest, time.time())
                try:
                    latest = max(latest, entry.stat(follow_symlinks=False).st_mtime)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                except OSError:
                    continue
                if newer_than is not None and latest > newer_than:
                    return latest
    return latest
