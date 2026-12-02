"""The baseline: the project's tests, run on the base branch before any change (SPEC.md 6.3).

It never blocks a task. It records which tests already fail, so nobody is blamed for them. It
runs in a throwaway worktree, never in your main checkout, and is cached per base-branch commit
and test command, so it only reruns when one of those changes.
"""

from __future__ import annotations

from pathlib import Path

from ai_taskyard.config import Project
from ai_taskyard.procs import ShellOutcome, run_shell
from ai_taskyard.store import Baseline, Store, now
from ai_taskyard.testresults import failing_tests

OUTPUT_TAIL = 20_000  # characters of test output kept with the baseline

PASSED = "passed"
FAILED = "failed"  # some tests fail, and we know which
UNKNOWN_FAILURES = "unknown_failures"  # the test command failed, but no test names were found
TIMEOUT = "timeout"
ERROR = "error"  # the test command couldn't be started


def cached_baseline(store: Store, project: Project, commit_sha: str) -> Baseline | None:
    if not project.test_command:
        return None
    return store.get_baseline(project.name, commit_sha, project.test_command)


def run_baseline(store: Store, project: Project, commit_sha: str, worktree: Path) -> Baseline:
    """Run the test command in `worktree` (a copy of `commit_sha`) and save the result."""
    assert project.test_command
    outcome = run_shell(project.test_command, worktree, project.test_timeout_minutes * 60)
    baseline = summarize(project, commit_sha, outcome)
    if baseline.status != ERROR:  # a command that couldn't start is tried again next time
        store.save_baseline(baseline)
    return baseline


def summarize(project: Project, commit_sha: str, outcome: ShellOutcome) -> Baseline:
    assert project.test_command
    failing: list[str] = []
    if outcome.start_error:
        status = ERROR
    elif outcome.timed_out:
        status = TIMEOUT
    elif outcome.exit_code == 0:
        status = PASSED
    else:
        failing = failing_tests(outcome.output, project.failed_test_patterns or None)
        status = FAILED if failing else UNKNOWN_FAILURES
    return Baseline(
        project=project.name,
        commit_sha=commit_sha,
        test_command=project.test_command,
        ran_at=now().isoformat(),
        status=status,
        exit_code=outcome.exit_code,
        failing=failing,
        duration_s=round(outcome.duration_s, 1),
        output_tail=(outcome.start_error or outcome.output)[-OUTPUT_TAIL:],
    )


def describe(baseline: Baseline | None, project: Project, where: str | None = None) -> list[str]:
    """Plain-English lines about a baseline, for preflight.md and prompts. `where` names the
    commit tested, if it isn't the base branch (a child task starts from the work before it)."""
    if not project.test_command:
        return ["No test command is set for this project, so there is no baseline."]
    if baseline is None:
        return ["The baseline wasn't run."]
    head = (
        f"`{baseline.test_command}` on {where or project.base_branch} "
        f"(commit {baseline.commit_sha[:12]}), {baseline.duration_s:g}s:"
    )
    if baseline.status == PASSED:
        return [head, "", "All tests passed before any change."]
    if baseline.status == FAILED:
        lines = [head, "", f"{len(baseline.failing)} test(s) already fail before any change:"]
        return lines + [f"- `{name}`" for name in baseline.failing]
    if baseline.status == UNKNOWN_FAILURES:
        return [
            head,
            "",
            f"The tests already fail before any change (exit code {baseline.exit_code}), but the "
            "failing test names couldn't be read from the output. Set failed_test_patterns for "
            "this project if the test tool isn't one of the common ones.",
        ]
    if baseline.status == TIMEOUT:
        return [
            head,
            "",
            f"The tests didn't finish within {project.test_timeout_minutes} minutes and were "
            "stopped.",
        ]
    return [head, "", f"The test command couldn't be started: {baseline.output_tail}"]
