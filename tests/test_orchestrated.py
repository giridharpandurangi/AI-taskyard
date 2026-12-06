"""The run loop with the orchestrator (SPEC.md 6.4 to 6.7): planning, risk levels, worker
questions, failures, check-ins, child tasks, and what happens when the orchestrator itself fails.
Fake runners stand in for every AI tool."""

import dataclasses
from datetime import timedelta

import pytest

from ai_taskyard.config import load_config
from ai_taskyard.failures import NOT_AN_ATTEMPT
from ai_taskyard.loop import Engine, free_slots
from ai_taskyard.runners.fake import FakeClock, FakeReply, FakeRunner
from ai_taskyard.store import Store, now
from gitrepo import git, make_repo
from orchestration import SKIP, always, decide, items_in, plan_text
from test_engine import (
    CHECK_SCRIPT,
    add,
    asks,
    commits,
    last_reason,
    notes,
    reasons,
    run_cli,
    run_engine,
    setup,
    sleeper,
    steps_text,
    task_state,
    tick_until_working,
    verdict,
    write_config,
)


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo", {"check.py": CHECK_SCRIPT, "failing.txt": "t_old"})


@pytest.fixture
def home(tmp_path, repo):
    workspace = tmp_path / "home"
    Store.create(workspace).close()
    write_config(workspace, repo)
    return workspace


def done_items(home, task_id, kind=None):
    with Store.open(home) as store:
        items = store.decisions("done", task_id)
    return [item for item in items if kind is None or item.kind == kind]


def events(home, task_id) -> list[str]:
    with Store.open(home) as store:
        return [e.message for e in store.events(task_id)]


def lead_of(runner_setup) -> FakeRunner:
    return runner_setup.runners["lead-tool"]


def plans(choose_plan):
    """A chooser that writes plans with `choose_plan(task_id, prompt)`, and answers anything
    else with the default."""

    def choose(task_id, choices, prompt):
        if "plan" in choices:
            text = choose_plan(task_id, prompt)
            return None if text is None else ("plan", text)
        return None

    return choose


# --- planning --------------------------------------------------------------------------------


def test_the_orchestrator_plans_in_a_throwaway_copy(home):
    task_id = add(home)
    runner_setup, worker, _ = setup([commits({"a.txt": "a"})], [verdict()])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    [call] = lead_of(runner_setup).requests
    assert call.workdir.name == "orchestrator-1"
    assert items_in(call.prompt) == [(task_id, ["plan", "ask_you"])]
    assert "## The plan format" in call.prompt
    plan = (home / "tasks" / task_id / "plan.md").read_text()
    assert plan.startswith(f"## Goal\nDo {task_id}.")
    assert "## Steps\n1. Make the change." in worker.requests[0].prompt  # the worker gets it
    assert list((home / "worktrees").iterdir()) == []  # the throwaway copy is gone
    assert (home / "tasks" / task_id / "runs" / "0001-orchestrator.log").is_file()
    [item] = done_items(home, task_id)
    assert (item.kind, item.outcome) == ("plan", "plan: ## Goal")
    decided = (home / "tasks" / task_id / "decisions.md").read_text()
    assert "plan (plan)\n\n(the new plan is in plan.md)" in decided


def test_the_orchestrator_sets_the_risk_level_when_you_didnt(home):
    task_id = add(home)
    low = plans(lambda task_id, prompt: plan_text(task_id, prompt, risk="low"))
    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})], [verdict()], orchestrator_default=decide(low)
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    with Store.open(home) as store:
        assert store.get_task(task_id).risk == "low"
    assert any("set by the orchestrator while planning" in m for m in events(home, task_id))


def test_the_orchestrator_may_raise_the_risk_level(home, run):
    task_id = add(home, risk="normal")
    high = plans(lambda task_id, prompt: plan_text(task_id, prompt, risk="high"))
    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})], [verdict()], orchestrator_default=decide(high)
    )
    run_engine(home, runner_setup)
    with Store.open(home) as store:
        assert store.get_task(task_id).risk == "high"
    assert any("raised from normal by the orchestrator" in m for m in events(home, task_id))
    assert task_state(home, task_id) == "awaiting_signoff"  # high risk: you sign it off
    code, _, _ = run_cli(home, run, "signoff", task_id)
    assert code == 0
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"


