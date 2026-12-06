"""The run loop end to end, with fake runners standing in for the AI tools."""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from ai_taskyard.cli import _stop_on_sigterm
from ai_taskyard.config import load_config
from ai_taskyard.failures import NOT_AN_ATTEMPT
from ai_taskyard.intake.cli_input import add_from_cli
from ai_taskyard.loop import Engine, StopSignal, free_slots, next_in_queue
from ai_taskyard.runlock import RunLock
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import REQUIRED_ROLES, CheckResult, RunRequest
from ai_taskyard.runners.fake import FakeClock, FakeReply, FakeRunner
from ai_taskyard.status import RUN_STOPPED
from ai_taskyard.store import Store
from ai_taskyard.worktrees import branch_commit, branch_exists
from gitrepo import TEST_IDENTITY, git, make_repo
from orchestration import always, decide

# A tiny test suite, like pytest: one FAILED line per name in failing.txt.
CHECK_SCRIPT = """\
import sys
from pathlib import Path
names = Path("failing.txt").read_text().split()
for name in names:
    print(f"FAILED {name} - AssertionError")
sys.exit(1 if names else 0)
"""

CONFIG = """\
[projects.app]
path = '{repo}'
test_command = '"{python}" check.py'
forbidden_paths = ["secrets/"]
high_risk_paths = ["deploy/"]

[intake.cli]
trusted = true

[intake.folder]
enabled = false

[runners.worker-tool]
type = "fake"

[runners.verifier-tool]
type = "fake"

[runners.lead-tool]
type = "fake"

[roles]
orchestrator = "lead-tool"
worker = "worker-tool"
verifier = "verifier-tool"
librarian = "worker-tool"
splitter = "worker-tool"

[limits]
{limits}
"""


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo", {"check.py": CHECK_SCRIPT, "failing.txt": "t_old"})


@pytest.fixture
def home(tmp_path, repo):
    workspace = tmp_path / "home"
    Store.create(workspace).close()
    write_config(workspace, repo)
    return workspace


def write_config(home, repo, limits: str = "") -> None:
    text = CONFIG.format(repo=repo.as_posix(), python=sys.executable, limits=limits)
    (home / "config.toml").write_text(text, encoding="utf-8")


# --- fake AI tools ---------------------------------------------------------------------------


def commits(files: dict[str, str], report: str = "Changed it. Tested with check.py."):
    """A worker that changes files, commits them and writes its report."""

    def act(request: RunRequest) -> None:
        for name, text in files.items():
            path = request.workdir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        if files:  # a worker that changed nothing has nothing to commit
            git("add", "-A", cwd=request.workdir)
            git("commit", "-q", "-m", "Do the task", cwd=request.workdir)
        (request.workdir / ".task" / "progress.md").write_text("Working on it.\n")
        if report:
            (request.workdir / ".task" / "report.md").write_text(report)

    return FakeReply(output="worked on it", action=act)


def criteria_in(prompt: str) -> list[str]:
    section = prompt.split("## Acceptance criteria to check, one by one", 1)[1]
    section = section.split("\n## ", 1)[0]
    return [line.split(". ", 1)[1] for line in section.strip().splitlines() if ". " in line]


def verdict(result: str = "pass", met: bool = True, raw: str | None = None):
    """A verifier that writes a verdict covering every criterion in its prompt."""

    def act(request: RunRequest) -> None:
        text = raw
        if text is None:
            items = [
                {"text": c, "met": met, "evidence": "checked"} for c in criteria_in(request.prompt)
            ]
            text = json.dumps({"result": result, "criteria": items, "checks": [], "notes": ""})
        (request.workdir / ".task" / "verdict.json").write_text(text)

    return FakeReply(output="checked it", action=act)


# The librarian's answer when a test doesn't care what it learns (SPEC.md 6.9).
NOTHING_LEARNED = FakeReply(
    output="nothing worth keeping", files={".task/facts.json": '{"facts": []}'}
)


def setup(
    worker_replies=(),
    verifier_replies=(),
    worker_check=True,
    clock=None,
    patterns=(),
    orchestrator_replies=(),
    orchestrator_default=None,
):
    """Fake runners for every role. The orchestrator ("lead-tool") answers every item in its
    prompt with a sensible default (tests/orchestration.py) unless given replies; the librarian
    ("librarian-tool") learns nothing."""
    timing = {"clock": clock, "sleep": clock.sleep} if clock else {}
    worker = FakeRunner(
        "worker-tool",
        worker_replies,
        check_result=CheckResult(worker_check, "1.0" if worker_check else "no answer"),
        startup_patterns=patterns,
        **timing,
    )
    verifier = FakeRunner("verifier-tool", verifier_replies, **timing)
    lead = FakeRunner(
        "lead-tool",
        orchestrator_replies,
        default=orchestrator_default if orchestrator_default is not None else decide(),
        **timing,
    )
    librarian = FakeRunner("librarian-tool", default=NOTHING_LEARNED, **timing)
    roles = {role: "worker-tool" for role in REQUIRED_ROLES}
    roles["verifier"] = "verifier-tool"
    roles["orchestrator"] = "lead-tool"
    roles["librarian"] = "librarian-tool"
    runner_setup = RunnerSetup(
        runners={
            "worker-tool": worker,
            "verifier-tool": verifier,
            "lead-tool": lead,
            "librarian-tool": librarian,
        },
        roles=roles,
    )
    return runner_setup, worker, verifier


def add(home, title="Fix the greeting", **kwargs) -> str:
    with Store.open(home) as store:
        return add_from_cli(store, load_config(home), title=title, project="app", **kwargs).id


def run_engine(home, runner_setup, clock=None, poll_s=0.01, **kwargs) -> Engine:
    """`run --once`. With a FakeClock, waits take no real time."""
    if clock:
        kwargs["clock"] = clock
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0, **kwargs)
        engine.run_until_idle(poll_s=poll_s, sleep=sleeper(clock))
        return engine


def sleeper(clock):
    if clock is None:
        return time.sleep

    def sleep(seconds):
        clock.advance(seconds)
        time.sleep(0.002)  # let test runs (real processes) get on meanwhile

    return sleep


