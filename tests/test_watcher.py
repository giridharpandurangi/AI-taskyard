"""The watcher on its own, with fake runs and a clock that moves only when told to."""

import os

from ai_taskyard.runners.base import FailureKind, RunRequest
from ai_taskyard.runners.fake import FakeClock, FakeReply, FakeRunner
from ai_taskyard.watcher import PROMPT_QUIET_S, STALL_AFTER_S, WATCH_EVERY_S, Watch, latest_change

STARTUP_S = 120


def watch(tmp_path, reply: FakeReply, patterns=("sign in", "trust this folder")):
    clock = FakeClock()
    runner = FakeRunner("tool", [reply], startup_patterns=patterns, clock=clock, sleep=clock.sleep)
    handle = runner.start(RunRequest("worker", "do it", tmp_path, timeout_s=3600))
    w = Watch(handle, runner, tmp_path, started=clock(), startup_s=STARTUP_S)
    return w, clock, handle


def run_for(w: Watch, clock: FakeClock, seconds: float, step: float = 10):
    """Check every `step` seconds until an alarm or `seconds` have passed."""
    end = clock() + seconds
    while clock() < end:
        clock.advance(step)
        alarm = w.check(clock())
        if alarm:
            return alarm
    return None


def touch(path, mtime: float) -> None:
    path.write_text("x", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def test_a_run_stuck_at_a_sign_in_prompt_is_caught(tmp_path):
    reply = FakeReply(output="Welcome!\nPlease sign in to continue.", hang=True, quiet_after_s=0)
    w, clock, _ = watch(tmp_path, reply)
    alarm = run_for(w, clock, STARTUP_S)
    assert alarm is not None
    assert alarm.kind == FailureKind.STARTUP
    assert alarm.detail == 'showed "sign in" and has waited there since'
    assert clock() - w.started >= PROMPT_QUIET_S


def test_a_prompt_word_in_busy_output_is_not_an_alarm(tmp_path):
    # It mentions signing in, but it keeps printing: it isn't waiting for anyone.
    reply = FakeReply(output="Checking the sign in page code...", hang=True)
    w, clock, _ = watch(tmp_path, reply)
    assert run_for(w, clock, STARTUP_S + 3 * WATCH_EVERY_S) is None


def test_a_run_that_does_nothing_at_startup_is_caught(tmp_path):
    w, clock, _ = watch(tmp_path, FakeReply(silent=True, hang=True))
    alarm = run_for(w, clock, STARTUP_S + 10)
    assert alarm is not None
    assert alarm.kind == FailureKind.STARTUP
    assert alarm.detail == "printed nothing and changed no file in its first 120 seconds"


def test_a_silent_run_that_changes_files_has_started(tmp_path):
    w, clock, _ = watch(tmp_path, FakeReply(silent=True, hang=True))
    run_for(w, clock, 60)
    touch(tmp_path / "work.txt", w._files_stamp + 5)
    assert run_for(w, clock, STARTUP_S) is None


def test_no_output_and_no_file_change_for_10_minutes_is_a_stall(tmp_path):
    w, clock, _ = watch(tmp_path, FakeReply(output="thinking", hang=True, quiet_after_s=300))
    alarm = run_for(w, clock, 300 + STALL_AFTER_S + WATCH_EVERY_S, step=30)
    assert alarm is not None
    assert alarm.kind == FailureKind.STALLED
    assert alarm.detail == "stalled: no output and no file change for 10 minutes"
    assert clock() - (w.started + 300) >= STALL_AFTER_S


def test_file_changes_keep_a_quiet_run_alive(tmp_path):
    w, clock, _ = watch(tmp_path, FakeReply(output="thinking", hang=True, quiet_after_s=0))
    stamp = w._files_stamp
    for _ in range(8):  # quiet output, but it writes a file every 4 minutes
        assert run_for(w, clock, 240, step=30) is None
        stamp += 5
        touch(tmp_path / "progress.md", stamp)


def test_git_internals_dont_count_as_file_changes(tmp_path):
    (tmp_path / ".git").mkdir()
    touch(tmp_path / "a.txt", 1_000_000)
    touch(tmp_path / ".git" / "index", 2_000_000)
    assert latest_change(tmp_path) == 1_000_000
    assert latest_change(tmp_path, newer_than=999_999) == 1_000_000