def test_the_orchestrator_may_not_lower_your_risk_level(home):
    task_id = add(home, risk="normal")
    low = plans(lambda task_id, prompt: plan_text(task_id, prompt, risk="low"))
    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})], [verdict()], orchestrator_default=decide(low)
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    with Store.open(home) as store:
        assert store.get_task(task_id).risk == "normal"
    assert any("the level stays normal" in m for m in events(home, task_id))
    plan = (home / "tasks" / task_id / "plan.md").read_text()
    assert "## Risk\nnormal\n" in plan  # the plan says the level the task really has


def test_a_high_risk_plan_needs_a_risks_section(home):
    task_id = add(home)

    def no_risks(task_id, prompt):
        text = plan_text(task_id, prompt, risk="high")
        return text.split("## Risks")[0]

    runner_setup, *_ = setup([], [], orchestrator_default=decide(plans(no_risks)))
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id).startswith(
        "the plan check failed again after the orchestrator fixed the plan:"
    )
    assert "Risks" in last_reason(home, task_id)
    [fix] = done_items(home, task_id, "plan_fix")
    assert "Risks" in fix.detail


def test_an_incomplete_plan_goes_back_once_to_be_fixed(home):
    task_id = add(home)

    def first_without_steps(task_id, prompt):
        text = plan_text(task_id, prompt)
        if "didn't pass the plan check" in prompt:
            return text
        return text.replace("## Steps\n1. Make the change.\n2. Test it.\n", "")

    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})],
        [verdict()],
        orchestrator_default=decide(plans(first_without_steps)),
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    calls = lead_of(runner_setup).requests
    assert len(calls) == 2
    assert "## PLAN YOU WROTE" in calls[1].prompt or "PLAN YOU WROTE" in calls[1].prompt
    folder = home / "tasks" / task_id
    assert (folder / "plan-1.md").is_file()  # the first plan is kept
    assert "## Steps" in (folder / "plan.md").read_text()


def test_the_orchestrator_can_ask_you_before_planning(home, run):
    task_id = add(home)
    asked = {"done": False}

    def ask_first(task_id, choices, prompt):
        if "plan" in choices and not asked["done"]:
            asked["done"] = True
            return "ask_you", "Which file should say hello?"
        return None

    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})], [verdict()], orchestrator_default=decide(ask_first)
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id).startswith(
        "the orchestrator needs answers before it can plan the task:\nWhich file should say hello?"
    )
    code, _, _ = run_cli(home, run, "answer", task_id, "--text", "a.txt")
    assert code == 0
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    second = lead_of(runner_setup).requests[1].prompt
    assert "Which file should say hello?" in second
    assert "a.txt" in second  # your answer reaches the orchestrator


# --- failures (SPEC.md 6.7) ------------------------------------------------------------------


def twice_failed(orchestrator, third=None):
    """A worker whose work fails the verifier twice, and an orchestrator deciding what next."""
    fail = verdict("fail", met=False)
    workers = [commits({"a.txt": "1"}), commits({"a.txt": "2"})] + ([third] if third else [])
    verdicts = [fail, fail] + ([verdict()] if third else [])
    return setup(workers, verdicts, orchestrator_default=decide(orchestrator))


