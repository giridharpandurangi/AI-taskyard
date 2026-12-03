"""The splitter (SPEC.md 6.1): one input asking for several things becomes several tasks, after
your OK for an untrusted source; when it can't help, the input stays one task. A fake runner
stands in for the AI tool."""

import json
import os
import time

import pytest

from ai_taskyard.cli import _print_summary, main
from ai_taskyard.config import load_config
from ai_taskyard.intake.base import Intake
from ai_taskyard.intake.split import MAX_SPLIT_TASKS, SPLIT_RUN_MINUTES, Splitter, read_answer
from ai_taskyard.loop import Engine
from ai_taskyard.models import Task
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import REQUIRED_ROLES, FailureKind
from ai_taskyard.runners.fake import FakeClock, FakeReply, FakeRunner
from ai_taskyard.store import Store, now

CONFIG = """
[projects.app]
path = "{repo}"

[intake.folder]
trusted = {trusted}
{limits}"""

TWO_THINGS = """Changes for the example app

1. Add a dark mode switch to the settings page.
2. Fix the spelling of "recieve" on the sign-up page.
"""


def configure(home, trusted=True, limits=""):
    text = CONFIG.format(
        repo=(home.parent / "repo").as_posix(), trusted=str(trusted).lower(), limits=limits
    )
    (home / "config.toml").write_text(text, encoding="utf-8")


@pytest.fixture
def home(tmp_path):
    workspace = tmp_path / "home"
    assert main(["--workspace", str(workspace), "init"]) == 0
    configure(workspace)
    return workspace


def drop(home, name="changes.md", text=TWO_THINGS):
    path = home / "inbox" / name
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - 60
    os.utime(path, (stamp, stamp))


def answer(*titles, before="Here you go:\n", after="\nDone."):
    """A splitter that finds these requests, printed the way AI tools often do."""
    tasks = [
        {"title": title, "what": f"{title}, please.", "done_when": [f"- {title} works"]}
        for title in titles
    ]
    return FakeReply(output=f"{before}```json\n{json.dumps({'tasks': tasks})}\n```{after}")


TWO = answer("Add a dark mode switch", "Fix the spelling of recieve")


class Harness:
    """Intake and the splitter on a fake clock, without the rest of the run loop."""

    def __init__(self, home, replies=(), roles=None, patterns=()):
        self.clock = FakeClock()
        self.store = Store.open(home)
        self.config = load_config(home)
        self.runner = FakeRunner(
            "splitter-tool",
            replies,
            clock=self.clock,
            sleep=self.clock.sleep,
            startup_patterns=patterns,
        )
        roles = {"splitter": "splitter-tool"} if roles is None else roles
        self.setup = RunnerSetup(runners={"splitter-tool": self.runner}, roles=roles)
        self.said: list[str] = []
        self.splitter = self.new_splitter()
        self.intake = Intake(self.store, self.config, settle_seconds=0, clock=self.clock)

    def new_splitter(self) -> Splitter:
        return Splitter(
            self.store,
            self.config,
            self.setup,
            clock=self.clock,
            say=lambda task_id, text: self.said.append(text),
            pause_runner=self.store.pause_runner,
        )

    def take_in(self):
        return self.intake.check(force=True)

    def settle(self, step_s=30.0):
        """Tick until the splitter has nothing left to do now; waits take no real time."""
        for _ in range(500):
            self.splitter.tick("")
            if self.splitter.busy:
                self.clock.advance(step_s)
                continue
            wait = self.splitter.next_retry_in()
            if wait is None:
                return
            self.clock.advance(wait)
        raise AssertionError("the splitter never settled")

    def state(self, task_id):
        return self.store.get_task(task_id).state

    def notes(self, task_id):
        return [e.message for e in self.store.events(task_id) if e.kind == "note"]

    def task(self, task_id) -> Task:
        return Task.from_markdown(self.store.task_file(task_id).read_text(encoding="utf-8"))


@pytest.fixture
def harness(home):
    made = []

    def make(replies=(), **kwargs):
        made.append(Harness(home, replies, **kwargs))
        return made[-1]

    yield make
    for each in made:
        each.store.close()


