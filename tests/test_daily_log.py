"""The daily log (SPEC.md 6.10): `daily/YYYY-MM-DD.md`, kept by `run`, printed by `log`."""

import os
from datetime import date, datetime, timedelta

import pytest

from ai_taskyard import dailylog
from ai_taskyard.config import Config, load_config
from ai_taskyard.dailylog import DailyLog, finalise, inert, log_path, render
from ai_taskyard.knowledge import Fact, save_fact
from ai_taskyard.loop import Engine
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import REQUIRED_ROLES
from ai_taskyard.runners.fake import FakeRunner
from ai_taskyard.store import Store, now

TODAY = now().date()
YESTERDAY = TODAY - timedelta(days=1)


@pytest.fixture
def store(tmp_path):
    with Store.create(tmp_path / "home") as store:
        yield store


def add(store: Store, title: str = "Fix the login page", state: str | None = None) -> str:
    source_id = store.new_source("cli")
    task = store.create_task(
        title=title,
        project="example-app",
        source="cli",
        source_id=source_id,
        trust="trusted",
        risk=None,
    )
    store.set_state(task.id, "queued", "trusted source")
    if state:
        walk(store, task.id, state)
    return task.id


# The way to each state from queued, for tests.
PATHS = {
    "preflight": ["preflight"],
    "needs_you": ["preflight", "needs_you"],
    "working": ["preflight", "planning", "working"],
    "awaiting_signoff": ["preflight", "planning", "working", "checking", "awaiting_signoff"],
    "done": ["preflight", "planning", "working", "checking", "closing", "done"],
    "failed": ["preflight", "planning", "working", "failed"],
}


def walk(store: Store, task_id: str, state: str, reason: str = "") -> None:
    for step in PATHS[state]:
        store.set_state(task_id, step, reason if step == state else f"on to {step}")


def backdate(store: Store, task_id: str, when: datetime) -> None:
    """Make every event of a task look as if it happened at `when`."""
    stamp = when.isoformat(timespec="seconds")
    store._db.execute("UPDATE events SET at = ? WHERE task_id = ?", (stamp, task_id))


def section(text: str, title: str) -> str:
    """The lines under one `## title` heading."""
    part = text.split(f"## {title}\n", 1)[1]
    return part.split("\n## ", 1)[0].strip()


# --- the summary ---------------------------------------------------------------------------


def test_an_empty_day_has_every_section_in_order(store):
    text = render(store, None, TODAY)
    assert text.startswith(f"# AI Taskyard daily log: {TODAY.isoformat()} ({TODAY:%A})\n")
    assert "Summary so far. It's finalised at 23:55." in text
    titles = [line[3:] for line in text.splitlines() if line.startswith("## ")]
    assert titles == [*dailylog.SUMMARY_SECTIONS, "Events"]
    assert section(text, "Done") == "Nothing."
    assert section(text, "Events") == "Nothing happened."


def test_needs_you_comes_first_oldest_first_old_ones_highlighted(store):
    old = add(store, "Old question", state="needs_you")
    backdate(store, old, now() - timedelta(days=3))
    signoff = add(store, "Risky change", state="awaiting_signoff")
    store.pause_runner("standard", "showed a sign-in prompt")
    text = render(store, None, TODAY)
    lines = section(text, "Needs you").splitlines()
    assert lines[0].startswith(f"- {old} Old question: needs_you, **waiting 3 days, over 2 days**")
    assert lines[0].endswith(
        f"Next: `ai-taskyard show {old}`, fix what it needs, then `ai-taskyard retry {old}`; "
        f"or `ai-taskyard fail {old}` to give up"
    )
    assert lines[1].startswith(f"- {signoff} Risky change: awaiting_signoff, waiting under 1 min")
    assert lines[1].endswith(
        f"Next: `ai-taskyard signoff {signoff}` or `ai-taskyard send-back {signoff} --notes ...`"
    )
    assert lines[2].startswith("- standard: paused runner, waiting under 1 min.")
    assert lines[2].endswith(
        "Why: showed a sign-in prompt. Next: fix it, then retry the tasks that wait for it."
    )


def test_done_failed_and_caught_early(store):
    done = add(store, "Add retries", state="done")
    store.add_check(done, 1, "evidence", False, "no commits on the branch")
    store.add_check(done, 2, "evidence", True, "looks right")
    store.add_check(done, 2, "verifier", True, "every criterion met")
    store.add_check(done, 2, "tests", True, "no new failures")
    failed = add(store, "Hopeless", state="failed")
    store._db.execute(
        "UPDATE events SET message = 'gave up after 3 attempts' WHERE task_id = ?"
        " AND to_state = 'failed'",
        (failed,),
    )
    held = add(store)
    store.set_state(held, "preflight", "")
    store.set_state(held, "needs_you", "EXAMPLE_API_URL isn't set")
    planned = add(store, state="working")
    store.add_decision(planned, "plan_fix", "no acceptance criteria\nno steps")

    text = render(store, None, TODAY)
    assert section(text, "Done") == (
        f"- {done} Add retries (example-app): no branch; "
        "checks: evidence passed, verifier passed, tests passed"
    )
    assert section(text, "Failed") == f"- {failed} Hopeless: gave up after 3 attempts"
    caught = section(text, "Caught early").splitlines()
    assert caught == [
        f"- {held} preflight: EXAMPLE_API_URL isn't set",
        f"- {planned} plan check: no acceptance criteria; no steps",
        f"- {done} evidence check, round 1: no commits on the branch",
    ]