def tick_until_working(engine, task_id, ticks=50):
    """Tick until the task's worker runs (the orchestrator plans the task first)."""
    for _ in range(ticks):
        engine.tick()
        job = engine.jobs.get(task_id)
        if job is not None and job.kind == "worker":
            return
        time.sleep(0.002)
    raise AssertionError(f"{task_id}'s worker never started")


def worker_log(home, task_id, number=1) -> Path:
    """The task's `number`th worker run log (runs/ also has the orchestrator's)."""
    return sorted((home / "tasks" / task_id / "runs").glob("*-worker.log"))[number - 1]


def task_state(home, task_id) -> str:
    with Store.open(home) as store:
        return store.get_task(task_id).state


def last_reason(home, task_id) -> str:
    with Store.open(home) as store:
        return [e.message for e in store.events(task_id) if e.kind == "state"][-1]


def reasons(home, task_id) -> list[str]:
    with Store.open(home) as store:
        return [e.message for e in store.events(task_id) if e.kind == "state"]


def check_detail(home, task_id, kind, round_=1) -> str:
    with Store.open(home) as store:
        return next(c.detail for c in store.checks_for(task_id, round_) if c.kind == kind)


def nothing_done():
    """A worker that exits fine but changes nothing and writes no report."""
    return FakeReply(output="done, I think")


# --- the happy path --------------------------------------------------------------------------


def test_a_task_goes_all_the_way_to_done(home, repo):
    task_id = add(home)
    runner_setup, worker, verifier = setup([commits({"hello.txt": "hello\n"})], [verdict()])
    run_engine(home, runner_setup)

    assert task_state(home, task_id) == "done"
    assert (
        last_reason(home, task_id) == f"ai-taskyard/{task_id} is ready for you to review and merge"
    )
    branch = f"ai-taskyard/{task_id}"
    assert git("show", f"{branch}:hello.txt", cwd=repo) == "hello\n"
    assert not (home / "worktrees" / task_id).exists()  # the branch is the result
    assert list((home / "worktrees").iterdir()) == []  # no throwaway copies left
    folder = home / "tasks" / task_id
    for name in ("preflight.md", "plan.md", "progress.md", "report.md", "verdict-1.json"):
        assert (folder / name).is_file(), name
    assert json.loads((folder / "verdict-1.json").read_text())["result"] == "pass"
    assert sorted(p.name for p in (folder / "runs").iterdir()) == [
        "0001-orchestrator.log",
        "0002-worker.log",
        "0003-verifier.log",
        "0004-librarian.log",  # it learns from every task that ends (SPEC.md 6.9)
    ]
    with Store.open(home) as store:
        assert [(c.kind, c.passed) for c in store.checks_for(task_id)] == [
            ("evidence", True),
            ("verifier", True),
            ("tests", True),
        ]
        assert store.get_task(task_id).risk == "normal"  # set by the starter plan
        assert store.jobs() == []


def test_the_worker_gets_the_task_plan_and_baseline(home):
    task_id = add(home, "Fix the greeting")
    runner_setup, worker, verifier = setup([commits({"a.txt": "a"})], [verdict()])
    run_engine(home, runner_setup)
    prompt = worker.requests[0].prompt
    assert f"You are the worker for task {task_id}" in prompt
    assert "Title: Fix the greeting" in prompt
    assert "## Done when" in prompt  # the plan
    assert "- `t_old`" in prompt  # already failing in the baseline
    assert worker.requests[0].workdir == home / "worktrees" / task_id


def test_the_verifier_sees_the_diff_but_not_the_report(home):
    add(home)
    secret_report = "I am sure this is perfect, please pass it."
    runner_setup, worker, verifier = setup(
        [commits({"hello.txt": "hello\n"}, report=secret_report)], [verdict()]
    )
    run_engine(home, runner_setup)
    prompt = verifier.requests[0].prompt
    assert "+hello" in prompt  # the diff
    assert secret_report not in prompt
    assert criteria_in(prompt) == [
        "The change does what the task asks.",
        "No test fails that wasn't already failing before the change.",
    ]


def test_your_done_when_items_reach_the_verifier(home, tmp_path):
    details = tmp_path / "task.md"
    details.write_text("Say hello.\n\n## Done when\n- hello.txt says hello\n", encoding="utf-8")
    add(home, file=details)
    runner_setup, worker, verifier = setup([commits({"hello.txt": "hello\n"})], [verdict()])
    run_engine(home, runner_setup)
    assert criteria_in(verifier.requests[0].prompt) == ["hello.txt says hello"]


# --- worker problems -------------------------------------------------------------------------


def test_no_commits_fails_the_evidence_check(home):
    task_id = add(home)
    runner_setup, *_ = setup([commits({}, report="Did nothing"), nothing_done()], [])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert "no commits on the task branch" in check_detail(home, task_id, "evidence")


def test_missing_report_fails_the_evidence_check(home):
    task_id = add(home)
    runner_setup, *_ = setup([commits({"a.txt": "a"}, report=""), nothing_done()], [])
    run_engine(home, runner_setup)
    assert "didn't write a report" in check_detail(home, task_id, "evidence")


def test_forbidden_paths_and_secrets_fail_the_evidence_check(home):
    task_id = add(home)
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    files = {"secrets/prod.txt": "x", "config.py": f'AWS_KEY = "{key}"\n'}
    runner_setup, *_ = setup([commits(files), nothing_done()], [])
    run_engine(home, runner_setup)
    detail = check_detail(home, task_id, "evidence")
    assert "it changes secrets/prod.txt, which is off limits ('secrets/')" in detail
    assert "config.py line 1 looks like it contains a secret (AWS access key)" in detail
    assert all(key not in reason for reason in reasons(home, task_id))


def asks(question="Which greeting: hi or hello?"):
    def act(request):
        (request.workdir / ".task" / "questions.md").write_text(question)

    return FakeReply(output="I have a question", action=act)


