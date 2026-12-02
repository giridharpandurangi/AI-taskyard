"""Risk levels (SPEC.md 6.2): low, normal or high.

- You set a task's level, with `--risk` or `risk:` in its front matter. Otherwise the
  orchestrator sets it while planning.
- The orchestrator may raise your level but never lower it.
- A task from a source you haven't marked as trusted is never low.
- A change that touches one of the project's `high_risk_paths` makes the task high.

The level decides the plan's shape and whether you sign off:

    low     a short plan: the goal, "done when" items and a few steps
    normal  a full plan
    high    a full plan with a risks section, and your sign-off before it's done
"""

from __future__ import annotations

from dataclasses import dataclass

LOW, NORMAL, HIGH = "low", "normal", "high"
LEVELS = (LOW, NORMAL, HIGH)
DEFAULT = NORMAL
_RANK = {LOW: 0, NORMAL: 1, HIGH: 2}


def higher(a: str, b: str) -> str:
    return a if _RANK[a] >= _RANK[b] else b


@dataclass
class RiskCall:
    level: str  # the task's level from now on
    changed: bool  # the task's recorded level changes to `level`
    reason: str  # why, for the task's history


def planned_risk(current: str | None, suggested: str | None, trusted: bool) -> RiskCall:
    """The task's level once the orchestrator has suggested one in its plan.

    `current` is the level already set (by you, or by an earlier plan or raise); `suggested` is
    the plan's, or None if it gave none.
    """
    floor = LOW if trusted else NORMAL
    if current is None:
        if suggested is None:
            level = higher(DEFAULT, floor)
            return RiskCall(level, True, "the plan gave no risk level; normal by default")
        level = higher(suggested, floor)
        if level != suggested:
            return RiskCall(
                level,
                True,
                f"the orchestrator suggested {suggested}, but tasks from an "
                "untrusted source are never low",
            )
        return RiskCall(level, True, "set by the orchestrator while planning")
    if suggested is None or suggested == current:
        return RiskCall(current, False, "")
    if _RANK[suggested] > _RANK[current]:
        why = f"raised from {current} by the orchestrator while planning"
        return RiskCall(suggested, True, why)
    return RiskCall(
        current,
        False,
        f"the orchestrator suggested {suggested}; the level stays {current}, since it may raise "
        "a level but never lower it",
    )


def high_risk_reason(paths: list[str]) -> str:
    """Why touching these `high_risk_paths` makes the task high risk."""
    shown = ", ".join(paths[:5]) + (f" and {len(paths) - 5} more" if len(paths) > 5 else "")
    return f"the change touches high-risk paths: {shown}"
