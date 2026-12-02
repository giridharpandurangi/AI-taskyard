"""The orchestrator role: its prompt, its throwaway copy of the code, and its decision files."""

import pytest

from ai_taskyard.config import load_config
from ai_taskyard.decisions import (
    CHECKIN,
    FAILURE,
    MODE_FAILURE,
    MODE_PLAN,
    MODE_RUNNING,
    PLAN,
    PLAN_FIX,
    QUESTION,
    STALLED,
    waiting_groups,
)
from ai_taskyard.intake.cli_input import add_from_cli
from ai_taskyard.roles.orchestrator import (
    call_path,
    finish_orchestrator,
    read_decision,
    start_orchestrator,
)
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import FailureKind
from ai_taskyard.runners.fake import FakeReply, FakeRunner
from ai_taskyard.store import Store
from gitrepo import make_repo
from orchestration import SKIP, always, criteria_for, decide, items_in

CONFIG = """\
[projects.app]
path = '{repo}'

[intake.cli]
trusted = true

[intake.folder]
enabled = false

[runners.lead]
type = "fake"

[runners.hands]
type = "fake"

[runners.spare]
type = "fake"

[roles]
orchestrator = "lead"
worker = "hands"
worker_fallback = "spare"
verifier = "hands"
librarian = "hands"
splitter = "hands"
"""


@pytest.fixture
def home(tmp_path):
    repo = make_repo(tmp_path / "repo", {"app.py": "print('hi')\n"})
    workspace = tmp_path / "home"
    Store.create(workspace).close()
    text = CONFIG.format(repo=repo.as_posix())
    (workspace / "config.toml").write_text(text, encoding="utf-8")
    return workspace


@pytest.fixture
def store(home):
    with Store.open(home) as opened:
        yield opened


def add(store, home, title="Greet people", **kwargs) -> str:
    return add_from_cli(store, load_config(home), title=title, project="app", **kwargs).id


def runners(*replies) -> tuple[RunnerSetup, FakeRunner]:
    lead = FakeRunner("lead", replies)
    setup = RunnerSetup(
        runners={"lead": lead, "hands": FakeRunner("hands"), "spare": FakeRunner("spare")},
        roles={"orchestrator": "lead", "worker": "hands", "worker_fallback": "spare"},
    )
    return setup, lead


def call(store, home, setup, number=1):
    groups = waiting_groups(store)
    started = start_orchestrator(store, load_config(home), setup, groups, number)
    return started, finish_orchestrator(store, started)


# --- reading decisions ---------------------------------------------------------------------------


def test_read_decision():
    decision, problem = read_decision("---\ndecision: Retry\n---\nTry the other file.\n", "failure")
    assert (decision.choice, decision.text, problem) == ("retry", "Try the other file.", "")
    decision, _ = read_decision("---\ndecision: switch runner\n---\nGo.\n", MODE_FAILURE)
    assert decision.choice == "switch_runner"
    decision, _ = read_decision("---\ndecision: continue\n---\n", MODE_RUNNING)
    assert decision.choice == "continue" and decision.text == ""


@pytest.mark.parametrize(
    ("text", "mode", "problem"),
    [
        ("", MODE_PLAN, "the orchestrator wrote no decision for it"),
        ("just a plan", MODE_PLAN, 'needs "decision:" set to one of: plan, ask_you'),
        ("---\ndecision: retry\n---\nx", MODE_PLAN, "one of: plan, ask_you"),
        ("---\ndecision: plan\n---\n\n", MODE_PLAN, "says plan but gives no text"),
        ("---\n: [\n---\nx", MODE_PLAN, "can't be read"),
    ],
)
def test_unusable_decisions(text, mode, problem):
    decision, found = read_decision(text, mode)
    assert decision is None
    assert problem in found


def test_secrets_are_kept_out_of_decisions():
    key = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4"
    decision, _ = read_decision(f"---\ndecision: answer\n---\nUse {key}\n", "question")
    assert key not in decision.text


# --- a call --------------------------------------------------------------------------------------