# --- splitting ---------------------------------------------------------------------------------


def test_an_input_asking_for_two_things_becomes_two_tasks(harness, home):
    h = harness([TWO])
    drop(home)
    (task,) = h.take_in().tasks
    assert h.state(task.id) == "queued"
    assert h.splitter.holds(task.id)  # it doesn't leave the queue before the splitter is done

    h.settle()
    assert [row.id for row in h.store.list_tasks()] == ["T-0001", "T-0002"]
    first, second = h.task("T-0001"), h.task("T-0002")
    assert (first.title, second.title) == ("Add a dark mode switch", "Fix the spelling of recieve")
    assert first.what == "Add a dark mode switch, please."
    assert first.done_when == "- Add a dark mode switch works"
    assert h.store.get_task("T-0001").title == "Add a dark mode switch"
    for row in h.store.list_tasks():
        assert (row.state, row.source_id, row.project, row.trust) == (
            "queued",
            "S-0001",
            "app",
            "trusted",
        )
    assert (home / "tasks" / "T-0002" / "source" / "changes.md").is_file()  # the original
    assert not h.splitter.holds("T-0001")
    assert h.store.splits()[0].outcome == "split into 2 tasks: T-0001, T-0002"
    assert (
        "split by the splitter: its input asks for 2 things, now tasks T-0001, T-0002; this "
        "task is the first" in h.notes("T-0001")
    )
    assert (
        h.store.events("T-0002")[0].message == "split from T-0001's input (S-0001) by the splitter"
    )
    assert h.store.events("T-0002")[-1].message == "folder is a trusted source"
    assert h.said[-2:] == [
        "splitter: its input asks for 2 things, now tasks T-0001, T-0002. This one is: Add a "
        "dark mode switch",
        "split from T-0001's input: Fix the spelling of recieve",
    ]

    (request,) = h.runner.requests
    assert request.role == "splitter"
    assert request.timeout_s == SPLIT_RUN_MINUTES * 60
    assert "came in through the inbox folder, as the file changes.md" in request.prompt
    assert "----- BEGIN INPUT -----\nChanges for the example app\n" in request.prompt
    assert not request.workdir.exists()  # its empty working folder is removed afterwards
    assert (home / "tasks" / "T-0001" / "runs" / "0001-splitter.log").is_file()
    assert h.store.task_runs("T-0001") == 1


def test_one_request_stays_one_task(harness, home):
    h = harness([answer("Changes for the example app")])
    drop(home)
    h.take_in()
    h.settle()
    assert [row.id for row in h.store.list_tasks()] == ["T-0001"]
    assert h.task("T-0001").what == TWO_THINGS.strip()  # left as it came in
    assert "splitter: it asks for one thing, so it stays one task" in h.notes("T-0001")
    assert not h.splitter.holds("T-0001")


@pytest.mark.parametrize(
    "text",
    [
        "---\ntitle: Fix the header\n---\nThe header is broken.\n",  # a title in front matter
        "Fix the header\n\n## What\nIt's broken.\n",  # a task's sections
        "Fix the header\n\n## Done when\n- It shows.\n",
        "",  # nothing to split
    ],
)
def test_task_files_and_empty_files_arent_split(harness, home, text):
    h = harness()
    drop(home, "task.md", text)
    h.take_in()
    assert h.store.splits() == []


def test_front_matter_without_a_title_is_still_split(harness, home):
    h = harness([TWO])
    drop(home, text="---\npriority: high\n---\n" + TWO_THINGS)
    h.take_in()
    h.settle()
    assert [(row.id, row.priority) for row in h.store.list_tasks()] == [
        ("T-0001", "high"),
        ("T-0002", "high"),
    ]


def test_typed_and_unreadable_input_isnt_split(harness, home, tmp_path):
    h = harness()
    notes = tmp_path / "notes.md"
    notes.write_text(TWO_THINGS, encoding="utf-8")
    assert (
        main(
            [
                "--workspace",
                str(home),
                "add",
                "Two things",
                "--project",
                "app",
                "--file",
                str(notes),
            ]
        )
        == 0
    )
    drop(home, "picture.png", "not a picture")
    h.take_in()
    assert len(h.store.list_tasks()) == 2
    assert h.store.splits() == []