def test_the_orchestrator_retries_with_guidance(home):
    task_id = add(home)
    runner_setup, worker, _ = twice_failed(
        always("retry", "Write 3 into a.txt."), third=commits({"a.txt": "3"})
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 3
    assert "Write 3 into a.txt." in worker.requests[2].prompt
    [item] = done_items(home, task_id, "failure")
    assert item.outcome == "retry: Write 3 into a.txt."
    assert "the orchestrator decided: retry with guidance" in reasons(home, task_id)


def test_the_orchestrator_can_replan(home):
    task_id = add(home)

    def replan(task_id, choices, prompt):
        if "replan" in choices:
            return "replan", plan_text(task_id, prompt).replace("Make the change.", "Start over.")
        return None

    runner_setup, worker, _ = twice_failed(replan, third=commits({"a.txt": "3"}))
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    folder = home / "tasks" / task_id
    assert "Start over." in (folder / "plan.md").read_text()
    assert "Start over." not in (folder / "plan-1.md").read_text()
    assert "Start over." in worker.requests[2].prompt
    assert "the orchestrator decided: re-plan" in reasons(home, task_id)


def test_the_orchestrator_can_switch_to_the_fallback_runner(home):
    task_id = add(home)
    runner_setup, worker, _ = twice_failed(always("switch_runner", "Try another tool."), third=None)
    runner_setup.runners["verifier-tool"].replies.append(verdict())
    fallback = FakeRunner("other-tool", [commits({"a.txt": "3"})])
    runner_setup.runners["other-tool"] = fallback
    runner_setup.roles["worker_fallback"] = "other-tool"
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 2
    assert len(fallback.requests) == 1
    assert "Try another tool." in fallback.requests[0].prompt
    assert "the orchestrator decided: switch the worker to other-tool" in reasons(home, task_id)
    with Store.open(home) as store:
        assert store.worker_runner(task_id) == "other-tool"
    failure_prompt = lead_of(runner_setup).requests[1].prompt
    assert "`switch_runner`: hand the task to another AI tool (other-tool)" in failure_prompt


def test_without_a_fallback_runner_switching_is_not_offered(home):
    task_id = add(home)

    def insists(task_id, choices, prompt):
        if "escalate" in choices:
            assert "switch_runner" not in choices
            return "switch_runner", "Try another tool."  # chosen anyway
        return None

    runner_setup, worker, _ = twice_failed(insists, third=commits({"a.txt": "3"}))
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 3
    assert any(
        r.startswith("the orchestrator chose another runner, but there's none to switch to")
        for r in reasons(home, task_id)
    )


def test_attempts_still_run_out_whatever_the_orchestrator_says(home, repo):
    write_config(home, repo, limits="max_worker_attempts = 2")
    task_id = add(home)
    runner_setup, worker, _ = twice_failed(always("retry", "Again."))
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id).endswith("; the worker has used up its attempts (2 of 2)")
    assert len(lead_of(runner_setup).requests) == 1  # only the plan: no decision was needed


# --- check-ins and stalls (SPEC.md 6.6) ------------------------------------------------------


def slow(reply: FakeReply, seconds: float) -> FakeReply:
    return dataclasses.replace(reply, duration_s=seconds)


def test_a_long_running_worker_gets_a_checkin(home):
    task_id = add(home)
    clock = FakeClock()
    runner_setup, worker, _ = setup(
        [slow(commits({"a.txt": "a"}), 40 * 60)], [verdict()], clock=clock
    )
    run_engine(home, runner_setup, clock=clock, poll_s=60)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 1  # it carried on
    [item] = done_items(home, task_id, "checkin")
    assert item.detail == "the worker has run 30 minutes"
    assert item.outcome == "continue"
    assert "the orchestrator says the worker carries on" in notes(home, task_id)
    [_, call] = lead_of(runner_setup).requests
    assert items_in(call.prompt) == [(task_id, ["continue", "restart", "stop"])]
    assert "THE WORKER'S PROGRESS NOTES" in call.prompt


def test_a_checkin_can_restart_the_worker_with_guidance(home):
    task_id = add(home)
    clock = FakeClock()
    restart = always("restart", "You're going the wrong way: only touch a.txt.")
    runner_setup, worker, _ = setup(
        [FakeReply(output="busy", hang=True), commits({"a.txt": "a"})],
        [verdict()],
        clock=clock,
        orchestrator_default=decide(restart),
    )
    run_engine(home, runner_setup, clock=clock, poll_s=60)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 2
    assert "only touch a.txt" in worker.requests[1].prompt
    with Store.open(home) as store:
        assert store.worker_attempts(task_id, NOT_AN_ATTEMPT) == 2  # the restart is an attempt


def test_a_stalled_worker_can_be_left_to_carry_on(home):
    task_id = add(home)
    clock = FakeClock()
    quiet = dataclasses.replace(commits({"a.txt": "a"}), quiet_after_s=60, duration_s=20 * 60)
    runner_setup, worker, _ = setup([quiet], [verdict()], clock=clock)
    run_engine(home, runner_setup, clock=clock, poll_s=30)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 1
    [item] = done_items(home, task_id, "stalled")
    assert item.outcome == "continue"


def test_a_checkin_skipped_when_the_orchestrator_is_paused(home):
    task_id = add(home)
    clock = FakeClock()
    runner_setup, worker, _ = setup(
        [slow(commits({"a.txt": "a"}), 40 * 60)], [verdict()], clock=clock
    )
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0, clock=clock)
        tick_until_working(engine, task_id)
        store.pause_runner("lead-tool", "its login expired")
        engine.run_until_idle(poll_s=60, sleep=sleeper(clock))
    assert task_state(home, task_id) == "done"  # the worker carried on
    assert any(
        n.startswith("check-in skipped: the orchestrator's runner") for n in notes(home, task_id)
    )


# --- when the orchestrator itself fails ------------------------------------------------------