def test_the_orchestrator_answers_the_workers_questions(home):
    task_id = add(home)
    answer = always("answer", "Use hello.")
    runner_setup, worker, _ = setup(
        [asks(), commits({"hello.txt": "hello\n"})],
        [verdict()],
        orchestrator_default=decide(answer),
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 2
    assert "Use hello." in worker.requests[1].prompt  # the answer reaches the worker
    questions = (home / "tasks" / task_id / "questions.md").read_text()
    assert "Which greeting: hi or hello?" in questions
    assert "## Answered by the orchestrator" in questions
    with Store.open(home) as store:
        assert store.worker_attempts(task_id, NOT_AN_ATTEMPT) == 1  # asking isn't an attempt
    decided = (home / "tasks" / task_id / "decisions.md").read_text()
    assert "answer (question)" in decided


def test_questions_only_you_can_answer_wait_for_you(home, run):
    task_id = add(home)

    def ask_you(task_id, choices, prompt):
        if "answer" in choices:  # the worker's question, not the plan
            return "ask_you", "Which greeting does the owner want: hi or hello?"
        return None

    runner_setup, worker, _ = setup(
        [asks(), commits({"hello.txt": "hi\n"})], [verdict()], orchestrator_default=decide(ask_you)
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    reason = last_reason(home, task_id)
    assert reason.startswith("the worker has questions only you can answer:")
    assert "Which greeting does the owner want: hi or hello?" in reason
    assert reason.endswith(f'Answer with `ai-taskyard answer {task_id} --text "..."`.')
    _, out, _ = run_cli(home, run, "run", "--once")  # nothing to run: it shows what's waiting
    assert f'ai-taskyard show {task_id}, then answer {task_id} --text "..."' in out

    code, out, _ = run_cli(home, run, "answer", task_id, "--text", "hi, please")
    assert code == 0
    assert out.startswith(f"Answered {task_id}.")
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert "hi, please" in worker.requests[1].prompt
    assert "## Answered by the owner" in (home / "tasks" / task_id / "questions.md").read_text()


def test_the_orchestrator_answers_three_rounds_then_asks_you(home):
    task_id = add(home)
    answer = always("answer", "Keep going.")
    runner_setup, worker, _ = setup(
        [asks("Q1?"), asks("Q2?"), asks("Q3?"), asks("Q4?")],
        [],
        orchestrator_default=decide(answer),
    )
    run_engine(home, runner_setup)
    assert len(worker.requests) == 4
    assert task_state(home, task_id) == "needs_you"
    reason = last_reason(home, task_id)
    assert reason.startswith(
        "the worker has more questions, after 3 rounds answered by the orchestrator:"
    )
    assert "Q4?" in reason


def test_a_crashed_worker_is_tried_again_once_then_waits_for_you(home):
    task_id = add(home)
    clock = FakeClock()
    crash = FakeReply(output="boom: out of memory", exit_code=3)
    runner_setup, worker, _ = setup([crash, crash], [], clock=clock)
    started = clock()
    engine = run_engine(home, runner_setup, clock=clock)
    assert len(worker.requests) == 2
    assert clock() - started >= 60  # a short wait before the second try
    assert (
        "the worker failed; trying again in 1 min (the tool stopped with an error (exit code 3))"
        in [step.text for step in engine.steps]
    )
    reason = last_reason(home, task_id)
    assert reason.startswith(
        "the worker failed twice in a row: the tool stopped with an error (exit code 3)"
    )
    assert "boom: out of memory" in reason


def test_a_worker_that_crashes_once_carries_on(home):
    task_id = add(home)
    clock = FakeClock()
    crash = FakeReply(output="boom", exit_code=3)
    runner_setup, worker, _ = setup([crash, commits({"a.txt": "a"})], [verdict()], clock=clock)
    run_engine(home, runner_setup, clock=clock)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 2


def test_a_failed_evidence_check_goes_straight_back_to_the_worker(home, repo):
    task_id = add(home)
    runner_setup, worker, _ = setup(
        [commits({"a.txt": "first"}, report=""), commits({"b.txt": "second"})], [verdict()]
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert (
        "the evidence check failed: the worker didn't write a report (.task/report.md); back to "
        "the worker with what failed (attempt 2 of 3)" in reasons(home, task_id)
    )
    branch = f"ai-taskyard/{task_id}"
    assert git("show", f"{branch}:a.txt", cwd=repo) == "first"  # the first attempt's work kept
    assert git("show", f"{branch}:b.txt", cwd=repo) == "second"
    # The second run is told why the first one failed.
    assert "None. This is a fresh start." in worker.requests[0].prompt
    second = worker.requests[1].prompt
    assert "## The evidence check failed round 1" in second
    assert "- the worker didn't write a report (.task/report.md)" in second


# --- verifier problems -----------------------------------------------------------------------


def test_a_first_verifier_fail_goes_straight_back_to_the_worker(home):
    task_id = add(home)
    runner_setup, worker, _ = setup(
        [commits({"a.txt": "a"}), commits({"a.txt": "b"})], [verdict("fail", met=False), verdict()]
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    back = [r for r in reasons(home, task_id) if r.startswith("the verifier failed the work")]
    assert back == [
        "the verifier failed the work (verdict-1.json): The change does what the task asks.; No "
        "test fails that wasn't already failing before the change.; back to the worker with what "
        "failed (attempt 2 of 3)"
    ]
    saved = json.loads((home / "tasks" / task_id / "verdict-1.json").read_text())
    assert saved["result"] == "fail"
    second = worker.requests[1].prompt  # the verdict reaches the worker
    assert "## The verifier failed round 1" in second
    assert "- Not met: The change does what the task asks.\n  Evidence: checked" in second


def test_a_second_verifier_fail_goes_to_the_orchestrator(home):
    task_id = add(home)
    fail = verdict("fail", met=False)
    escalate = always("escalate", "Tried twice. Suggest: say which greeting you want.")
    runner_setup, worker, _ = setup(
        [commits({"a.txt": "a"}), commits({"a.txt": "b"})],
        [fail, fail],
        orchestrator_default=decide(escalate),
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id) == (
        "the orchestrator handed it to you:\nTried twice. Suggest: say which greeting you want."
    )
    assert len(worker.requests) == 2
    with Store.open(home) as store:
        [item] = [d for d in store.decisions("done", task_id) if d.kind != "plan"]
    assert item.kind == "failure"
    assert item.detail.startswith("the verifier failed the work (verdict-2.json)")
    assert item.detail.endswith("; it failed this check before")


def test_an_unreadable_verdict_is_asked_for_again(home):
    task_id = add(home)
    runner_setup, _, verifier = setup(
        [commits({"a.txt": "a"})], [verdict(raw="I think it's fine"), verdict()]
    )
    run_engine(home, runner_setup)
    assert len(verifier.requests) == 2
    assert task_state(home, task_id) == "done"


def test_two_unreadable_verdicts_wait_for_you(home):
    task_id = add(home)
    runner_setup, *_ = setup(
        [commits({"a.txt": "a"})], [verdict(raw="{}"), FakeReply(output="nothing written")]
    )
    run_engine(home, runner_setup)
    assert "no usable verdict from the verifier, twice" in last_reason(home, task_id)


def test_the_verifiers_changes_are_thrown_away(home, repo):
    task_id = add(home)

    def meddles(request):
        (request.workdir / "a.txt").write_text("changed by the verifier")
        verdict().action(request)

    runner_setup, *_ = setup([commits({"a.txt": "worker"})], [FakeReply(action=meddles)])
    run_engine(home, runner_setup)
    assert git("show", f"ai-taskyard/{task_id}:a.txt", cwd=repo) == "worker"


# --- tests by code ---------------------------------------------------------------------------


def test_a_newly_failing_test_fails_tests_by_code(home):
    task_id = add(home)
    escalate = always("escalate", "t_new broke.")
    runner_setup, *_ = setup(
        [commits({"failing.txt": "t_old t_new"})],
        [verdict()],
        orchestrator_default=decide(escalate),
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert "1 test(s) fail that passed before: t_new" in check_detail(home, task_id, "tests")
    with Store.open(home) as store:
        [item] = [d for d in store.decisions("done", task_id) if d.kind != "plan"]
    assert item.detail == "tests by code: 1 test(s) fail that passed before: t_new"


def test_tests_that_already_failed_dont_count(home):
    task_id = add(home)
    runner_setup, *_ = setup([commits({"other.txt": "x"})], [verdict()])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    with Store.open(home) as store:
        tests = [c for c in store.checks_for(task_id) if c.kind == "tests"][0]
    assert "only tests that already failed before the change fail" in tests.detail


# --- high risk and sign-off ------------------------------------------------------------------


def test_touching_a_high_risk_path_needs_your_signoff(home, run):
    task_id = add(home)
    runner_setup, *_ = setup([commits({"deploy/prod.yml": "x: 1\n"})], [verdict()])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "awaiting_signoff"
    with Store.open(home) as store:
        assert store.get_task(task_id).risk == "high"
    _, out, _ = run_cli(home, run, "show", task_id)
    worktree = home / "worktrees" / task_id
    assert f"Branch:   ai-taskyard/{task_id} (worktree {worktree})" in out  # for your review
    assert "round 1  tests     passed" in out
    code, out, _ = run_cli(home, run, "signoff", task_id)
    assert code == 0
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    _, out, _ = run_cli(home, run, "show", task_id)
    assert f"Branch:   ai-taskyard/{task_id} (worktree removed)" in out
    assert "round 1  signoff   passed" in out


def test_send_back_restarts_the_worker_with_your_notes(home, run):
    task_id = add(home, risk="high")
    runner_setup, worker, _ = setup(
        [commits({"a.txt": "one"}), commits({"a.txt": "two"})], [verdict(), verdict()]
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "awaiting_signoff"
    code, _, _ = run_cli(home, run, "send-back", task_id, "--notes", "Use two, not one.")
    assert code == 0
    run_engine(home, runner_setup)
    assert "Use two, not one." in worker.requests[1].prompt
    assert task_state(home, task_id) == "awaiting_signoff"  # checked again, waits again


def test_signoff_only_when_waiting_for_it(home, run):
    task_id = add(home)
    code, _, err = run_cli(home, run, "signoff", task_id)
    assert code == 1
    assert "only works on a task waiting for your sign-off" in err


def run_cli(home, run, *args):
    """The `run` fixture uses its own workspace; point it at this one."""
    return run("--workspace", str(home), *args)


# --- slots, waiting, stopping and restarts ---------------------------------------------------


def hanging_worker():
    return setup([FakeReply(hang=True)] * 3, [])


def test_only_as_many_tasks_as_free_slots_start(home, repo):
    write_config(home, repo, limits="max_workers = 1")
    first, second = add(home), add(home, "Second")
    runner_setup, worker, _ = hanging_worker()
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        tick_until_working(engine, first)
        assert {r.id: r.state for r in store.list_tasks()} == {first: "working", second: "queued"}
        assert free_slots(store, load_config(home)) == 0
        engine.tick()
        assert len(worker.requests) == 1
        engine.stop_all("test over")


def test_high_priority_leaves_the_queue_first(home):
    first, urgent = add(home), add(home, "Urgent")
    with Store.open(home) as store:
        store._db.execute("UPDATE tasks SET priority = 'high' WHERE id = ?", (urgent,))
        store._db.commit()
        assert [row.id for row in next_in_queue(store)] == [urgent, first]


def test_cancelling_a_task_stops_its_worker(home):
    task_id = add(home)
    runner_setup, worker, _ = hanging_worker()
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        tick_until_working(engine, task_id)
        assert task_state(home, task_id) == "working"
        store.set_state(task_id, "cancelled", "cancelled by you")
        engine.tick()
        assert engine.jobs == {}
        assert store.jobs() == []
    assert "stopped" in worker_log(home, task_id).read_text()


def test_ctrl_c_stops_workers_and_says_how_to_go_on(home):
    task_id = add(home)
    runner_setup, *_ = hanging_worker()

    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)

        def interrupt(seconds):
            if task_id in engine.jobs:  # once the worker runs
                raise KeyboardInterrupt
            time.sleep(0.002)

        engine.run_forever(sleep=interrupt)
    assert task_state(home, task_id) == "queued"  # it carries on with the next `run`
    assert last_reason(home, task_id) == (
        "AI Taskyard was stopped (Ctrl-C) while the worker was running; back in the queue "
        "(1 of 3 worker attempts used)"
    )
    log = worker_log(home, task_id).read_text()
    assert "failure: interrupted" in log
    assert "stopped by AI Taskyard: the worker was cut short: AI Taskyard was stopped" in log


def test_a_stop_signal_stops_workers_like_ctrl_c(home):
    task_id = add(home)
    runner_setup, *_ = hanging_worker()
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)

        def stop(seconds):
            if task_id in engine.jobs:
                raise StopSignal
            time.sleep(0.002)

        engine.run_forever(sleep=stop)
    assert task_state(home, task_id) == "queued"
    assert last_reason(home, task_id).startswith(
        "AI Taskyard was asked to stop (a stop signal) while the worker was running"
    )


def test_sigterm_raises_a_stop_signal_only_while_run_runs():
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(StopSignal), _stop_on_sigterm():
        signal.raise_signal(signal.SIGTERM)
        time.sleep(1)  # the handler runs between Python instructions
    assert signal.getsignal(signal.SIGTERM) == before


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM to send to a process")
def test_run_stops_cleanly_on_sigterm(home):
    process = subprocess.Popen(
        [sys.executable, "-m", "ai_taskyard", "--workspace", str(home), "run"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    started = []
    for line in process.stdout:  # ends early if `run` exits instead of starting
        started.append(line)
        if "Press Ctrl-C to stop" in line:
            break
    assert "Press Ctrl-C to stop" in started[-1], started
    time.sleep(1)
    process.send_signal(signal.SIGTERM)
    out, _ = process.communicate(timeout=60)
    assert process.returncode == 0
    assert out.rstrip().endswith("Stopped.")
    with Store.open(home) as store:
        assert store.meta(RUN_STOPPED)


def test_a_restart_finds_what_a_crash_interrupted(home):
    task_id = add(home)
    runner_setup, *_ = hanging_worker()
    with Store.open(home) as store:
        tick_until_working(
            Engine(store, load_config(home), setup=runner_setup, settle_seconds=0), task_id
        )
        # the process dies here: no stop, no clean-up
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        engine.recover()
        assert store.get_task(task_id).state == "queued"
        assert last_reason(home, task_id) == (
            "interrupted: AI Taskyard stopped while the worker was running; back in the queue "
            "(1 of 3 worker attempts used)"
        )
        assert store.jobs() == []
        assert store.worker_attempts(task_id) == 1  # it counts as an attempt
    log = worker_log(home, task_id).read_text()
    assert "runner: worker-tool" in log
    assert "failure: interrupted" in log


def test_a_silent_runner_makes_the_task_wait(home):
    task_id = add(home)
    runner_setup, worker, _ = setup([], [], worker_check=False)
    engine = run_engine(home, runner_setup)
    assert task_state(home, task_id) == "queued"  # preflight: the runner didn't answer
    assert worker.requests == []
    assert any("not answering" in step.text for step in engine.steps)


def test_daily_limits_hold_the_worker_back(home, repo):
    write_config(home, repo, limits="daily_max_runs = 1")
    task_id = add(home)
    use_todays_run(home)
    runner_setup, worker, _ = setup([], [])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "queued"
    assert worker.requests == []


def test_limits_are_checked_again_just_before_the_worker_starts(home, repo):
    write_config(home, repo, limits="daily_max_runs = 1")
    task_id = add(home)
    runner_setup, worker, _ = setup([], [])
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        engine._preflight_queue()  # passes: nothing used yet
        assert store.get_task(task_id).state == "planning"
        use_todays_run(home)  # another task's run uses up the day meanwhile
        engine.run_until_idle(poll_s=0.01)
        assert store.get_task(task_id).state == "planning"
    assert worker.requests == []
    assert "waiting: today's limit of 1 AI runs is used up; will try again in 5 min" in [
        step.text for step in engine.steps
    ]


def use_todays_run(home) -> None:
    with Store.open(home) as store:
        store.record_run(
            task_id=None,
            role="worker",
            runner="worker-tool",
            started=datetime.now().astimezone(),
            duration_s=60,
            exit_code=0,
            failure_kind=None,
            cost=None,
        )


def test_only_one_run_at_a_time(home):
    with RunLock(home) as first:
        assert first.acquire()
        second = RunLock(home)
        assert not second.acquire()
    third = RunLock(home)
    assert third.acquire()
    third.release()


def test_run_once_command_prints_steps_and_a_summary(home, run, repo):
    run_cli(home, run, "add", "Fix it", "--project", "app")
    git("branch", "ai-taskyard/T-0001", cwd=repo)  # a leftover in the way
    code, out, _ = run_cli(home, run, "run", "--once")
    assert code == 0
    assert "T-0001  preflight: needs_you" in out
    assert "Waiting for you:" in out
    assert "ai-taskyard show T-0001, fix what it needs, then retry T-0001" in out
    assert branch_exists(repo, "ai-taskyard/T-0001")
    assert branch_commit(repo, "main")
    assert TEST_IDENTITY  # the helper's identity is what commits in these tests


# --- failure handling and the watcher (M5) ---------------------------------------------------


def steps_text(engine) -> list[str]:
    return [step.text for step in engine.steps]


def notes(home, task_id) -> list[str]:
    with Store.open(home) as store:
        return [e.message for e in store.events(task_id) if e.kind == "note"]


def test_rate_limits_are_waited_out_and_dont_use_up_attempts(home):
    task_id = add(home)
    clock = FakeClock()
    limited = FakeReply(output="429 Too Many Requests", exit_code=1, failure_kind="rate_limit")
    runner_setup, worker, _ = setup(
        [limited, limited, commits({"a.txt": "a"})], [verdict()], clock=clock
    )
    started = clock()
    engine = run_engine(home, runner_setup, clock=clock)
    assert task_state(home, task_id) == "done"
    assert clock() - started >= 60 + 120  # waits that double
    texts = steps_text(engine)
    assert (
        "the worker hit a rate limit; trying again in 1 min (the tool hit a rate limit (exit "
        "code 1))" in texts
    )
    assert any(t.startswith("the worker hit a rate limit; trying again in 2 min") for t in texts)
    starts = [t for t in texts if t.startswith("worker started")]
    assert len(starts) == 3
    assert all("attempt 1 of 3" in t for t in starts)


def test_a_sign_in_prompt_pauses_the_runner_until_you_retry(home, repo, run):
    write_config(home, repo, limits="max_workers = 1")
    first, second = add(home), add(home, "Second")
    clock = FakeClock()
    stuck = FakeReply(output="Welcome!\nPlease sign in to continue.", hang=True, quiet_after_s=0)
    runner_setup, worker, _ = setup([stuck], [], clock=clock, patterns=["sign in"])
    engine = run_engine(home, runner_setup, clock=clock, poll_s=10)

    assert len(worker.requests) == 1
    assert task_state(home, first) == "needs_you"
    reason = last_reason(home, first)
    assert reason.startswith(
        "the worker's runner worker-tool got stuck at a sign-in, trust or permission prompt, or "
        "did nothing, so it's paused for every task. Fix it (`ai-taskyard doctor` helps), then "
        f"`ai-taskyard retry {first}`."
    )
    assert 'the tool showed "sign in" and has waited there since' in reason
    assert 'watcher: the worker showed "sign in" and has waited there since; stopped it' in notes(
        home, first
    )
    log = worker_log(home, first).read_text()
    assert "failure: startup" in log
    # The other task doesn't start on the paused runner: it waits for you too.
    assert task_state(home, second) == "needs_you"
    assert "paused until you fix it: worker-tool" in last_reason(home, second)
    paused = (
        "it got stuck at a sign-in, trust or permission prompt, or did nothing (T-0001's "
        "worker run)"
    )
    assert f"paused runner worker-tool: {paused}. Tasks that use it wait for you." in steps_text(
        engine
    )
    with Store.open(home) as store:
        assert store.worker_attempts(first, NOT_AN_ATTEMPT) == 0  # it never got to work

    _, out, _ = run_cli(home, run, "run", "--once")
    assert (
        f"Paused runners (fix them, then retry a task that uses them):\n  worker-tool: {paused}"
        in out
    )
    _, out, _ = run_cli(home, run, "doctor")
    assert "FAIL  worker-tool: paused since " in out
    code, out, _ = run_cli(home, run, "retry", first)
    assert code == 0
    assert "Runner worker-tool is no longer paused." in out
    with Store.open(home) as store:
        assert store.paused_runners() == {}


def test_a_worker_that_does_nothing_at_startup_pauses_its_runner(home):
    task_id = add(home)
    clock = FakeClock()
    runner_setup, *_ = setup([FakeReply(silent=True, hang=True)], [], clock=clock)
    run_engine(home, runner_setup, clock=clock, poll_s=10)
    reason = last_reason(home, task_id)
    assert "so it's paused for every task" in reason
    assert reason.endswith("the tool printed nothing and changed no file in its first 120 seconds")


def test_a_lost_login_pauses_the_runner(home):
    task_id = add(home)
    clock = FakeClock()
    reply = FakeReply(output="Error: 401 Unauthorized", exit_code=1, failure_kind="auth")
    runner_setup, worker, _ = setup([reply], [], clock=clock)
    run_engine(home, runner_setup, clock=clock)
    assert len(worker.requests) == 1  # not retried: only you can sign in
    assert last_reason(home, task_id).startswith(
        "the worker's runner worker-tool isn't signed in, or its login expired, so it's paused"
    )
    with Store.open(home) as store:
        assert list(store.paused_runners()) == ["worker-tool"]


def test_a_stalled_worker_is_left_to_the_orchestrator(home):
    task_id = add(home)
    clock = FakeClock()
    quiet = FakeReply(output="thinking...", hang=True, quiet_after_s=60)
    stop = always("stop", "It has been silent for ten minutes; over to the owner.")
    runner_setup, *_ = setup([quiet], [], clock=clock, orchestrator_default=decide(stop))
    started = clock()
    run_engine(home, runner_setup, clock=clock, poll_s=30)
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id) == (
        "the orchestrator stopped the worker:\n"
        "It has been silent for ten minutes; over to the owner."
    )
    assert clock() - started >= 60 + 600
    assert any(n.startswith("waiting for the orchestrator") for n in notes(home, task_id))
    with Store.open(home) as store:
        assert store.paused_runners() == {}  # a stall isn't the runner's fault
        [item] = [d for d in store.decisions("done", task_id) if d.kind != "plan"]
    assert item.kind == "stalled"
    assert item.detail == "the worker stalled: no output and no file change for 10 minutes"


def test_a_crashed_verifier_is_run_again_on_the_same_round(home):
    task_id = add(home)
    clock = FakeClock()
    runner_setup, worker, verifier = setup(
        [commits({"a.txt": "a"})],
        [FakeReply(output="segfault", exit_code=139), verdict()],
        clock=clock,
    )
    run_engine(home, runner_setup, clock=clock)
    assert task_state(home, task_id) == "done"
    assert len(verifier.requests) == 2
    assert len(worker.requests) == 1
    with Store.open(home) as store:
        assert store.latest_round(task_id) == 1


def test_the_worker_gets_at_most_max_worker_attempts(home, repo):
    write_config(home, repo, limits="max_worker_attempts = 2")
    task_id = add(home)
    runner_setup, worker, _ = setup(
        [commits({"a.txt": "a"}, report=""), commits({"b.txt": "b"})], [verdict("fail", met=False)]
    )
    run_engine(home, runner_setup)
    assert len(worker.requests) == 2
    assert task_state(home, task_id) == "needs_you"
    assert last_reason(home, task_id).endswith("; the worker has used up its attempts (2 of 2)")


def test_your_retry_starts_the_count_again_in_the_same_worktree(home, repo, run):
    write_config(home, repo, limits="max_worker_attempts = 1")
    task_id = add(home)
    runner_setup, worker, _ = setup(
        [commits({"a.txt": "first"}, report=""), commits({"b.txt": "second"})], [verdict()]
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"  # no report, and no attempts left
    code, _, _ = run_cli(home, run, "retry", task_id)
    assert code == 0
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    branch = f"ai-taskyard/{task_id}"
    assert git("show", f"{branch}:a.txt", cwd=repo) == "first"  # the first attempt's work kept
    assert git("show", f"{branch}:b.txt", cwd=repo) == "second"
    # The second run is told why the first one failed.
    assert "None. This is a fresh start." in worker.requests[0].prompt
    second = worker.requests[1].prompt
    assert "## The evidence check failed round 1" in second
    assert "- the worker didn't write a report (.task/report.md)" in second


def test_stop_halts_a_running_task_and_keeps_its_worktree(home, run):
    task_id = add(home)
    runner_setup, *_ = hanging_worker()
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        tick_until_working(engine, task_id)
        code, out, _ = run_cli(home, run, "stop", task_id)
        assert code == 0
        assert out.startswith(f"Stopped {task_id}.")
        engine.tick()
        assert engine.jobs == {}
        assert store.jobs() == []
        assert store.get_task(task_id).state == "needs_you"
    assert (home / "worktrees" / task_id).is_dir()
    assert last_reason(home, task_id) == (
        f"stopped by you. Its worktree and logs are kept; `ai-taskyard retry {task_id}` starts it "
        "again"
    )
    code, _, err = run_cli(home, run, "stop", task_id)
    assert code == 1
    assert "`stop` only works on a task that is under way" in err


def test_a_full_disk_pauses_new_work(home):
    task_id = add(home)
    runner_setup, worker, _ = setup([commits({"a.txt": "a"})], [verdict()])
    free = {"bytes": 500 * 1024**2}

    def disk_free(path):
        return free["bytes"]

    engine = run_engine(home, runner_setup, disk_free=disk_free)
    assert task_state(home, task_id) == "queued"
    assert worker.requests == []
    assert "new work is paused: only 0.5 GB free on the workspace's disk (need 1 GB)" in (
        steps_text(engine)
    )
    free["bytes"] = 50 * 1024**3
    run_engine(home, runner_setup, disk_free=disk_free)
    assert task_state(home, task_id) == "done"


def test_a_full_disk_sends_a_task_about_to_start_to_you(home):
    task_id = add(home)
    with Store.open(home) as store:
        store.set_state(task_id, "preflight", "checking")
        store.set_state(task_id, "planning", "ready")
        engine = Engine(
            store, load_config(home), setup=setup()[0], settle_seconds=0, disk_free=lambda p: 0
        )
        engine.tick()
        assert store.get_task(task_id).state == "needs_you"
    assert last_reason(home, task_id) == (
        "only 0.0 GB free on the workspace's disk (need 1 GB). Free some space, then "
        f"`ai-taskyard retry {task_id}`."
    )


def test_a_restart_during_the_checks_checks_again(home):
    task_id = add(home)
    runner_setup, worker, verifier = setup(
        [commits({"a.txt": "a"})], [FakeReply(hang=True), verdict()]
    )
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        for _ in range(20):
            engine.tick()
            if task_id in engine.jobs and engine.jobs[task_id].kind == "verifier":
                break
        assert engine.jobs[task_id].kind == "verifier"
        # the process dies here: no stop, no clean-up
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert len(worker.requests) == 1
    assert len(verifier.requests) == 2
    assert (
        "interrupted: AI Taskyard stopped while the verifier was running; its checks start again"
        in notes(home, task_id)
    )
    assert list((home / "worktrees").iterdir()) == []  # the abandoned verifier copy is gone


def test_an_error_in_the_loop_stops_the_tools_it_started(home, monkeypatch):
    task_id = add(home)
    runner_setup, *_ = hanging_worker()
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        tick_until_working(engine, task_id)

        def broken_intake():
            raise OSError("the inbox folder went away")

        monkeypatch.setattr(engine, "_intake", broken_intake)
        with pytest.raises(OSError):
            engine.run_forever(sleep=lambda s: None)
        assert engine.jobs == {}
        assert store.jobs() == []
    assert task_state(home, task_id) == "queued"
    assert last_reason(home, task_id).startswith(
        "AI Taskyard hit an error (OSError: the inbox folder went away) while the worker was "
        "running"
    )


# --- a worker that can't commit (SPEC.md 6.5) --------------------------------------------------


def leaves(files: dict[str, str], commit: tuple[str, ...] = ()):
    """A worker that changes files and writes its report. It commits only the files named in
    `commit`, like a tool whose sandbox keeps the git folder read-only when that's empty."""

    def act(request: RunRequest) -> None:
        for name, text in files.items():
            path = request.workdir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        if commit:
            git("add", *commit, cwd=request.workdir)
            git("commit", "-q", "-m", "Do the task", cwd=request.workdir)
        (request.workdir / ".task" / "report.md").write_text("Changed it.")

    return FakeReply(output="worked on it", action=act)


@pytest.fixture
def no_git_identity(monkeypatch, tmp_path):
    """git as on a machine where nobody set user.name or user.email."""
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def test_what_a_worker_leaves_uncommitted_is_committed_for_it(home, repo, no_git_identity):
    task_id = add(home, "Fix the greeting")
    runner_setup, *_ = setup([leaves({"hello.txt": "hello\n", "docs/a.md": "a\n"})], [verdict()])
    engine = run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    branch = f"ai-taskyard/{task_id}"
    assert git("show", f"{branch}:hello.txt", cwd=repo) == "hello\n"
    assert git("log", "-1", "--format=%an <%ae>%n%B", branch, cwd=repo).splitlines()[:3] == [
        "AI Taskyard <ai-taskyard@localhost>",
        f"{task_id}: Fix the greeting",
        "",
    ]
    assert ".task" not in git("show", "--name-only", "--format=", branch, cwd=repo)
    said = "AI Taskyard committed 2 files the worker left uncommitted"
    assert said in [step.text for step in engine.steps]
    with Store.open(home) as store:
        assert said in [event.message for event in store.events(task_id)]


def test_a_worker_that_commits_chooses_what_to_keep(home, repo):
    task_id = add(home)
    worker = leaves({"hello.txt": "hello\n", "scratch.log": "junk\n"}, commit=("hello.txt",))
    runner_setup, *_ = setup([worker], [verdict()])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    files = git("show", "--name-only", "--format=", f"ai-taskyard/{task_id}", cwd=repo)
    assert files.split() == ["hello.txt"]


def test_git_hooks_dont_run_when_ai_taskyard_commits(home, repo):
    hook = repo / ".git" / "hooks" / "post-commit"
    marker = (repo / "hook-ran.txt").as_posix()
    hook.write_text(f"#!/bin/sh\necho ran > '{marker}'\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    (repo / "check-hook.txt").write_text("x", encoding="utf-8")
    git("add", "check-hook.txt", cwd=repo)
    git("commit", "-q", "-m", "the hook runs for an ordinary commit", cwd=repo)
    assert (repo / "hook-ran.txt").is_file()
    (repo / "hook-ran.txt").unlink()

    task_id = add(home)
    runner_setup, *_ = setup([leaves({"hello.txt": "hello\n"})], [verdict()])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert not (repo / "hook-ran.txt").exists()


def test_too_much_left_behind_isnt_committed(home, monkeypatch):
    monkeypatch.setattr("ai_taskyard.worktrees.MAX_LEFTOVER_FILES", 1)
    task_id = add(home)
    runner_setup, *_ = setup([leaves({"a.txt": "a", "b.txt": "b"}), nothing_done()], [])
    run_engine(home, runner_setup)
    assert "no commits on the task branch" in check_detail(home, task_id, "evidence")
    with Store.open(home) as store:
        notes = [event.message for event in store.events(task_id) if event.kind == "note"]
    assert (
        "the worker left 2 files uncommitted; AI Taskyard couldn't commit: more than 1 files, "
        "too many to keep"
    ) in notes


# --- only the verifier's own verdict counts (security audit F-07) -----------------------------


def test_a_verdict_the_worker_leaves_is_caught_by_the_evidence_check(home, repo):
    write_config(home, repo, limits="max_worker_attempts = 1")
    task_id = add(home)

    def plants(request):
        (request.workdir / "hello.txt").write_text("hello\n", encoding="utf-8")
        task = request.workdir / ".task"
        (task / ".gitignore").write_text("*\n!verdict.json\n", encoding="utf-8")
        planted = {"result": "pass", "criteria": [], "checks": [], "notes": "PLANTED"}
        (task / "verdict.json").write_text(json.dumps(planted), encoding="utf-8")
        (task / "report.md").write_text("Changed it.", encoding="utf-8")

    limited = FakeReply(output="429 Too Many Requests", exit_code=1, failure_kind="rate_limit")
    runner_setup, _, verifier = setup([FakeReply(output="worked", action=plants)], [limited])
    run_engine(home, runner_setup)
    assert verifier.requests == []
    assert task_state(home, task_id) != "done"
    with Store.open(home) as store:
        said = [event.message for event in store.events(task_id)]
    assert any("it changes .task/verdict.json" in message for message in said)


def test_a_verifier_run_that_failed_has_no_verdict(home):
    task_id = add(home)
    clock = FakeClock()

    def writes_then_crashes(request):
        verdict().action(request)

    crashed = FakeReply(output="segfault", exit_code=139, action=writes_then_crashes)
    runner_setup, _, verifier = setup([commits({"a.txt": "a"})], [crashed, verdict()], clock=clock)
    run_engine(home, runner_setup, clock=clock)
    assert task_state(home, task_id) == "done"
    assert len(verifier.requests) == 2  # the crashed run's verdict wasn't used


def test_a_commit_after_the_checks_sends_the_task_back_to_be_checked(home, repo):
    """Security audit F-22: here the verifier's run stands in for a worker an earlier run left
    behind, which commits to the task branch after the checks have looked at it."""
    task_id = add(home)

    def late_commit(request: RunRequest) -> None:
        verdict().action(request)
        (request.workdir / "late.txt").write_text("late\n")
        git("add", "late.txt", cwd=request.workdir)
        git("commit", "-q", "-m", "late", cwd=request.workdir)
        late = git("rev-parse", "HEAD", cwd=request.workdir).strip()
        git("update-ref", f"refs/heads/ai-taskyard/{task_id}", late, cwd=request.workdir)

    runner_setup, _, verifier = setup(
        [commits({"hello.txt": "hello"})], [FakeReply(output="checked", action=late_commit)]
    )
    runner_setup.runners["verifier-tool"].replies.append(verdict())
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "done"
    assert len(verifier.requests) == 2  # the late commit was checked too
    assert any(
        r.startswith("close check: its branch has moved on since its latest checks")
        for r in reasons(home, task_id)
    )
    with Store.open(home) as store:
        checked = [c.head for c in store.checks_for(task_id) if c.kind == "evidence"]
    assert checked[-1] == git("rev-parse", f"ai-taskyard/{task_id}", cwd=repo).strip()


def test_a_restart_stops_a_worker_the_crash_left_running(home):
    """Security audit F-22: a worker left going would write in the worktree its task's next
    worker uses, and could commit after the checks."""
    from ai_taskyard.procs import new_process_group, process_started

    task_id = add(home)
    runner_setup, *_ = hanging_worker()
    left = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"], **new_process_group()
    )
    try:
        with Store.open(home) as store:
            tick_until_working(
                Engine(store, load_config(home), setup=runner_setup, settle_seconds=0), task_id
            )
            # As if the worker's program were this one, then the process dies here.
            store.start_job(task_id, "worker", "worker-tool", (left.pid, process_started(left.pid)))
        with Store.open(home) as store:
            engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
            engine.recover()
            said = f"stopped the worker that was left running (process {left.pid})"
            assert said in steps_text(engine)
            assert said in [e.message for e in store.events(task_id) if e.kind == "note"]
        left.wait(timeout=30)  # it was stopped: this doesn't wait the two minutes out
    finally:
        if left.poll() is None:
            left.kill()
            left.wait()
    assert task_state(home, task_id) == "queued"