# --- trust -------------------------------------------------------------------------------------


def test_an_untrusted_input_is_split_only_after_you_approve_it(harness, home, capsys):
    configure(home, trusted=False)
    h = harness([TWO])
    drop(home)
    h.take_in()
    h.settle()
    assert h.runner.requests == []  # no AI reads it before you've looked at it
    assert h.state("T-0001") == "awaiting_approval"

    capsys.readouterr()
    assert main(["--workspace", str(home), "approve", "T-0001"]) == 0
    assert "First the splitter checks whether its input asks for several things" in (
        capsys.readouterr().out
    )
    h.settle()
    assert len(h.runner.requests) == 1
    second = h.store.get_task("T-0002")
    assert (second.state, second.trust, second.risk) == ("queued", "needs-approval", "normal")
    assert h.store.events("T-0002")[-1].message == "its input was approved with T-0001"


def test_a_rejected_input_is_never_split(harness, home):
    configure(home, trusted=False)
    h = harness()
    drop(home)
    h.take_in()
    assert main(["--workspace", str(home), "reject", "T-0001"]) == 0
    h.settle()
    assert h.runner.requests == []
    (item,) = h.store.splits()
    assert (item.step, item.outcome) == ("dropped", "the task was cancelled first")


def test_a_task_cancelled_while_the_splitter_runs_isnt_split(harness, home):
    h = harness([FakeReply(output=TWO.output, duration_s=60)])
    drop(home)
    h.take_in()
    h.splitter.tick("")
    assert h.splitter.busy
    h.store.set_state("T-0001", "cancelled", "cancelled by you")
    h.settle()
    assert [row.id for row in h.store.list_tasks()] == ["T-0001"]
    assert h.store.splits()[0].step == "dropped"


# --- when the splitter can't help ----------------------------------------------------------


def test_an_unusable_answer_is_asked_for_again(harness, home):
    h = harness(["I think it's two things.", TWO])
    drop(home)
    h.take_in()
    h.settle()
    assert len(h.store.list_tasks()) == 2
    assert (
        "the splitter's answer couldn't be used (it printed no JSON shaped "
        '{"tasks": [...]}); asking again' in h.said
    )


def test_two_unusable_answers_leave_it_one_task(harness, home):
    h = harness(["no idea", '{"tasks": []}'])
    drop(home)
    h.take_in()
    h.settle()
    assert [row.id for row in h.store.list_tasks()] == ["T-0001"]
    assert h.state("T-0001") == "queued"
    assert not h.splitter.holds("T-0001")
    assert (
        "not split, so it stays one task: the splitter's answer couldn't be used, 2 times: it "
        "listed no tasks" in h.notes("T-0001")
    )


def test_a_crash_is_tried_again_once(harness, home):
    h = harness([FakeReply(output="boom", exit_code=1), TWO])
    drop(home)
    h.take_in()
    start = h.clock.now
    h.settle()
    assert len(h.store.list_tasks()) == 2
    assert h.clock.now - start >= 60  # it waited a minute first
    assert any(text.startswith("the splitter failed; trying again in 1 min") for text in h.said)


def test_two_crashes_in_a_row_leave_it_one_task(harness, home):
    h = harness([FakeReply(output="boom", exit_code=1)] * 2)
    drop(home)
    h.take_in()
    h.settle()
    assert len(h.store.list_tasks()) == 1
    (note,) = [n for n in h.notes("T-0001") if n.startswith("not split")]
    assert note.startswith("not split, so it stays one task: the splitter failed twice in a row")


def test_a_run_out_of_time_is_tried_again(harness, home):
    """It prints only at the end, so a quiet run is left alone until its time is up."""
    h = harness([FakeReply(hang=True, silent=True), TWO])
    drop(home)
    h.take_in()
    h.settle()
    assert len(h.store.list_tasks()) == 2
    assert not any(text.startswith("watcher:") for text in h.said)
    assert any(text.startswith("the splitter ran out of time") for text in h.said)