def test_a_call_plans_a_batch_in_a_throwaway_copy(store, home):
    first = add(store, home, file=None)
    second = add(store, home, "Say goodbye")
    store.add_decision(first, PLAN, "")
    store.add_decision(second, PLAN, "")
    setup, lead = runners(decide())
    started, outcome = call(store, home, setup)

    request = lead.requests[0]
    assert request.role == "orchestrator"
    assert request.workdir == call_path(store, 1)
    assert (request.workdir / "app.py").exists() is False  # removed after the call
    assert not call_path(store, 1).exists()
    assert [task for task, _ in items_in(request.prompt)] == [first, second]
    assert "## The plan format" in request.prompt
    assert set(outcome.decisions) == {first, second}
    assert outcome.decisions[first].choice == "plan"
    assert outcome.problems == {}
    # One run, counted once; its log in each task's folder.
    assert store.usage_on(started.run.started.date()).runs == 1
    for task in (first, second):
        logs = list((store.task_dir(task) / "runs").glob("*-orchestrator.log"))
        assert len(logs) == 1
        assert f"tasks: {first}, {second}" in logs[0].read_text(encoding="utf-8")


def test_the_prompt_gives_the_owners_criteria_and_the_risk_rule(store, home, tmp_path):
    details = tmp_path / "task.md"
    details.write_text("Say hello.\n\n## Done when\n- hello.txt says hello\n", encoding="utf-8")
    task = add(store, home, file=details, risk="high")
    store.add_decision(task, PLAN, "")
    setup, lead = runners(decide())
    call(store, home, setup)
    prompt = lead.requests[0].prompt
    assert criteria_for(task, prompt) == ["hello.txt says hello"]
    assert "Risk: high, set already. You may raise it, never lower it." in prompt
    assert "you may split it into 2 to 3 child tasks" in prompt


def test_a_plan_fix_shows_the_plan_and_what_was_wrong(store, home):
    task = add(store, home)
    (store.task_dir(task) / "plan.md").write_text("## Goal\nGreet.\n", encoding="utf-8")
    store.add_decision(task, PLAN_FIX, "it has no steps")
    setup, lead = runners(decide())
    call(store, home, setup)
    prompt = lead.requests[0].prompt
    assert "The plan you wrote didn't pass the plan check:\n- it has no steps" in prompt
    assert f"----- BEGIN PLAN YOU WROTE {task} -----\n## Goal\nGreet." in prompt


def test_failure_items_offer_the_fallback_runner(store, home):
    task = add(store, home)
    store.add_decision(task, FAILURE, "tests by code: 1 test(s) fail that passed before")
    setup, lead = runners(decide(), decide())
    call(store, home, setup)
    prompt = lead.requests[0].prompt
    assert items_in(prompt) == [(task, ["retry", "replan", "switch_runner", "escalate"])]
    assert "- tests by code: 1 test(s) fail that passed before" in prompt
    assert "another AI tool (spare)" in prompt
    assert "The worker has used 0 of its 3 attempts." in prompt
    # Once switched, there's nothing to switch to.
    store.set_worker_runner(task, "spare")
    store.release_decision(store.decisions(task_id=task)[0].seq)
    call(store, home, setup, number=2)
    assert "another AI tool" not in lead.requests[1].prompt


def test_merged_items_are_one_item_with_every_detail(store, home):
    task = add(store, home)
    store.add_decision(task, STALLED, "no output and no file change for 10 minutes")
    store.add_decision(task, CHECKIN, "it has run 30 minutes")
    setup, lead = runners(decide())
    call(store, home, setup)
    prompt = lead.requests[0].prompt
    assert items_in(prompt) == [(task, ["continue", "restart", "stop"])]
    assert "- no output and no file change for 10 minutes\n- it has run 30 minutes" in prompt
    assert "## The plan format" not in prompt


def test_questions_reach_the_orchestrator(store, home):
    task = add(store, home)
    store.add_decision(task, QUESTION, "Which file should say hello?")
    setup, lead = runners(decide(always("answer", "hello.txt")))
    _, outcome = call(store, home, setup)
    assert "Which file should say hello?" in lead.requests[0].prompt
    assert outcome.decisions[task].text == "hello.txt"


def test_a_missing_decision_is_a_problem_for_that_task_only(store, home):
    first = add(store, home)
    second = add(store, home)
    store.add_decision(first, PLAN, "")
    store.add_decision(second, PLAN, "")
    setup, _ = runners(decide(lambda task, choices, prompt: SKIP if task == first else None))
    _, outcome = call(store, home, setup)
    assert outcome.problems == {first: "the orchestrator wrote no decision for it"}
    assert list(outcome.decisions) == [second]


def test_a_failed_call_reads_no_decisions(store, home):
    task = add(store, home)
    store.add_decision(task, PLAN, "")
    setup, _ = runners(FakeReply(output="boom", exit_code=2))
    _, outcome = call(store, home, setup)
    assert outcome.failure_kind == FailureKind.CRASH
    assert outcome.decisions == {} and outcome.problems == {}
    assert "exit code 2" in outcome.problem
