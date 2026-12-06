"""`ai-taskyard status` (SPEC.md 6.10): one screen on how things stand."""

from datetime import datetime, timedelta

from ai_taskyard.config import load_config
from ai_taskyard.loop import Engine, Job
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import REQUIRED_ROLES
from ai_taskyard.runners.fake import FakeRunner
from ai_taskyard.status import (
    RUN_STARTED,
    RUN_STOPPED,
    WATCHER_RAN,
    status_lines,
    waited_text,
    waiting_for_you,
)
from ai_taskyard.store import Store, now
from test_daily_log import add, backdate


def lines_for(home, config=None, problem=""):
    with Store.open(home) as store:
        return status_lines(store, config, config_problem=problem)


def test_a_new_workspace(home, run):
    code, out, _ = run("status")
    assert code == 0
    lines = out.splitlines()
    assert lines[0].startswith("AI Taskyard status at ")
    assert str(home) in lines[0]
    assert lines[1:] == [
        "Run loop:   has never run on this workspace",
        "Tasks:      none yet",
        "Needs you:  nothing",
        "Running:    nothing",
        "Intake:",
        "  the inbox folder: not checked yet",
        "Decisions:  0 waiting for the orchestrator",
        "Today:      0 of 100 AI runs; 0.0 of 8 AI hours",
    ]


def test_whether_run_is_running(home):
    with Store.open(home) as store:
        at = now()
        store.set_meta(RUN_STARTED, (at - timedelta(minutes=30)).isoformat())
        store.set_meta(WATCHER_RAN, (at - timedelta(seconds=40)).isoformat())
        assert status_lines(store, None, at)[1] == (
            "Run loop:   running; the watcher last looked 40 s ago"
        )
        store.set_meta(WATCHER_RAN, (at - timedelta(minutes=20)).isoformat())
        assert status_lines(store, None, at)[1].startswith("Run loop:   no sign of it since ")
        assert (
            "it may have stopped without saying so (a crash or a reboot)"
            in (status_lines(store, None, at)[1])
        )
        store.set_meta(RUN_STOPPED, (at - timedelta(minutes=10)).isoformat())
        assert status_lines(store, None, at)[1].startswith("Run loop:   not running; it stopped ")


def test_run_once_records_that_it_ran_and_stopped(home, run):
    assert run("run", "--once")[0] == 0
    code, out, _ = run("status")
    assert "Run loop:   not running; it stopped at " in out


def test_what_needs_you_comes_oldest_first_with_what_to_do(home):
    with Store.open(home) as store:
        newer = add(store, "Approve me")
        store._db.execute("UPDATE tasks SET state = 'awaiting_approval' WHERE id = ?", (newer,))
        store._db.execute(
            "INSERT INTO events (task_id, at, kind, from_state, to_state, message)"
            " VALUES (?, ?, 'state', 'new', 'awaiting_approval', 'from the mailbox')",
            (newer, now().isoformat()),
        )
        older = add(store, "Stuck one", state="needs_you")
        backdate(store, older, now() - timedelta(days=3))
        store.pause_runner("standard", "showed a sign-in prompt")
    lines = lines_for(home)
    start = lines.index("Needs you, oldest first:")
    assert lines[start + 1 : start + 4] == [
        f"  {older}  Stuck one",
        "      needs_you, waiting 3 days  <- over 2 days",
        f"      next: ai-taskyard show {older}, fix what it needs, then retry {older}; "
        f"or fail {older} to give up",
    ]
    assert lines[start + 4 : start + 8] == [
        f"  {newer}  Approve me",
        "      awaiting_approval, waiting under 1 min",
        "      why: from the mailbox",
        f"      next: ai-taskyard approve {newer} or reject {newer}",
    ]
    assert lines[start + 8 : start + 12] == [
        "  standard",
        "      paused runner, waiting under 1 min",
        "      why: showed a sign-in prompt",
        "      next: fix it, then retry the tasks that wait for it",
    ]


