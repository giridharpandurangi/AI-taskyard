import json
import sys
from datetime import datetime

import pytest

from ai_taskyard import preflight
from ai_taskyard.config import load_config
from ai_taskyard.intake.cli_input import add_from_cli
from ai_taskyard.loop import free_slots, next_in_queue, run_once
from ai_taskyard.preflight import NEEDS_YOU, READY, WAIT, RunnerChecks, run_preflight
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import REQUIRED_ROLES, CheckResult
from ai_taskyard.runners.fake import FakeRunner
from ai_taskyard.store import Store
from ai_taskyard.taskwork import ensure_worktree
from gitrepo import git, make_repo

# A tiny test suite: prints a FAILED line for each name in failing.txt, like pytest.
CHECK_SCRIPT = """\
import os, sys
from pathlib import Path
counter = os.environ.get("BASELINE_COUNTER")
if counter:
    with open(counter, "a") as f:
        f.write("ran\\n")
names = Path("failing.txt").read_text().split()
for name in names:
    print(f"FAILED {name} - AssertionError")
sys.exit(1 if names else 0)
"""

CONFIG = """\
[projects.app]
path = '{repo}'
test_command = '"{python}" check.py'
{project_extra}

[intake.cli]
trusted = true

[limits]
{limits}
"""

PY = sys.executable


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo", {"check.py": CHECK_SCRIPT, "failing.txt": "t_old"})


@pytest.fixture
def workspace(tmp_path, repo):
    """A workspace whose config has project `app` (the repo above) and nothing else."""
    home = tmp_path / "home"
    Store.create(home).close()
    write_config(home, repo)
    return home


def write_config(home, repo, project_extra: str = "", limits: str = "") -> None:
    text = CONFIG.format(repo=repo, python=PY, project_extra=project_extra, limits=limits)
    (home / "config.toml").write_text(text, encoding="utf-8")


def runners(ok: bool = True) -> tuple[RunnerChecks, FakeRunner]:
    runner = FakeRunner("fake", check_result=CheckResult(ok, "fake 1.0" if ok else "no answer"))
    setup = RunnerSetup(runners={"fake": runner}, roles={r: "fake" for r in REQUIRED_ROLES})
    return RunnerChecks(setup), runner


def add(home, title: str = "Fix the header", **kwargs) -> str:
    with Store.open(home) as store:
        return add_from_cli(store, load_config(home), title=title, project="app", **kwargs).id


def check(home, task_id: str, ok_runners: bool = True, **kwargs):
    with Store.open(home) as store:
        result = run_preflight(
            store, load_config(home), task_id, runner_checks=runners(ok_runners)[0], **kwargs
        )
        return result, store.get_task(task_id).state


def report(home, task_id: str) -> str:
    return (home / "tasks" / task_id / "preflight.md").read_text(encoding="utf-8")


def test_ready_task_goes_to_planning_with_its_baseline(workspace):
    task_id = add(workspace)
    result, state = check(workspace, task_id)
    assert (result.next_state, state) == (READY, "planning")
    assert result.baseline.failing == ["t_old"]
    text = report(workspace, task_id)
    assert "Result: **ready for planning**" in text
    for name in ("Project and description", "Repository", "Runners", "Daily limits", "Worktree"):
        assert f"**{name}** (ok)" in text
    assert "1 test(s) already fail before any change" in text
    assert "- `t_old`" in text
    assert not [p for p in (workspace / "worktrees").iterdir()]  # throwaway copy removed


@pytest.mark.parametrize(
    "make, expected",
    [
        (lambda tmp: tmp / "missing", "doesn't exist"),
        (lambda tmp: (tmp / "plain").mkdir() or tmp / "plain", "is not a git repository"),
        (lambda tmp: make_repo(tmp / "other", branch="trunk"), "base branch 'main' not found"),
    ],
)
def test_repository_problems_need_you(workspace, tmp_path, make, expected):
    task_id = add(workspace)
    write_config(workspace, make(tmp_path).as_posix())
    result, state = check(workspace, task_id)
    assert state == NEEDS_YOU
    assert expected in result.reason
    assert "Baseline" not in report(workspace, task_id)


def test_project_no_longer_in_config(workspace):
    task_id = add(workspace)
    (workspace / "config.toml").write_text("[intake.cli]\ntrusted = true\n", encoding="utf-8")
    result, state = check(workspace, task_id)
    assert state == NEEDS_YOU
    assert "project 'app' is not in config.toml" in result.reason