def test_a_crashed_orchestrator_is_tried_again_once(home):
    task_id = add(home)
    clock = FakeClock()
    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})],
        [verdict()],
        clock=clock,
        orchestrator_replies=[FakeReply(output="boom", exit_code=1)],
    )
    engine = run_engine(home, runner_setup, clock=clock)
    assert task_state(home, task_id) == "done"
    assert len(lead_of(runner_setup).requests) == 2
    retried = "the orchestrator failed; trying again in 1 min (the tool stopped with an error"
    assert f"{retried} (exit code 1))" in steps_text(engine)


def test_an_orchestrator_that_crashes_twice_sends_its_tasks_to_you(home):
    task_id = add(home)
    clock = FakeClock()
    crash = FakeReply(output="boom", exit_code=1)
    runner_setup, worker, _ = setup([], [], clock=clock, orchestrator_replies=[crash, crash])
    run_engine(home, runner_setup, clock=clock)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id) == (
        "the orchestrator failed twice in a row: the tool stopped with an error (exit code 1):"
        + "\nboom"
    )
    assert worker.requests == []  # planning is never skipped
    with Store.open(home) as store:
        assert [d.status for d in store.decisions(task_id=task_id)] == ["dropped"]


def test_an_unusable_decision_is_asked_for_again_then_goes_to_you(home):
    task_id = add(home)
    runner_setup, *_ = setup(
        [], [], orchestrator_default=decide(lambda task_id, choices, prompt: SKIP)
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id) == (
        "the orchestrator gave no usable decision, 2 times: the orchestrator wrote no decision "
        "for it"
    )
    assert len(lead_of(runner_setup).requests) == 2


def test_a_paused_orchestrator_sends_its_items_to_you(home):
    task_id = add(home)
    runner_setup, *_ = setup([commits({"a.txt": "a"})], [verdict()])
    with Store.open(home) as store:
        store.set_state(task_id, "preflight", "checking")
        store.set_state(task_id, "planning", "ready")
        store.add_decision(task_id, "plan", "")
        store.pause_runner("lead-tool", "its login expired")
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id) == (
        "the orchestrator's runner lead-tool is paused: its login expired. Fix it, then "
        f"`ai-taskyard retry {task_id}`."
    )
    assert lead_of(runner_setup).requests == []


def test_items_that_wait_too_long_go_to_you(home):
    task_id = add(home)
    with Store.open(home) as store:
        store.set_state(task_id, "preflight", "checking")
        store.set_state(task_id, "planning", "ready")
        store.add_decision(task_id, "plan", "")
        long_ago = (now() - timedelta(minutes=61)).isoformat()
        store._db.execute("UPDATE decisions SET created = ?", (long_ago,))
        store._db.commit()
    runner_setup, *_ = setup()
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id) == (
        "it waited over 60 minutes for the orchestrator (decision_wait_minutes)"
    )
    assert lead_of(runner_setup).requests == []


def test_one_call_decides_for_several_tasks(home, repo):
    write_config(home, repo, limits="max_workers = 3\ndecision_batch = 2")
    ids = [add(home, f"Task {n}") for n in range(3)]
    runner_setup, *_ = setup([commits({f"{n}.txt": "x"}) for n in range(3)], [verdict()] * 3)
    run_engine(home, runner_setup)
    assert [task_state(home, task_id) for task_id in ids] == ["done"] * 3
    calls = lead_of(runner_setup).requests
    assert [[task for task, _ in items_in(c.prompt)] for c in calls] == [ids[:2], ids[2:]]


# --- child tasks (SPEC.md 6.4) ---------------------------------------------------------------

CHILDREN = """
## Child tasks
### Add a.txt
Write a.txt.

Done when:
- a.txt exists

### Add b.txt
Write b.txt next to a.txt.

Done when:
- b.txt exists
"""


def splits(parent: str):
    """Plans that split `parent` into two child tasks; other tasks get an ordinary plan."""
    return plans(
        lambda task_id, prompt: plan_text(
            task_id, prompt, extra=CHILDREN if task_id == parent else ""
        )
    )


