from datetime import timedelta

import pytest

from ai_taskyard.runners.base import (
    CheckResult,
    FailureKind,
    RunRequest,
    run_and_wait,
    wait_until_done,
)
from ai_taskyard.runners.fake import FakeClock, FakeReply, FakeRunner


@pytest.fixture
def clock():
    return FakeClock()


def request(tmp_path, timeout_s=60, role="worker", prompt="do it"):
    return RunRequest(role=role, prompt=prompt, workdir=tmp_path, timeout_s=timeout_s)


def fake(clock, *replies, **kwargs):
    return FakeRunner("fake", replies, clock=clock, sleep=clock.sleep, **kwargs)


def test_scripted_replies_in_order(tmp_path, clock):
    runner = fake(clock, "first", FakeReply(output="second", cost=0.25))
    one = run_and_wait(runner, request(tmp_path, prompt="a"))
    two = run_and_wait(runner, request(tmp_path, prompt="b"))
    assert (one.output, one.ok, one.exit_code) == ("first", True, 0)
    assert (two.output, two.cost) == ("second", 0.25)
    assert [r.prompt for r in runner.requests] == ["a", "b"]


def test_runs_out_of_replies(tmp_path, clock):
    runner = fake(clock)
    with pytest.raises(RuntimeError, match="no scripted reply"):
        runner.start(request(tmp_path))


def test_default_reply_repeats(tmp_path, clock):
    runner = fake(clock, default="same")
    assert [run_and_wait(runner, request(tmp_path)).output for _ in range(3)] == ["same"] * 3


def test_writes_files_into_workdir(tmp_path, clock):
    runner = fake(
        clock, FakeReply(files={"src/app.py": "print('hi')\n", ".task/report.md": "done"})
    )
    run_and_wait(runner, request(tmp_path))
    assert (tmp_path / "src" / "app.py").read_text() == "print('hi')\n"
    assert (tmp_path / ".task" / "report.md").read_text() == "done"


@pytest.mark.parametrize(
    "reply, kind",
    [
        (FakeReply(exit_code=1), FailureKind.CRASH),
        (FakeReply(exit_code=1, failure_kind=FailureKind.RATE_LIMIT), FailureKind.RATE_LIMIT),
        (FakeReply(exit_code=0, failure_kind=FailureKind.AUTH), FailureKind.AUTH),
    ],
)
def test_failures(tmp_path, clock, reply, kind):
    result = run_and_wait(fake(clock, reply), request(tmp_path))
    assert result.failure_kind == kind
    assert not result.ok


def test_duration_uses_the_clock(tmp_path, clock):
    handle = fake(clock, FakeReply(duration_s=30)).start(request(tmp_path))
    assert handle.is_running()
    clock.advance(29)
    assert handle.is_running()
    clock.advance(1)
    assert not handle.is_running()
    assert handle.result().duration_s == 30


def test_timeout(tmp_path, clock):
    handle = fake(clock, FakeReply(duration_s=500)).start(request(tmp_path, timeout_s=60))
    result = handle.result()  # FakeClock.sleep moves time forward
    assert result.failure_kind == FailureKind.TIMEOUT
    assert result.duration_s == 60


def test_hang_until_stopped(tmp_path, clock):
    handle = fake(clock, FakeReply(hang=True)).start(request(tmp_path, timeout_s=3600))
    clock.advance(120)
    assert handle.is_running()
    handle.stop()
    assert not handle.is_running()
    result = handle.result()
    assert result.failure_kind == FailureKind.STOPPED
    assert result.duration_s == 120


def test_silent_run_looks_stalled(tmp_path, clock):
    reply = FakeReply(hang=True, silent=True, output="x")
    handle = fake(clock, reply).start(request(tmp_path, timeout_s=3600))
    start = handle.last_activity()
    clock.advance(600)
    assert handle.last_activity() == start
    assert handle.output_so_far() == ""


def test_active_run_keeps_activity_fresh(tmp_path, clock):
    reply = FakeReply(hang=True, output="working")
    handle = fake(clock, reply).start(request(tmp_path, timeout_s=3600))
    start = handle.last_activity()
    clock.advance(600)
    assert handle.last_activity() - start == timedelta(seconds=600)
    assert handle.output_so_far() == "working"


def test_wait_until_done_with_limit(tmp_path, clock):
    handle = fake(clock, FakeReply(hang=True)).start(request(tmp_path))
    assert wait_until_done(handle, limit_s=0.05) is False
    handle.stop()
    assert wait_until_done(handle) is True


def test_check_and_identity(clock):
    runner = fake(clock, check_result=CheckResult(False, "not installed"))
    assert runner.check() == CheckResult(False, "not installed")
    assert runner.checks == 1
    assert runner.identity() == "fake:fake"
    assert FakeRunner("x", identity="tool-a model-b").identity() == "tool-a model-b"


def test_real_clock_by_default(tmp_path):
    runner = FakeRunner(replies=[FakeReply(duration_s=0.05, output="ok")])
    result = run_and_wait(runner, request(tmp_path))
    assert result.output == "ok"
    assert result.duration_s >= 0.049
