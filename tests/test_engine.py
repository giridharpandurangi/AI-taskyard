"""The run loop end to end, with fake runners standing in for the AI tools."""

import json
import sys
from datetime import datetime

import pytest

from ai_taskyard.config import load_config
from ai_taskyard.intake.cli_input import add_from_cli
from ai_taskyard.loop import Engine, free_slots, next_in_queue
from ai_taskyard.runlock import RunLock
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import REQUIRED_ROLES, CheckResult, RunRequest
from ai_taskyard.runners.fake import FakeReply, FakeRunner
from ai_taskyard.store import Store
from ai_taskyard.worktrees import branch_commit, branch_exists
from gitrepo import TEST_IDENTITY, git, make_repo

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


def setup(worker_replies=(), verifier_replies=(), worker_check=True):
    worker = FakeRunner(
        "worker-tool",
        worker_replies,
        check_result=CheckResult(worker_check, "1.0" if worker_check else "no answer"),
    )
    verifier = FakeRunner("verifier-tool", verifier_replies)
    roles = {role: "worker-tool" for role in REQUIRED_ROLES}
    roles["verifier"] = "verifier-tool"
    runner_setup = RunnerSetup(
        runners={"worker-tool": worker, "verifier-tool": verifier}, roles=roles
    )
    return runner_setup, worker, verifier


def add(home, title="Fix the greeting", **kwargs) -> str:
    with Store.open(home) as store:
        return add_from_cli(store, load_config(home), title=title, project="app", **kwargs).id


def run_engine(home, runner_setup, **kwargs) -> Engine:
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0, **kwargs)
        engine.run_until_idle(poll_s=0.01)
        return engine


def task_state(home, task_id) -> str:
    with Store.open(home) as store:
        return store.get_task(task_id).state


def last_reason(home, task_id) -> str:
    with Store.open(home) as store:
        return [e.message for e in store.events(task_id) if e.kind == "state"][-1]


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
        "0001-worker.log",
        "0002-verifier.log",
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
    runner_setup, *_ = setup([commits({}, report="Did nothing")], [])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert "no commits on the task branch" in last_reason(home, task_id)


def test_missing_report_fails_the_evidence_check(home):
    task_id = add(home)
    runner_setup, *_ = setup([commits({"a.txt": "a"}, report="")], [])
    run_engine(home, runner_setup)
    assert "didn't write a report" in last_reason(home, task_id)


def test_forbidden_paths_and_secrets_fail_the_evidence_check(home):
    task_id = add(home)
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    files = {"secrets/prod.txt": "x", "config.py": f'AWS_KEY = "{key}"\n'}
    runner_setup, *_ = setup([commits(files)], [])
    run_engine(home, runner_setup)
    reason = last_reason(home, task_id)
    assert "it changes secrets/prod.txt, which is off limits ('secrets/')" in reason
    assert "config.py line 1 looks like it contains a secret (AWS access key)" in reason
    assert key not in reason


def test_worker_questions_wait_for_you(home):
    task_id = add(home)

    def asks(request):
        (request.workdir / ".task" / "questions.md").write_text("Which greeting: hi or hello?")

    runner_setup, *_ = setup([FakeReply(action=asks)], [])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert "Which greeting: hi or hello?" in last_reason(home, task_id)
    assert "Which greeting" in (home / "tasks" / task_id / "questions.md").read_text()


def test_a_crashed_worker_waits_for_you(home):
    task_id = add(home)
    runner_setup, *_ = setup([FakeReply(output="boom: out of memory", exit_code=3)], [])
    run_engine(home, runner_setup)
    reason = last_reason(home, task_id)
    assert "the worker run failed: the tool stopped with an error (exit code 3)" in reason
    assert "boom: out of memory" in reason


def test_a_retry_carries_on_in_the_same_worktree(home, repo):
    task_id = add(home)
    runner_setup, worker, _ = setup(
        [commits({"a.txt": "first"}, report=""), commits({"b.txt": "second"})], [verdict()]
    )
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"  # no report the first time
    with Store.open(home) as store:
        store.set_state(task_id, "queued", "retry")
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


# --- verifier problems -----------------------------------------------------------------------


def test_a_failing_verdict_waits_for_you(home):
    task_id = add(home)
    runner_setup, *_ = setup([commits({"a.txt": "a"})], [verdict("fail", met=False)])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    reason = last_reason(home, task_id)
    assert "the verifier failed the work (verdict-1.json)" in reason
    assert "The change does what the task asks." in reason
    saved = json.loads((home / "tasks" / task_id / "verdict-1.json").read_text())
    assert saved["result"] == "fail"
    notes = (home / "tasks" / task_id / "notes.md").read_text()  # for the worker's next run
    assert "## The verifier failed round 1" in notes
    assert "- Not met: The change does what the task asks.\n  Evidence: checked" in notes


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
    runner_setup, *_ = setup([commits({"failing.txt": "t_old t_new"})], [verdict()])
    run_engine(home, runner_setup)
    assert task_state(home, task_id) == "needs_you"
    assert "tests by code: 1 test(s) fail that passed before: t_new" in last_reason(home, task_id)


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
        engine.tick()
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
        engine.tick()
        assert task_state(home, task_id) == "working"
        store.set_state(task_id, "cancelled", "cancelled by you")
        engine.tick()
        assert engine.jobs == {}
        assert store.jobs() == []
        assert (home / "tasks" / task_id / "runs" / "0001-worker.log").is_file()
    assert "stopped" in (home / "tasks" / task_id / "runs" / "0001-worker.log").read_text()


def test_ctrl_c_stops_workers_and_says_how_to_go_on(home):
    task_id = add(home)
    runner_setup, *_ = hanging_worker()

    def interrupt(seconds):
        raise KeyboardInterrupt

    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        engine.run_forever(sleep=interrupt)
    assert task_state(home, task_id) == "needs_you"
    assert f"`ai-taskyard retry {task_id}` starts it again" in last_reason(home, task_id)


def test_a_restart_finds_what_a_crash_interrupted(home):
    task_id = add(home)
    runner_setup, *_ = hanging_worker()
    with Store.open(home) as store:
        Engine(store, load_config(home), setup=runner_setup, settle_seconds=0).tick()
        # the process dies here: no stop, no clean-up
    with Store.open(home) as store:
        engine = Engine(store, load_config(home), setup=runner_setup, settle_seconds=0)
        engine.recover()
        assert store.get_task(task_id).state == "needs_you"
        assert "interrupted" in last_reason(home, task_id)
        assert store.jobs() == []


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