def test_a_task_split_into_child_tasks(home, repo, run):
    parent = add(home)
    runner_setup, worker, verifier = setup(
        [commits({"a.txt": "a"}), commits({"b.txt": "b"})],
        [verdict()] * 3,
        orchestrator_default=decide(splits(parent)),
    )
    run_engine(home, runner_setup)
    with Store.open(home) as store:
        children = store.children(parent)
    first, second = (child.id for child in children)
    assert [child.title for child in children] == ["Add a.txt", "Add b.txt"]
    assert [task_state(home, t) for t in (first, second, parent)] == ["done"] * 3
    assert len(worker.requests) == 2  # the parent's own worker never runs
    assert len(verifier.requests) == 3  # each child, then the whole change
    # The second child built on the first; the parent's branch has both.
    assert git("show", f"ai-taskyard/{second}:a.txt", cwd=repo) == "a"
    assert git("show", f"ai-taskyard/{parent}:a.txt", cwd=repo) == "a"
    assert git("show", f"ai-taskyard/{parent}:b.txt", cwd=repo) == "b"
    report = (home / "tasks" / parent / "report.md").read_text()
    assert f"## {first}: Add a.txt" in report
    assert f"## {second}: Add b.txt" in report
    assert any(
        r.startswith(f"split into 2 child tasks ({first}, {second})") for r in reasons(home, parent)
    )
    # Each child's own "done when" comes from the parent's plan.
    child_plan = lead_of(runner_setup).requests[1].prompt
    assert "- a.txt exists" in child_plan
    assert f"This is child task 1 of 2 of {parent}" in child_plan
    _, out, _ = run_cli(home, run, "show", parent)
    assert f"Children: {first} (done), {second} (done)" in out
    _, out, _ = run_cli(home, run, "show", second)
    assert f"Parent:   {parent}" in out


def test_a_child_task_cant_be_split_again(home):
    parent = add(home)

    def always_split(task_id, prompt):
        return plan_text(task_id, prompt, extra=CHILDREN)

    runner_setup, *_ = setup([], [], orchestrator_default=decide(plans(always_split)))
    run_engine(home, runner_setup)
    with Store.open(home) as store:
        first = store.children(parent)[0].id
    assert task_state(home, first) == "needs_you"
    assert "it is a child task, or it was split already" in last_reason(home, first)
    assert task_state(home, parent) == "working"  # it waits for you to see to its child
    with Store.open(home) as store:
        assert free_slots(store, load_config(home)) == 2


def test_cancelling_a_parent_cancels_its_children(home, run):
    parent = add(home)
    runner_setup, *_ = setup(
        [FakeReply(output="busy", hang=True)], [], orchestrator_default=decide(splits(parent))
    )
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        for _ in range(50):
            engine.tick()
            if store.children(parent) and engine.jobs:
                break
        first, second = (child.id for child in store.children(parent))
        code, out, _ = run_cli(home, run, "cancel", parent)
        assert code == 0
        assert f"Its child tasks too: {first}, {second}." in out
        engine.tick()
        assert engine.jobs == {}
        engine.stop_all("test over")
    assert [task_state(home, t) for t in (parent, first, second)] == ["cancelled"] * 3


def test_stop_and_retry_carry_through_to_child_tasks(home, run):
    parent = add(home)
    runner_setup, *_ = setup(
        [FakeReply(output="busy", hang=True), commits({"a.txt": "a"}), commits({"b.txt": "b"})],
        [verdict()] * 3,
        orchestrator_default=decide(splits(parent)),
    )
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        for _ in range(50):
            engine.tick()
            if store.children(parent) and engine.jobs:
                break
        first, second = (child.id for child in store.children(parent))
        code, out, _ = run_cli(home, run, "stop", parent)
        assert code == 0
        assert f"Its child tasks too: {first}." in out  # the second hasn't started
        engine.tick()
        assert engine.jobs == {}
    assert task_state(home, first) == "needs_you"
    code, out, _ = run_cli(home, run, "retry", parent)
    assert code == 0
    assert f"Its child tasks too: {first}." in out
    run_engine(home, runner_setup)
    assert [task_state(home, t) for t in (first, second, parent)] == ["done"] * 3


def test_failing_a_child_task_brings_its_parent_to_you(home, run):
    parent = add(home)

    def always_split(task_id, prompt):
        return plan_text(task_id, prompt, extra=CHILDREN)

    runner_setup, *_ = setup([], [], orchestrator_default=decide(plans(always_split)))
    run_engine(home, runner_setup)
    with Store.open(home) as store:
        first, second = (child.id for child in store.children(parent))
    assert task_state(home, first) == "needs_you"  # it can't be split again
    code, _, _ = run_cli(home, run, "fail", first, "--reason", "the split was wrong")
    assert code == 0
    run_engine(home, runner_setup)
    assert task_state(home, parent) == "needs_you"
    assert last_reason(home, parent).startswith(
        f"its child task {first} is failed, so it can't go on"
    )
    code, _, _ = run_cli(home, run, "fail", parent)
    assert code == 0
    assert [task_state(home, t) for t in (parent, first, second)] == ["failed", "failed", "new"]


