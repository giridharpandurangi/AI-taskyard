"""Failure handling rules (SPEC.md 6.7): what plain code does when an AI run fails.

Mechanical failures are handled here, the same way every time and without AI:

    crash or timeout          retry once after a short wait
    rate limit                retry with backoff (1, 2, 4, 8 min...) for up to 30 minutes
    sign-in, trust or permission prompt; login missing or expired; tool missing
                              pause that runner for every task, and ask you
    still failing             ask you, with the error

Work failures (a check failed the work, the worker stalled) need a judgement call, so they
go to the orchestrator through the decision queue (decisions.py), except the two SPEC.md spells
out: a first failed evidence check and a first verifier fail go straight back to the worker.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ai_taskyard.runners.base import FailureKind

if TYPE_CHECKING:
    from ai_taskyard.config import Limits
    from ai_taskyard.store import Usage

RETRY_AFTER_CRASH_S = 60
RATE_LIMIT_WINDOW_S = 30 * 60
RATE_LIMIT_FIRST_WAIT_S = 60
RATE_LIMIT_LONGEST_WAIT_S = 8 * 60

RETRY = "retry"
PAUSE_RUNNER = "pause_runner"
NEEDS_YOU = "needs_you"

# Runs where the tool never got to work on the task.
NEVER_STARTED = (
    FailureKind.RATE_LIMIT,
    FailureKind.AUTH,
    FailureKind.STARTUP,
    FailureKind.MISSING,
)

# Runs that don't use up a worker attempt: the tool never got to work on the task, or the
# worker stopped to ask questions.
NOT_AN_ATTEMPT = (
    *NEVER_STARTED,
    FailureKind.QUESTIONS,  # it stopped to ask; the answer restarts it (SPEC.md 6.5)
)

# Only you can fix these: AI Taskyard never signs in or accepts prompts for you.
PAUSES_RUNNER = {
    FailureKind.STARTUP: "got stuck at a sign-in, trust or permission prompt, or did nothing",
    FailureKind.AUTH: "isn't signed in, or its login expired",
    FailureKind.MISSING: "isn't installed or can't be started",
}

# The checks whose first fail goes straight back to the worker (SPEC.md 6.7).
BACK_TO_WORKER_ON_FIRST_FAIL = ("evidence", "verifier")


@dataclass
class Decision:
    action: str  # RETRY | PAUSE_RUNNER | NEEDS_YOU
    wait_s: float = 0.0  # for RETRY: how long to wait first
    why: str = ""  # reads after "the worker" or "the verifier"


@dataclass
class Streak:
    """Failures in a row of one role's runs for one task. Kept in memory by the engine."""

    crashes: int = 0
    rate_limits: int = 0
    rate_limited_since: float | None = None


def after_failure(kind: str, streak: Streak, now: float) -> Decision:
    """Record a mechanical failure in `streak` and say what to do next."""
    if kind in PAUSES_RUNNER:
        return Decision(PAUSE_RUNNER, why=PAUSES_RUNNER[kind])
    if kind == FailureKind.RATE_LIMIT:
        streak.crashes = 0
        if streak.rate_limited_since is None:
            streak.rate_limited_since = now
        streak.rate_limits += 1
        left = RATE_LIMIT_WINDOW_S - (now - streak.rate_limited_since)
        if left <= 0:
            minutes = RATE_LIMIT_WINDOW_S // 60
            return Decision(
                NEEDS_YOU, why=f"is still rate limited after {minutes} minutes of tries"
            )
        backoff = RATE_LIMIT_FIRST_WAIT_S * 2 ** (streak.rate_limits - 1)
        wait = min(backoff, RATE_LIMIT_LONGEST_WAIT_S, left)
        return Decision(RETRY, wait, f"hit a rate limit; trying again in {minutes_text(wait)}")
    if kind in (FailureKind.CRASH, FailureKind.TIMEOUT):
        streak.rate_limits, streak.rate_limited_since = 0, None
        streak.crashes += 1
        what = "ran out of time" if kind == FailureKind.TIMEOUT else "failed"
        if streak.crashes >= 2:
            return Decision(NEEDS_YOU, why=f"{what} twice in a row")
        wait = RETRY_AFTER_CRASH_S
        return Decision(RETRY, wait, f"{what}; trying again in {minutes_text(wait)}")
    return Decision(NEEDS_YOU, why=f"failed ({kind})")


def succeeded(streak: Streak) -> None:
    """A run of this role ended without a mechanical failure: the streak is over."""
    streak.crashes = streak.rate_limits = 0
    streak.rate_limited_since = None


def limits_used_up(usage: Usage, limits: Limits) -> str:
    """Which of today's limits on AI runs (SPEC.md 6.12) is used up; empty if neither."""
    if usage.runs >= limits.daily_max_runs:
        return f"today's limit of {limits.daily_max_runs} AI runs is used up"
    if usage.runtime_s / 3600 >= limits.daily_max_runtime_hours:
        return f"today's limit of {limits.daily_max_runtime_hours:g} AI hours is used up"
    return ""


def minutes_text(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} min"