def test_a_slow_quiet_answer_isnt_stopped(harness, home):
    h = harness([FakeReply(output=TWO.output, silent=True, duration_s=300)])
    drop(home)
    h.take_in()
    h.settle()
    assert len(h.store.list_tasks()) == 2


def test_a_sign_in_prompt_pauses_the_runner_and_it_stays_one_task(harness, home):
    stuck = FakeReply(output="Please sign in to continue", hang=True, quiet_after_s=0)
    h = harness([stuck], patterns=["sign in"])
    drop(home)
    h.take_in()
    h.settle()
    assert "splitter-tool" in h.store.paused_runners()
    assert any(text.startswith('watcher: the splitter showed "sign in"') for text in h.said)
    assert len(h.store.list_tasks()) == 1
    assert any(
        n.startswith("not split, so it stays one task: the splitter got stuck")
        for n in (h.notes("T-0001"))
    )


def test_a_login_problem_pauses_the_runner(harness, home):
    h = harness([FakeReply(output="not logged in", exit_code=1, failure_kind=FailureKind.AUTH)])
    drop(home)
    h.take_in()
    h.settle()
    assert "splitter-tool" in h.store.paused_runners()
    assert (
        "not split, so it stays one task: the splitter isn't signed in, or its login expired"
        in h.notes("T-0001")
    )


def test_a_paused_runner_isnt_waited_for(harness, home):
    h = harness()
    h.store.pause_runner("splitter-tool", "its login expired")
    drop(home)
    h.take_in()
    h.settle()
    assert h.runner.requests == []
    assert (
        "not split, so it stays one task: the splitter's runner splitter-tool is paused"
        in h.notes("T-0001")
    )


def test_no_splitter_runner_set(harness, home):
    h = harness(roles={})
    drop(home)
    h.take_in()
    h.settle()
    assert (
        "not split, so it stays one task: no runner set for the splitter role in [roles]"
        in h.notes("T-0001")
    )


def test_too_many_requests_stay_one_task(harness, home):
    titles = [f"Change {n}" for n in range(1, MAX_SPLIT_TASKS + 2)]
    h = harness([answer(*titles)])
    drop(home)
    h.take_in()
    h.settle()
    assert len(h.store.list_tasks()) == 1
    assert (
        "not split, so it stays one task: the splitter found 11 requests, more than the 10 one "
        "input may become" in h.notes("T-0001")
    )


def test_daily_limits_make_it_wait(harness, home, capsys):
    configure(home, limits="\n[limits]\ndaily_max_runs = 1\n")
    h = harness([TWO])
    drop(home)
    h.take_in()
    h.store.record_run(
        task_id="T-0001",
        role="worker",
        runner="x",
        started=now(),
        duration_s=1.0,
        exit_code=0,
        failure_kind=None,
        cost=None,
    )
    h.settle()
    h.settle()
    assert h.runner.requests == []
    assert h.splitter.holds("T-0001")
    assert h.said.count("splitting waits: today's limit of 1 AI runs is used up") == 1
    capsys.readouterr()
    _print_summary(h.store)  # what `run --once` ends with
    assert (
        "The splitter still has 1 input to check for several requests (T-0001); `ai-taskyard "
        "run` goes on with it." in capsys.readouterr().out
    )


# --- stopping and starting again ------------------------------------------------------------


def test_ctrl_c_stops_the_splitter_and_it_runs_again(harness, home):
    h = harness([FakeReply(hang=True), TWO])
    drop(home)
    h.take_in()
    h.splitter.tick("")
    assert h.splitter.busy
    h.splitter.stop("AI Taskyard was stopped (Ctrl-C)")
    assert not h.splitter.busy
    assert h.splitter.holds("T-0001")
    h.settle()
    assert len(h.store.list_tasks()) == 2


