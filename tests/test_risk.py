"""Risk levels (SPEC.md 6.2): the orchestrator may raise yours but never lower it."""

import pytest

from ai_taskyard.risk import high_risk_reason, higher, planned_risk


def test_higher():
    assert higher("low", "normal") == "normal"
    assert higher("high", "normal") == "high"
    assert higher("normal", "normal") == "normal"


@pytest.mark.parametrize(
    ("current", "suggested", "trusted", "level", "changed"),
    [
        (None, "low", True, "low", True),  # not set: the orchestrator sets it
        (None, None, True, "normal", True),  # nobody set it: normal
        (None, "low", False, "normal", True),  # untrusted: never low
        ("low", "high", True, "high", True),  # raised
        ("high", "low", True, "high", False),  # never lowered
        ("normal", "normal", True, "normal", False),
        ("normal", None, True, "normal", False),
    ],
)
def test_planned_risk(current, suggested, trusted, level, changed):
    call = planned_risk(current, suggested, trusted)
    assert (call.level, call.changed) == (level, changed)


def test_planned_risk_says_why():
    assert "raised from low" in planned_risk("low", "high", True).reason
    assert "never lower" in planned_risk("high", "low", True).reason
    assert "untrusted" in planned_risk(None, "low", False).reason


def test_high_risk_reason_lists_a_few_paths():
    paths = [f"deploy/{n}.yml" for n in range(7)]
    assert high_risk_reason(paths) == (
        "the change touches high-risk paths: deploy/0.yml, deploy/1.yml, deploy/2.yml, "
        "deploy/3.yml, deploy/4.yml and 2 more"
    )
