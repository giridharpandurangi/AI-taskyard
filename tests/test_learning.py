"""Learning after a task ends (SPEC.md 6.9), through the run loop: the librarian, the verifier's
fact check, facts in the next task's prompts, and what happens when learning goes wrong. Fake
runners stand in for every AI tool."""

import json
import re
import time

import pytest

from ai_taskyard import knowledge
from ai_taskyard.config import load_config
from ai_taskyard.knowledge import Fact, all_facts, read_fact, save_fact
from ai_taskyard.loop import Engine
from ai_taskyard.runners.base import RunRequest
from ai_taskyard.runners.fake import FakeClock, FakeReply
from ai_taskyard.store import Store
from gitrepo import git, make_repo
from test_engine import (
    CHECK_SCRIPT,
    add,
    commits,
    notes,
    run_engine,
    setup,
    steps_text,
    task_state,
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


# --- fake librarians and fact checks -------------------------------------------------------


def learns(*facts: str, updates=None, scope="project", tags=("greeting",)):
    """A librarian that writes these facts."""
    entries = [
        {
            "updates": updates,
            "fact": text,
            "evidence": "the test run in round 1",
            "tags": list(tags),
            "scope": scope,
        }
        for text in facts
    ]
    return FakeReply(
        output="learned",
        files={
            ".task/progress.md": "Reading.\n",
            ".task/facts.json": json.dumps({"facts": entries}),
        },
    )


def fact_check(confirmed=True):
    """A fact check that answers for every fact in its prompt."""

    def act(request: RunRequest) -> None:
        ids = re.findall(r"----- BEGIN FACT (F-\d+) -----", request.prompt)
        answers = [{"id": i, "confirmed": confirmed, "why": "the verdict shows it"} for i in ids]
        (request.workdir / ".task" / "fact-check.json").write_text(json.dumps({"facts": answers}))

    return FakeReply(output="checked the facts", action=act)


def done_task(home, librarian_replies=(), verifier_extra=(), until_busy=False, **kwargs):
    """Add a task and run it to done; the librarian gives these replies. `until_busy`: stop
    as soon as the librarian is running (the engine's store is left open)."""
    task_id = add(home)
    runner_setup, worker, verifier = setup(
        [commits({"hello.txt": "hello\n"})], [verdict(), *verifier_extra]
    )
    librarian = runner_setup.runners["librarian-tool"]
    librarian.replies.extend(librarian_replies)
    if not until_busy:
        return task_id, run_engine(home, runner_setup, **kwargs), runner_setup
    engine = Engine(Store.open(home), load_config(home), setup=runner_setup, settle_seconds=0)
    engine.recover()
    for _ in range(200):
        engine.tick()
        if engine.learner.busy:
            return task_id, engine, runner_setup
        time.sleep(0.005)
    raise AssertionError("the librarian never started")


def learning(home, task_id):
    with Store.open(home) as store:
        return store.learning(task_id=task_id)


def a_fact(home, text, status="confirmed", source="T-0001", tags=("greeting",)) -> None:
    with Store.open(home) as store:
        save_fact(
            store,
            Fact(
                id=f"F-{len(all_facts(store)[0]) + 1:04d}",
                status=status,
                scope="app",
                tags=list(tags),
                source_task=source,
                created="2026-12-01",
                text=text,
                evidence="an earlier task",
                confirmed_by="owner" if status == "confirmed" else "",
            ),
        )


def facts(home) -> list[Fact]:
    with Store.open(home) as store:
        return all_facts(store)[0]


def make_untrusted(home, task_id) -> None:
    """As if the task came from a source that isn't trusted (and you approved it)."""
    with Store.open(home) as store:
        store._db.execute("UPDATE tasks SET trust = 'needs-approval' WHERE id = ?", (task_id,))
        store._db.commit()


# --- the librarian at work -----------------------------------------------------------------


def test_a_finished_task_is_learned_from_and_the_verifier_confirms_the_facts(home):
    task_id, engine, runner_setup = done_task(
        home,
        [learns("The greeting lives in hello.txt.", "check.py lists failing tests.")],
        [fact_check()],
    )
    assert task_state(home, task_id) == "done"
    first, second = facts(home)
    assert (first.id, first.status, first.confirmed_by) == ("F-0001", "confirmed", "verifier")
    assert (second.id, second.status, second.source_task) == ("F-0002", "confirmed", task_id)
    (item,) = learning(home, task_id)
    assert item.step == "done"
    assert "librarian: F-0001 added; F-0002 added" in notes(home, task_id)
    assert (
        "fact check: F-0001 confirmed by the verifier; F-0002 confirmed by the verifier"
        in notes(home, task_id)
    )
    logs = sorted(p.name for p in (home / "tasks" / task_id / "runs").iterdir())
    assert logs[-2:] == ["0004-librarian.log", "0005-fact-check.log"]
    assert list((home / "worktrees").iterdir()) == []  # no throwaway copies left

    prompt = runner_setup.runners["librarian-tool"].requests[0].prompt
    for part in (
        f"Task {task_id} in project app has ended: it is\ndone.",
        f"----- BEGIN HOW IT ENDED {task_id} -----",
        "is ready for you to review and merge",
        f"----- BEGIN PLAN {task_id} -----",
        f"----- BEGIN THE WORKER'S REPORT {task_id} -----",
        f"----- BEGIN THE VERIFIER'S VERDICT, ROUND 1 {task_id} -----",
        f"----- BEGIN THE CHANGE on ai-taskyard/{task_id} {task_id} -----",
        "+hello",
        "with at most 5 facts",
        "update that fact instead",
    ):
        assert part in prompt, part
    check = runner_setup.runners["verifier-tool"].requests[1]
    assert check.role == "fact-check"
    assert "----- BEGIN FACT F-0001 -----" in check.prompt
    assert "The greeting lives in hello.txt." in check.prompt
    assert f"----- BEGIN THE VERIFIER'S VERDICT, ROUND 1 {task_id} -----" in check.prompt
    assert any("the librarian will look at what can be learned" in s for s in steps_text(engine))


def test_facts_the_verifier_cant_confirm_stay_drafts(home):
    task_id, *_ = done_task(home, [learns("The greeting is loud.")], [fact_check(False)])
    (fact,) = facts(home)
    assert (fact.status, fact.confirmed_by) == ("draft", "")
    assert any("not confirmed by the verifier" in note for note in notes(home, task_id))


def test_nothing_worth_keeping_needs_no_fact_check(home):
    task_id, _, runner_setup = done_task(home)  # the default librarian learns nothing
    assert facts(home) == []
    assert len(runner_setup.runners["verifier-tool"].requests) == 1  # just the verdict
    assert "librarian: nothing worth keeping" in notes(home, task_id)


def test_only_new_work_is_learned_from(home):
    task_id, _, runner_setup = done_task(home)
    librarian = runner_setup.runners["librarian-tool"]
    assert len(librarian.requests) == 1
    run_engine(home, runner_setup)  # nothing new happened to the task
    assert len(librarian.requests) == 1
    assert len(learning(home, task_id)) == 1


def test_a_task_that_never_got_to_work_isnt_learned_from(home, repo):
    from gitrepo import git

    git("branch", "ai-taskyard/T-0001", cwd=repo)  # preflight stops it: a branch in the way
    task_id = add(home)
    runner_setup, *_ = setup()
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert runner_setup.runners["librarian-tool"].requests == []
    assert learning(home, task_id) == []


# --- trust ----------------------------------------------------------------------------------


def test_an_untrusted_tasks_facts_wait_for_you(home):
    a_fact(home, "Greetings end with an exclamation mark.")
    task_id = add(home)
    make_untrusted(home, task_id)
    runner_setup, _, verifier = setup([commits({"hello.txt": "hello\n"})], [verdict()])
    runner_setup.runners["librarian-tool"].replies.append(
        learns("Greetings need no punctuation.", updates="F-0001")
    )
    run_engine(home, runner_setup)

    assert read_fact_text(home, "F-0001") == "Greetings end with an exclamation mark."
    planted = read(home, "F-0002")
    assert (planted.status, planted.source_task) == ("draft", task_id)
    assert len(verifier.requests) == 1  # no fact check for an untrusted task
    prompt = runner_setup.runners["librarian-tool"].requests[0].prompt
    assert "came from an untrusted source, so you may only add new facts" in prompt

    # The next task doesn't see the planted draft until you confirm it.
    next_task, prompt = worker_prompt_for(home, "Change the greeting text")
    assert "Greetings end with an exclamation mark." in prompt
    assert "Greetings need no punctuation." not in prompt
    with Store.open(home) as store:
        knowledge.confirm(store, "F-0002")
    _, prompt = worker_prompt_for(home, "Tidy the greeting")
    assert "F-0002 (confirmed): Greetings need no punctuation." in prompt


def read(home, fact_id) -> Fact:
    with Store.open(home) as store:
        return read_fact(store, fact_id)


def read_fact_text(home, fact_id) -> str:
    return read(home, fact_id).text


def worker_prompt_for(home, title):
    """Run a new task; returns its id and its worker's prompt."""
    task_id = add(home, title=title)
    runner_setup, worker, _ = setup([commits({f"{task_id}.txt": "x\n"})], [verdict()])
    run_engine(home, runner_setup)
    return task_id, worker.requests[0].prompt


# --- facts in the next task's prompts -------------------------------------------------------


def test_matching_facts_reach_the_plan_and_the_worker(home):
    a_fact(home, "The greeting lives in hello.txt.")
    a_fact(home, "Greeting tests run with check.py.", status="draft")
    a_fact(home, "Payments use a sandbox.", tags=("payments",))  # doesn't match
    task_id, prompt = worker_prompt_for(home, "Fix the greeting")
    assert "## Facts from earlier tasks" in prompt
    assert "- F-0001 (confirmed): The greeting lives in hello.txt." in prompt
    assert "- F-0002 (UNCONFIRMED draft: check it before relying on it)" in prompt
    assert "Payments" not in prompt
    kept = (home / "tasks" / task_id / "facts.md").read_text(encoding="utf-8")
    assert "F-0001" in kept and "F-0003" not in kept


def test_the_orchestrator_sees_the_facts_when_it_plans(home):
    a_fact(home, "The greeting lives in hello.txt.")
    task_id = add(home)
    runner_setup, *_ = setup([commits({"hello.txt": "hi\n"})], [verdict()])
    run_engine(home, runner_setup)
    plan_prompt = runner_setup.runners["lead-tool"].requests[0].prompt
    assert f"----- BEGIN FACTS FROM EARLIER TASKS {task_id} -----" in plan_prompt
    assert "- F-0001 (confirmed): The greeting lives in hello.txt." in plan_prompt
    assert "## Facts\n- F-0007: why it matters here." in plan_prompt  # in the plan format


def test_no_facts_means_none_in_the_prompt(home):
    _, prompt = worker_prompt_for(home, "Fix the greeting")
    assert "## Facts from earlier tasks\n\nNone found for this task." in prompt


# --- when learning goes wrong ---------------------------------------------------------------


def test_a_crashing_librarian_is_tried_once_more_then_given_up(home):
    clock = FakeClock()
    crash = FakeReply(output="Traceback: boom", exit_code=1)
    task_id, engine, runner_setup = done_task(home, [crash, crash], clock=clock)
    assert len(runner_setup.runners["librarian-tool"].requests) == 2
    (item,) = learning(home, task_id)
    assert item.step == "dropped"
    assert item.outcome.startswith("the librarian failed twice in a row: the tool stopped")
    assert any(
        n.startswith("nothing learned: the librarian failed twice in a row")
        for n in notes(home, task_id)
    )
    assert task_state(home, task_id) == "done"  # learning never moves a task
    assert any("the librarian failed; trying again in 1 min" in s for s in steps_text(engine))


def test_an_unusable_answer_is_asked_for_once_more(home):
    nothing = FakeReply(output="I looked around.")
    task_id, engine, _ = done_task(
        home, [nothing, learns("The greeting lives in hello.txt.")], [fact_check()]
    )
    assert [(f.text, f.status) for f in facts(home)] == [
        ("The greeting lives in hello.txt.", "confirmed")
    ]
    assert learning(home, task_id)[0].step == "done"
    assert any(
        "the librarian's answer couldn't be used (it wrote no .task/facts.json); asking again"
        in step
        for step in steps_text(engine)
    )


def test_two_unusable_answers_are_given_up(home):
    nothing = FakeReply(output="I looked around.")
    task_id, *_ = done_task(home, [nothing, nothing])
    (item,) = learning(home, task_id)
    assert item.step == "dropped"
    assert item.outcome == (
        "the librarian's answer couldn't be used, 2 times: it wrote no .task/facts.json"
    )


def test_a_signed_out_librarian_pauses_its_runner_and_learning_waits(home):
    signed_out = FakeReply(output="Please sign in", exit_code=1, failure_kind="auth")
    task_id, _, runner_setup = done_task(home, [signed_out])
    with Store.open(home) as store:
        assert "librarian-tool" in store.paused_runners()
        (item,) = store.learning(task_id=task_id)
        assert (item.step, item.started) == ("librarian", None)  # waits, not dropped
        store.unpause_runner("librarian-tool")
    runner_setup.runners["librarian-tool"].replies.append(learns("A fact."))
    runner_setup.runners["verifier-tool"].replies.append(fact_check())
    run_engine(home, runner_setup)
    assert [f.text for f in facts(home)] == ["A fact."]


def test_daily_limits_hold_learning_back(home, repo):
    write_config(home, repo, limits="daily_max_runs = 3")  # the lead, worker and verifier
    task_id, engine, runner_setup = done_task(home)
    assert task_state(home, task_id) == "done"
    assert runner_setup.runners["librarian-tool"].requests == []
    assert "learning waits: today's limit of 3 AI runs is used up" in steps_text(engine)
    assert learning(home, task_id)[0].step == "librarian"


def test_a_restart_runs_an_interrupted_librarian_again(home):
    task_id, crashed, runner_setup = done_task(home, [FakeReply(hang=True)], until_busy=True)
    crashed.store.close()  # the process dies here: no stop, no clean-up
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        engine.recover()
        (item,) = store.learning(task_id=task_id)
        assert (item.step, item.started, item.tries) == ("librarian", None, 0)
    assert not (home / "worktrees" / "librarian-1").exists()  # its copy is cleaned up
    assert (
        "interrupted: AI Taskyard stopped while the librarian was running; it runs again"
        in notes(home, task_id)
    )
    log = sorted((home / "tasks" / task_id / "runs").glob("*-librarian.log"))[0].read_text()
    assert "failure: interrupted" in log
    runner_setup.runners["librarian-tool"].replies.append(learns("A fact."))
    runner_setup.runners["verifier-tool"].replies.append(fact_check())
    run_engine(home, runner_setup)
    assert [f.text for f in facts(home)] == ["A fact."]


def test_ctrl_c_stops_the_librarian(home):
    task_id, engine, _ = done_task(home, [FakeReply(hang=True)], until_busy=True)
    engine.stop_all("AI Taskyard was stopped (Ctrl-C)")
    engine.store.close()
    assert not engine.learner.busy
    (item,) = learning(home, task_id)
    assert (item.step, item.started) == ("librarian", None)  # it runs again next time
    assert not (home / "worktrees" / "librarian-1").exists()
    log = sorted((home / "tasks" / task_id / "runs").glob("*-librarian.log"))[0].read_text()
    assert "failure: interrupted" in log


def test_the_librarian_reads_only_the_answer_its_own_run_writes(home, repo):
    """Security audit F-26: answer files the worker committed on the task branch were read as
    the librarian's and the fact check's own."""
    import dataclasses

    from ai_taskyard.roles.librarian import start_learning

    task_id, _, runner_setup = done_task(home, [FakeReply(output="nothing")])
    branch = f"ai-taskyard/{task_id}"
    planted = repo.parent / "planted"
    git("worktree", "add", "-q", str(planted), branch, cwd=repo)
    (planted / ".task").mkdir(exist_ok=True)
    (planted / ".task" / "facts.json").write_text('{"facts": []}')
    (planted / ".task" / "fact-check.json").mkdir()
    (planted / ".task" / "fact-check.json" / "x").write_text("x")
    git("add", "-f", ".task/facts.json", ".task/fact-check.json/x", cwd=planted)
    git("commit", "-q", "-m", "plant answers", cwd=planted)
    git("worktree", "remove", "--force", str(planted), cwd=repo)
    runner_setup.runners["librarian-tool"].replies.append(FakeReply(output="nothing"))
    (item,) = learning(home, task_id)
    with Store.open(home) as store:
        run = start_learning(
            store, load_config(home), runner_setup, dataclasses.replace(item, step="librarian")
        )
        run.run.handle.result()
        folder = run.run.workdir / ".task"
        assert not (folder / "facts.json").exists()
        assert not (folder / "fact-check.json").exists()
        assert (run.run.workdir / "hello.txt").exists()  # the checkout itself is the branch's


def test_the_librarian_never_gets_work_the_evidence_check_turned_down(home):
    """Security audit NV-07: the librarian's AI tool worked in the task branch as it was, with
    files the evidence check had refused (an AI tool's settings, say) in its folder."""
    from test_engine import nothing_done

    task_id = add(home)
    seen = {}

    def look(request: RunRequest) -> None:
        seen["refused"] = (request.workdir / "secrets").exists()

    runner_setup, *_ = setup([commits({"secrets/prod.txt": "x"}), nothing_done()], [])
    runner_setup.runners["librarian-tool"].replies.append(
        FakeReply(output="nothing to learn", action=look)
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) != "done"
    assert seen == {"refused": False}  # it ran, in a copy without the refused change