def test_a_restart_finds_a_splitter_run_cut_short(harness, home):
    h = harness([FakeReply(hang=True), TWO])
    drop(home)
    h.take_in()
    h.splitter.tick("")
    assert h.splitter.busy  # ... and then AI Taskyard stops without a chance to tidy up
    h.splitter = h.new_splitter()
    h.splitter.recover()
    assert (
        "interrupted: AI Taskyard stopped while the splitter was running; it runs again"
        in h.notes("T-0001")
    )
    log = home / "tasks" / "T-0001" / "runs" / "0001-splitter.log"
    assert "failure: interrupted" in log.read_text(encoding="utf-8")
    h.settle()
    assert len(h.store.list_tasks()) == 2


# --- through the run loop ------------------------------------------------------------------


def test_split_tasks_leave_the_queue_after_the_splitter(home):
    """`run --once`: the input is split first, then each task goes on to preflight (which
    stops it here: the test config's project folder doesn't exist)."""
    splitter = FakeRunner("splitter-tool", [TWO])
    other = FakeRunner("other-tool", default="unused")
    roles = dict.fromkeys(REQUIRED_ROLES, "other-tool")
    roles["splitter"] = "splitter-tool"
    setup = RunnerSetup(runners={"splitter-tool": splitter, "other-tool": other}, roles=roles)
    leftover = home / "worktrees" / "splitter-9"
    leftover.mkdir(parents=True)
    drop(home)
    with Store.open(home) as store:
        Engine(store, load_config(home), setup=setup, settle_seconds=0).run_until_idle(poll_s=0.001)
        for task_id in ("T-0001", "T-0002"):
            assert store.get_task(task_id).state == "needs_you"
            messages = [event.message for event in store.events(task_id)]
            assert any(m.startswith("split ") for m in messages)
            preflight = messages.index("readiness checks started")
            assert all(not m.startswith("split ") for m in messages[preflight:])
    assert other.requests == []
    assert not leftover.exists()  # an interrupted run's folder is swept away


def test_show_says_what_the_input_became(harness, home, capsys):
    h = harness([TWO])
    drop(home)
    h.take_in()
    capsys.readouterr()
    main(["--workspace", str(home), "show", "T-0001"])
    assert "Split:    waiting for the splitter" in capsys.readouterr().out
    h.settle()
    main(["--workspace", str(home), "show", "T-0002"])
    assert "Split:    its input became tasks T-0001, T-0002" in capsys.readouterr().out


# --- reading the answer ----------------------------------------------------------------------


def test_the_answer_is_the_last_tasks_json_printed():
    echoed = 'The example was {"tasks": [{"title": "Echoed"}]}.\n'
    output = echoed + 'Answer: {"tasks": [{"title": "Real", "what": "Do it"}]} and that is all'
    (request,), problem = read_answer(output)
    assert problem == ""
    assert (request.title, request.what, request.done_when) == ("Real", "Do it", "")


def test_an_answer_is_tidied():
    long_title = "Make " + "the page faster " * 10
    output = json.dumps(
        {
            "tasks": [
                {"title": long_title, "what": "", "done_when": "- It loads in a second\n\n"},
                {"title": "", "what": "Fix the footer.\nIt overlaps.", "done_when": []},
            ]
        }
    )
    (first, second), problem = read_answer(output)
    assert problem == ""
    assert len(first.title) == 80 and first.title.endswith("...")
    assert first.what == first.title
    assert first.done_when == "- It loads in a second"
    assert (second.title, second.what) == ("Fix the footer.", "Fix the footer.\nIt overlaps.")


@pytest.mark.parametrize(
    ("output", "problem"),
    [
        ("", 'it printed no JSON shaped {"tasks": [...]}'),
        ('{"task": []}', 'it printed no JSON shaped {"tasks": [...]}'),
        ('{"tasks": [}', 'it printed no JSON shaped {"tasks": [...]}'),
        ('{"tasks": []}', "it listed no tasks"),
        ('{"tasks": ["Fix it"]}', "task 1 isn't a JSON object"),
        ('{"tasks": [{"title": "A"}, {"what": " "}]}', "task 2 has no title and no text"),
        (
            '{"tasks": [{"title": "A", "done_when": [1]}]}',
            "task 1's done_when isn't a list of lines",
        ),
    ],
)
def test_answers_that_cant_be_used(output, problem):
    assert read_answer(output) == ([], problem)