def test_an_interrupted_preflight_isnt_caught_early(store):
    task = add(store, state="preflight")
    store.set_state(task, "queued", "preflight was interrupted; it will run again")
    assert section(render(store, None, TODAY), "Caught early") == "Nothing."


def test_sources_new_facts_and_usage(store, tmp_path):
    store.record_source_check("folder", unhealthy_after=3)
    for _ in range(3):
        store.record_source_check("email", "login refused", unhealthy_after=3)
    task = add(store)
    start = now()
    store.record_run(
        task_id=task, role="worker", runner="standard", started=start, duration_s=600,
        exit_code=0, failure_kind=None, cost=None,
    )  # fmt: skip
    store.record_run(
        task_id=None, role="orchestrator", runner="strong", started=start, duration_s=30,
        exit_code=0, failure_kind=None, cost=0.25,
    )  # fmt: skip
    save_fact(
        store,
        Fact(
            id="F-0001", status="draft", scope="example-app", tags=["tests"],
            source_task=task, created=TODAY.isoformat(), text="Run make setup first.\n",
        ),
    )  # fmt: skip
    config = Config(workspace=store.workspace)
    config.email.enabled = True

    text = render(store, config, TODAY)
    sources = section(text, "Sources").splitlines()
    assert sources[0].startswith("- the inbox folder: healthy, last checked ")
    assert sources[0].endswith(". 1 check that day, 0 failed.")
    assert sources[1].startswith("- the mailbox: UNHEALTHY since ")
    assert "3 failed checks in a row; last error: login refused" in sources[1]
    facts = section(text, "New facts").splitlines()
    assert facts[0] == "- F-0001 (draft, example-app): Run make setup first."
    assert facts[1].startswith("Drafts waiting for review in all: 1.")
    usage = section(text, "Usage").splitlines()
    assert usage == [
        f"- {task}: 1 run, 10 min",
        "- Shared runs (orchestrator calls for several tasks): 1 run, 30 s",
        "- In all: 2 of 100 AI runs; 0.2 of 8 AI hours; cost 0.25 (as the tools reported it)",
    ]
    assert "the mailbox" in section(text, "Needs you")


def test_events_list_the_day_in_order_with_news(store):
    task = add(store, "Fix the header")
    store.add_note(task, "line one\nline two")
    store.add_news("paused runner standard: login expired")
    events = section(render(store, None, TODAY), "Events").splitlines()
    assert [line[11:] for line in events] == [
        f"{task} created: from cli",
        f"{task} new -> queued: trusted source",
        f"{task} note: line one line two",
        "paused runner standard: login expired",
    ]
    assert all(line[2:10].count(":") == 2 for line in events)  # - HH:MM:SS


def test_yesterdays_events_stay_out_of_todays_log(store):
    old = add(store, "Yesterday's task")
    backdate(store, old, datetime.combine(YESTERDAY, datetime.min.time()).astimezone())
    assert section(render(store, None, TODAY), "Events") == "Nothing happened."
    assert old in section(render(store, None, YESTERDAY), "Events")


def test_text_from_outside_shows_as_text_in_a_markdown_viewer(store):
    title = "<img src=x onerror=alert(1)> [click](http://example.com) \\<b>"
    task = add(store, title, state="needs_you")
    text = render(store, None, TODAY)
    assert "<img" not in text and "<b>" not in text and "[click]" not in text
    assert "&lt;img src=x onerror=alert(1)&gt; &#91;click&#93;(http://example.com)" in text
    assert inert("a\n# heading\n- item") == "a # heading - item"  # never starts a line
    # Inside code a viewer would show "&lt;" as written, not as "<": no code then.
    assert inert("run `test_<name>.py`") == "run &#96;test_&lt;name&gt;.py&#96;"
    assert inert("run `make test` first") == "run `make test` first"  # nothing to escape
    assert inert("a `stray backtick") == "a &#96;stray backtick"  # would pair with ours
    assert inert("``a` b``") == "&#96;&#96;a&#96; b&#96;&#96;"
    assert task in text


# --- writing and finalising --------------------------------------------------------------


def wall_at(day: date, hour: int, minute: int):
    return lambda: datetime(day.year, day.month, day.day, hour, minute).astimezone()


def test_run_keeps_todays_file_and_writes_only_when_it_changed(store):
    log = DailyLog(store, None, wall=wall_at(TODAY, 9, 0))
    log.update()
    path = log_path(store, TODAY)
    assert "Summary so far" in path.read_text(encoding="utf-8")
    os.utime(path, (1_000_000, 1_000_000))
    log.update()
    assert path.stat().st_mtime == 1_000_000  # nothing changed, nothing written
    task = add(store, "New one")
    log.update()
    assert path.stat().st_mtime != 1_000_000
    assert f"{task} created" in path.read_text(encoding="utf-8")