def test_a_question_for_you_says_to_answer_it(home):
    with Store.open(home) as store:
        task = add(store, state="needs_you")
        folder = store.task_dir(task)
        asked = "## Asked by the worker, 2026-12-04 10:00\nWhich port?\n"
        (folder / "questions.md").write_text(asked, encoding="utf-8")
        (item,) = waiting_for_you(store)
    assert item.move == f'ai-taskyard show {task}, then answer {task} --text "..."'


def test_running_jobs_show_runtime_and_last_activity(home):
    with Store.open(home) as store:
        task = add(store, state="working")
        store.start_job(task, "worker", "standard")
        store._db.execute(
            "UPDATE jobs SET started = ? WHERE task_id = ?",
            ((now() - timedelta(minutes=12)).isoformat(), task),
        )
        before = [line for line in status_lines(store, None) if line.startswith(f"  {task}")]
        store.set_job_activity(task, now() - timedelta(seconds=30))
        after = [line for line in status_lines(store, None) if line.startswith(f"  {task}")]
    assert before == [f"  {task}  worker (standard), for 12 min"]
    assert after == [f"  {task}  worker (standard), for 12 min; last activity 30 s ago"]


def test_run_records_when_each_job_was_last_active(home):
    setup = RunnerSetup(
        runners={"tool": FakeRunner("tool")}, roles={role: "tool" for role in REQUIRED_ROLES}
    )
    times = iter([1000.0, 1000.0, 1000.0])
    with Store.open(home) as store:
        task = add(store, state="working")
        store.start_job(task, "worker", "tool")
        engine = Engine(store, load_config(home), setup=setup, clock=lambda: next(times, 1000.0))

        class Quiet:  # a watch that last saw activity 90 s ago on the engine's clock
            last_active = 910.0

        engine.jobs[task] = Job(task_id=task, kind="worker", expects="working", watch=Quiet())
        engine._heartbeat()
        (job,) = store.jobs()
        looked = store.meta(WATCHER_RAN)
    seconds = (now() - datetime.fromisoformat(job.last_activity)).seconds
    assert 89 <= seconds <= 95
    assert looked


def test_sources_decisions_and_usage(home):
    with Store.open(home) as store:
        for _ in range(3):
            store.record_source_check("folder", "the folder is gone", unhealthy_after=3)
        task = add(store, state="working")
        store.add_decision(task, "stalled", "the worker stalled")
        store.add_decision(task, "checkin", "the worker has run 30 minutes")
        store.take_decisions([1])
        for _ in range(3):
            store.record_run(
                task_id=task, role="worker", runner="standard", started=now(), duration_s=120,
                exit_code=0, failure_kind=None, cost=None,
            )  # fmt: skip
    config = load_config(home)
    config.limits.daily_max_runs = 3
    lines = lines_for(home, config)
    intake = lines[lines.index("Intake:") + 1]
    assert intake.startswith("  the inbox folder: UNHEALTHY since ")
    assert intake.endswith("3 failed checks in a row; last error: the folder is gone")
    assert "Decisions:  1 waiting for the orchestrator, 1 being decided now" in lines
    assert lines[-1] == (
        "Today:      3 of 3 AI runs; 0.1 of 8 AI hours. Today's limit of 3 AI runs is used up: "
        "new tasks wait until tomorrow"
    )
    assert any(line == "  the inbox folder" for line in lines)  # and it needs you


def test_status_works_with_a_broken_config(home, run):
    (home / "config.toml").write_text("this is not toml [", encoding="utf-8")
    code, out, _ = run("status")
    assert code == 0
    assert "config.toml has a problem: " in out
    assert "Today:      0 of 100 AI runs" in out


def test_titles_cant_send_terminal_escapes(home):
    with Store.open(home) as store:
        task = add(store, "Bad \x1b[31mred\x1b[0m title", state="needs_you")
    lines = lines_for(home)
    assert f"  {task}  Bad red title" in lines
    assert not any("\x1b" in line for line in lines)


def test_waited_text():
    assert waited_text(30) == "under 1 min"
    assert waited_text(59 * 60) == "59 min"
    assert waited_text(47 * 3600) == "47 h"
    assert waited_text(49 * 3600) == "2 days"