def test_missing_environment_variables_are_named_never_shown(workspace, repo, monkeypatch):
    monkeypatch.setenv("TASKYARD_TEST_SET", "secret-value-123")
    monkeypatch.delenv("TASKYARD_TEST_MISSING", raising=False)
    write_config(workspace, repo, 'required_env = ["TASKYARD_TEST_SET", "TASKYARD_TEST_MISSING"]')
    task_id = add(workspace)
    result, state = check(workspace, task_id)
    assert state == NEEDS_YOU
    assert "not set: TASKYARD_TEST_MISSING" in result.reason
    assert "TASKYARD_TEST_SET" not in result.reason
    assert "secret-value-123" not in report(workspace, task_id)


def test_silent_runner_waits_then_needs_you_after_three_tries(workspace):
    task_id = add(workspace)
    for _ in range(2):
        result, state = check(workspace, task_id, ok_runners=False)
        assert (result.next_state, state) == (WAIT, "queued")
        assert "not answering: fake (no answer)" in result.reason
    result, state = check(workspace, task_id, ok_runners=False)
    assert state == NEEDS_YOU
    assert "tried 3 times" in result.reason
    with Store.open(workspace) as store:
        assert store.bump_preflight_tries(task_id) == 1  # reset, ready for when you retry it


def test_tries_reset_once_the_runner_answers(workspace):
    task_id = add(workspace)
    check(workspace, task_id, ok_runners=False)
    check(workspace, task_id, ok_runners=True)
    with Store.open(workspace) as store:
        assert store.bump_preflight_tries(task_id) == 1


def test_runner_setup_problem_needs_you(workspace):
    task_id = add(workspace)
    setup = RunnerSetup(problems=["[roles] has no runner for worker"])
    with Store.open(workspace) as store:
        result = run_preflight(
            store, load_config(workspace), task_id, runner_checks=RunnerChecks(setup)
        )
    assert result.next_state == NEEDS_YOU
    assert "setup problem: [roles] has no runner for worker" in result.reason


def test_setup_problems_for_other_roles_dont_block(workspace):
    task_id = add(workspace)
    checks, _ = runners()
    checks.setup.problems.append("[roles] worker_fallback uses runner 'x', which isn't set up")
    with Store.open(workspace) as store:
        result = run_preflight(store, load_config(workspace), task_id, runner_checks=checks)
    assert result.next_state == READY


def test_daily_limits_send_it_back_to_the_queue_without_counting_a_try(workspace, repo):
    write_config(workspace, repo, limits="daily_max_runs = 1")
    task_id = add(workspace)
    with Store.open(workspace) as store:
        store.record_run(
            task_id=task_id,
            role="worker",
            runner="fake",
            started=datetime.now().astimezone(),
            duration_s=60,
            exit_code=0,
            failure_kind=None,
            cost=None,
        )
    result, state = check(workspace, task_id)
    assert state == "queued"
    assert "1 of 1 AI runs" in result.reason
    with Store.open(workspace) as store:
        assert store.bump_preflight_tries(task_id) == 1


def test_leftovers_in_the_way_get_a_cleanup_hint(workspace, repo):
    task_id = add(workspace)
    (workspace / "worktrees" / task_id).mkdir()
    git("branch", f"ai-taskyard/{task_id}", cwd=repo)
    result, state = check(workspace, task_id)
    assert state == NEEDS_YOU
    text = report(workspace, task_id)
    assert "a leftover folder is in the way" in text
    assert f"a leftover branch ai-taskyard/{task_id} is in the way" in text
    assert f"Run `ai-taskyard cleanup {task_id}`" in text


def test_a_retried_task_reuses_its_own_worktree(workspace, repo):
    task_id = add(workspace)
    with Store.open(workspace) as store:
        ensure_worktree(store, load_config(workspace).projects["app"], task_id)
    result, state = check(workspace, task_id)
    assert state == "planning"
    assert "reusing" in report(workspace, task_id)


def test_low_disk_space(workspace):
    task_id = add(workspace)
    result, state = check(workspace, task_id, disk_free=lambda path: 200 * 1024**2)
    assert state == NEEDS_YOU
    assert "only 0.2 GB free" in result.reason


def test_project_checks_run_in_a_clean_copy(workspace, repo):
    # failing.txt only exists in the commit; deleting it from the main checkout changes nothing.
    (repo / "failing.txt").unlink()
    probe = f'"{PY}" -c "open(\'failing.txt\')"'
    write_config(workspace, repo, f"preflight_commands = {json.dumps([probe])}")
    task_id = add(workspace)
    result, state = check(workspace, task_id)
    assert state == "planning"
    assert "**Project checks** (ok): passed:" in report(workspace, task_id)