def test_the_summary_is_finalised_at_2355_and_events_still_go_in(store):
    task = add(store, "Waits for you", state="needs_you")
    log = DailyLog(store, None, wall=wall_at(TODAY, 23, 56))
    log.update()
    saved = store.daily_summary(TODAY)
    assert saved is not None and not saved.late
    text = log_path(store, TODAY).read_text(encoding="utf-8")
    assert "Summary finalised at 23:56. Anything later that day is under Events." in text
    store.set_state(task, "cancelled", "not needed after all")
    log.update()
    text = log_path(store, TODAY).read_text(encoding="utf-8")
    assert f"- {task} Waits for you: needs_you" in section(text, "Needs you")  # as at 23:56
    assert f"{task} needs_you -> cancelled: not needed after all" in section(text, "Events")


def test_after_midnight_the_day_before_gets_its_last_events(store):
    log = DailyLog(store, None, wall=wall_at(YESTERDAY, 23, 55))
    log.update()
    late = add(store, "Came in at 23:58")
    backdate(store, late, datetime.combine(YESTERDAY, datetime.max.time()).astimezone())
    log.wall = wall_at(TODAY, 0, 1)
    log.update()
    text = log_path(store, YESTERDAY).read_text(encoding="utf-8")
    assert "Summary finalised at 23:55." in text
    assert f"{late} created" in section(text, "Events")
    assert log_path(store, TODAY).is_file()


def test_a_day_run_missed_is_finalised_late(store):
    old = add(store, "Added while run was off", state="needs_you")
    backdate(store, old, datetime.combine(YESTERDAY, datetime.min.time()).astimezone())
    DailyLog(store, None, wall=wall_at(TODAY, 8, 0)).update()
    saved = store.daily_summary(YESTERDAY)
    assert saved is not None and saved.late
    text = log_path(store, YESTERDAY).read_text(encoding="utf-8")
    assert "Summary finalised late, at " in text
    assert "AI Taskyard wasn't running at 23:55 that day" in text
    assert old in section(text, "Events")


def test_a_day_is_finalised_once(store):
    first = datetime.combine(YESTERDAY, datetime.min.time()).astimezone()
    finalise(store, None, YESTERDAY, first)
    add(store, "Later")
    finalise(store, None, YESTERDAY, now())
    assert store.daily_summary(YESTERDAY).finalised == first.isoformat(timespec="seconds")


# --- the run loop -------------------------------------------------------------------------


def idle_setup() -> RunnerSetup:
    runner = FakeRunner("tool")
    return RunnerSetup(runners={"tool": runner}, roles={role: "tool" for role in REQUIRED_ROLES})


def test_run_writes_the_daily_log_and_news(home):
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=idle_setup(), settle_seconds=0)
        engine._say("", "paused runner tool: login expired")
        engine.run_until_idle(poll_s=0.01)
        text = log_path(store, TODAY).read_text(encoding="utf-8")
    assert "paused runner tool: login expired" in section(text, "Events")


def test_a_problem_writing_the_log_is_said_once_and_work_goes_on(home, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk says no")

    monkeypatch.setattr(dailylog, "write", broken)
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=idle_setup(), settle_seconds=0)
        engine.run_until_idle(poll_s=0.01)
        engine.daily._next = 0
        engine.tick()
        said = [step.text for step in engine.steps if "daily log" in step.text]
    assert said == ["couldn't write the daily log: OSError: disk says no"]


# --- `ai-taskyard log` ----------------------------------------------------------------------


def test_log_prints_today_so_far(run):
    code, out, _ = run("log")
    assert code == 0
    assert out.startswith(f"# AI Taskyard daily log: {TODAY.isoformat()}")
    assert "Summary so far" in out


def test_log_prints_a_finalised_day_from_its_file(home, run):
    with Store.open(home) as store:
        add(store, "From yesterday")
        finalise(store, None, YESTERDAY, now())
        path = log_path(store, YESTERDAY)
    path.write_text(path.read_text(encoding="utf-8") + "My own note.\n", encoding="utf-8")
    code, out, _ = run("log", "yesterday")
    assert code == 0
    assert out.rstrip().endswith("My own note.")
    code, again, _ = run("log", YESTERDAY.isoformat())
    assert again == out


def test_log_says_when_there_is_nothing(run):
    code, _, err = run("log", "2020-01-01")
    assert code == 1
    assert "nothing was recorded on 2020-01-01" in err
    code, _, err = run("log", (TODAY + timedelta(days=1)).isoformat())
    assert code == 1 and "hasn't happened yet" in err
    code, _, err = run("log", "last week")
    assert code == 1 and "isn't a date: use YYYY-MM-DD, today or yesterday" in err


def test_log_works_with_a_broken_config(home, run):
    (home / "config.toml").write_text("this is not toml [", encoding="utf-8")
    code, out, _ = run("log")
    assert code == 0 and "## Needs you" in out