# --- restarts -------------------------------------------------------------------------------


def test_a_restart_during_an_orchestrator_call_asks_again(home):
    task_id = add(home)
    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})],
        [verdict()],
        orchestrator_replies=[FakeReply(output="thinking", hang=True)],
    )
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        for _ in range(20):
            engine.tick()
            if engine.call is not None:
                break
        assert engine.call is not None
        # the process dies here: no stop, no clean-up
    engine = run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert len(lead_of(runner_setup).requests) == 2
    assert (
        "interrupted: AI Taskyard stopped while the orchestrator was deciding for it; it's asked "
        "again" in notes(home, task_id)
    )
    with Store.open(home) as store:
        kinds = store._db.execute(
            "SELECT failure_kind FROM runs WHERE role = 'orchestrator' ORDER BY seq"
        ).fetchall()
    assert [k[0] for k in kinds] == ["interrupted", None]
    assert list((home / "worktrees").iterdir()) == []  # the abandoned copy is gone


# --- the `answer` command --------------------------------------------------------------------


def test_answer_needs_an_open_question(home, run):
    task_id = add(home)
    code, _, err = run_cli(home, run, "answer", task_id, "--text", "yes")
    assert code == 1
    assert f"{task_id} is queued; `answer` works on a task waiting for your answer" in err
    with Store.open(home) as store:
        store.set_state(task_id, "preflight", "checking")
        store.set_state(task_id, "needs_you", "stopped by you")
    code, _, err = run_cli(home, run, "answer", task_id, "--text", "yes")
    assert code == 1
    assert f"{task_id} has no open question" in err


def test_answer_from_a_file(home, run, tmp_path):
    task_id = add(home)
    runner_setup, *_ = setup(
        [asks(), commits({"a.txt": "a"})],
        [verdict()],
        orchestrator_default=decide(
            lambda t, choices, p: ("ask_you", "Which file?") if "answer" in choices else None
        ),
    )
    run_engine(home, runner_setup)
    answer = tmp_path / "answer.md"
    answer.write_text("Use a.txt.\nNothing else.\n", encoding="utf-8")
    code, _, _ = run_cli(home, run, "answer", task_id, "--file", str(answer))
    assert code == 0
    questions = (home / "tasks" / task_id / "questions.md").read_text()
    assert "Use a.txt.\nNothing else." in questions
    assert last_reason(home, task_id) == "answered by you: Use a.txt."


def test_an_empty_answer_is_refused(home, run):
    task_id = add(home)
    code, _, err = run_cli(home, run, "answer", task_id, "--text", "   ")
    assert code == 1
    assert "the answer is empty" in err


KEY = "AKIA" + "ABCDEFGHIJKLMNOP"  # built from pieces so this file holds no real-looking key


def test_child_tasks_start_from_work_that_passed_the_evidence_check(home, repo):
    """Security audit F-18: children started from the parent's branch as it was, holding a
    change the evidence check had turned down, and their own checks never saw it."""
    parent = add(home)

    def split_on_failure(task_id, choices, prompt):
        if "replan" in choices and task_id == parent:
            return "replan", plan_text(task_id, prompt, extra=CHILDREN)
        return None

    runner_setup, worker, verifier = setup(
        [
            commits({"config.py": f"KEY = '{KEY}'\n"}),
            commits({"other.txt": "still has the key"}),
            commits({"a.txt": "a"}),
            commits({"b.txt": "b"}),
        ],
        [verdict()] * 3,
        orchestrator_default=decide(split_on_failure),
    )
    run_engine(home, runner_setup)
    with Store.open(home) as store:
        first, second = (child.id for child in store.children(parent))
    assert [task_state(home, t) for t in (first, second, parent)] == ["done"] * 3
    for task_id in (first, second, parent):
        files = git("ls-tree", "-r", "--name-only", f"ai-taskyard/{task_id}", cwd=repo).split()
        assert "config.py" not in files and "other.txt" not in files
        log = git("log", "-p", f"main..ai-taskyard/{task_id}", cwd=repo)
        assert KEY not in log
    assert git("show", f"ai-taskyard/{parent}:b.txt", cwd=repo) == "b"
    assert any("are left out (they end at" in note for note in notes(home, parent))