def test_failing_project_check_shows_its_output(workspace, repo):
    command = f'"{PY}" -c "print(\'deps missing\'); raise SystemExit(3)"'
    write_config(workspace, repo, f"preflight_commands = {json.dumps([command])}")
    task_id = add(workspace)
    result, state = check(workspace, task_id)
    assert state == NEEDS_YOU
    assert "failed (exit code 3)" in result.reason
    assert "deps missing" in report(workspace, task_id)


def test_every_problem_is_listed_at_once(workspace, repo, monkeypatch):
    monkeypatch.delenv("TASKYARD_TEST_MISSING", raising=False)
    write_config(workspace, repo, 'required_env = ["TASKYARD_TEST_MISSING"]')
    task_id = add(workspace)
    git("branch", f"ai-taskyard/{task_id}", cwd=repo)
    result, _ = check(workspace, task_id, ok_runners=False)
    assert result.next_state == NEEDS_YOU  # needs_you wins over waiting
    assert "Environment variables" in result.reason
    assert "Worktree" in result.reason
    text = report(workspace, task_id)
    for line in ("**Environment variables** (FIX)", "**Runners** (WAIT)", "**Worktree** (FIX)"):
        assert line in text


def test_baseline_is_reused_for_the_next_task(workspace, tmp_path, monkeypatch):
    counter = tmp_path / "counter.txt"
    monkeypatch.setenv("BASELINE_COUNTER", str(counter))
    first, second = add(workspace), add(workspace, "Another fix")
    check(workspace, first)
    result, _ = check(workspace, second)
    assert counter.read_text().count("ran") == 1
    assert result.baseline.failing == ["t_old"]


def test_a_surprise_error_never_leaves_a_task_stuck(workspace, monkeypatch):
    def broken(*args):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(preflight, "_check_limits", broken)
    task_id = add(workspace)
    result, state = check(workspace, task_id)
    assert state == NEEDS_YOU
    assert "preflight itself failed: RuntimeError: disk on fire" in result.reason
    assert "disk on fire" in report(workspace, task_id)


# --- the run loop ----------------------------------------------------------------------------


def once(home, checks: RunnerChecks | None = None):
    with Store.open(home) as store:
        return run_once(store, load_config(home), settle_seconds=0, runner_checks=checks)


def states(home) -> dict[str, str]:
    with Store.open(home) as store:
        return {row.id: row.state for row in store.list_tasks()}


def test_only_as_many_tasks_as_free_slots_leave_the_queue(workspace, repo):
    write_config(workspace, repo, limits="max_workers = 1")
    first, second = add(workspace), add(workspace, "Second")
    checks, runner = runners()
    result = once(workspace, checks)
    assert [r.task_id for r in result.preflight] == [first]
    assert states(workspace) == {first: "planning", second: "queued"}
    assert result.still_queued == 1
    assert once(workspace, checks).preflight == []  # the slot is still taken
    assert runner.checks == 1


def test_a_task_that_needs_you_frees_its_slot(workspace, repo):
    write_config(workspace, repo, limits="max_workers = 1")
    first, second = add(workspace), add(workspace, "Second")
    (workspace / "worktrees" / first).mkdir()  # only the first one is blocked
    once(workspace, runners()[0])
    assert states(workspace) == {first: NEEDS_YOU, second: "planning"}


def test_runners_are_asked_once_per_pass(workspace):
    add(workspace), add(workspace, "Second")
    checks, runner = runners()
    assert len(once(workspace, checks).preflight) == 2
    assert runner.checks == 1


def test_high_priority_leaves_the_queue_first(workspace):
    first, urgent = add(workspace), add(workspace, "Urgent")
    with Store.open(workspace) as store:
        store._db.execute("UPDATE tasks SET priority = 'high' WHERE id = ?", (urgent,))
        store._db.commit()
        assert [row.id for row in next_in_queue(store)] == [urgent, first]
        assert free_slots(store, load_config(workspace)) == 2


def test_an_interrupted_preflight_runs_again(workspace):
    task_id = add(workspace)
    with Store.open(workspace) as store:
        store.set_state(task_id, "preflight", "readiness checks started")  # then a crash
    result = once(workspace, runners()[0])
    assert result.interrupted == [task_id]
    assert states(workspace) == {task_id: "planning"}


def test_run_once_prints_preflight_results(run, home):
    # The test config has no runners and no repo, so the task needs you.
    code, out, _ = run("add", "Fix the header", "--project", "example-app")
    code, out, _ = run("run", "--once")
    assert code == 0
    assert "Preflight: 1 task checked" in out
    assert "T-0001  needs_you" in out
    assert "doesn't exist" in out
    code, out, _ = run("show", "T-0001")
    assert "# Preflight for T-0001" in out
    assert "Result: **needs you**" in out
    code, out, _ = run("run", "--once")
    assert "Preflight: no queued tasks." in out
