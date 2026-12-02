import pytest

from ai_taskyard.failures import (
    NEEDS_YOU,
    PAUSE_RUNNER,
    RETRY,
    Streak,
    after_failure,
    succeeded,
)
from ai_taskyard.runners.base import FailureKind
from ai_taskyard.runners.command import CommandRunner, CommandSpec, classify_exit
from ai_taskyard.runners.fake import FakeRunner


def test_a_crash_is_retried_once_after_a_short_wait():
    streak = Streak()
    first = after_failure(FailureKind.CRASH, streak, now=0)
    assert (first.action, first.wait_s) == (RETRY, 60)
    assert first.why == "failed; trying again in 1 min"
    second = after_failure(FailureKind.TIMEOUT, streak, now=100)
    assert second.action == NEEDS_YOU
    assert second.why == "ran out of time twice in a row"


def test_a_success_ends_the_streak():
    streak = Streak()
    after_failure(FailureKind.CRASH, streak, now=0)
    succeeded(streak)
    assert after_failure(FailureKind.CRASH, streak, now=200).action == RETRY


def test_rate_limits_back_off_for_up_to_30_minutes():
    streak = Streak()
    waits, now = [], 0.0
    while True:
        decision = after_failure(FailureKind.RATE_LIMIT, streak, now)
        if decision.action != RETRY:
            break
        waits.append(decision.wait_s)
        now += decision.wait_s
    assert waits == [60, 120, 240, 480, 480, 420]  # doubling, at most 8 min, 30 min in all
    assert decision.action == NEEDS_YOU
    assert decision.why == "is still rate limited after 30 minutes of tries"


def test_a_crash_between_rate_limits_starts_the_rate_limit_clock_again():
    streak = Streak()
    after_failure(FailureKind.RATE_LIMIT, streak, now=0)
    after_failure(FailureKind.CRASH, streak, now=60)
    assert after_failure(FailureKind.RATE_LIMIT, streak, now=2000).wait_s == 60


@pytest.mark.parametrize("kind", [FailureKind.STARTUP, FailureKind.AUTH, FailureKind.MISSING])
def test_problems_only_you_can_fix_pause_the_runner(kind):
    decision = after_failure(kind, Streak(), now=0)
    assert decision.action == PAUSE_RUNNER
    assert decision.why


def test_anything_else_needs_you():
    assert after_failure(FailureKind.STALLED, Streak(), now=0).action == NEEDS_YOU


# Messages real tools print when they can't work without you (seen in the M4 check).
@pytest.mark.parametrize(
    "output",
    [
        "Please set an Auth method in your settings.json or specify one of the following "
        "environment variables before running: GEMINI_API_KEY",
        "ERROR: unexpected status 401 Unauthorized: Missing bearer or basic authentication",
        "You must log in first. Run `tool login`.",
        "Error: API key is missing",
        "Your login has expired",
    ],
)
def test_sign_in_problems_are_recognised(output):
    spec = CommandSpec(name="tool", command=["tool"])
    assert classify_exit(spec, 41, output) == FailureKind.AUTH


def test_startup_block_uses_the_runners_patterns():
    spec = CommandSpec(name="t", command=["t"], startup_block_patterns=["trust this folder"])
    assert CommandRunner(spec).startup_block("Do you TRUST this folder? [y/N]") == (
        "TRUST this folder"
    )
    assert CommandRunner(spec).startup_block("Reading files...") is None
    assert CommandRunner(CommandSpec(name="t", command=["t"])).startup_block("sign in") is None
    fake = FakeRunner("f", startup_patterns=["sign in"])
    assert fake.startup_block("Please sign in to continue") == "sign in"
