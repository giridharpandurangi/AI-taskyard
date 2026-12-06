import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

from ai_taskyard import worktrees
from ai_taskyard.checks import (
    SPLIT_DONE,
    SPLIT_IS_CHILD,
    check_plan,
    close_check,
    criteria_to_judge,
    evidence_check,
    judge_tests,
    list_items,
    parse_plan,
    path_matches,
    read_verdict,
    set_plan_risk,
    task_criteria,
)
from ai_taskyard.config import Project
from ai_taskyard.models import Task
from ai_taskyard.procs import ShellOutcome
from ai_taskyard.store import Baseline, Store
from gitrepo import commit_file, git, make_repo

GOOD_PLAN = """\
# Plan for T-0001

## Goal
Make the upload step retry brief network errors.

## Risk
normal

## Done when
- Upload retries up to 3 times on connection errors.
- Existing tests pass, and a new test covers the retry.
- The retry delay doubles each time.

## Steps
1. Wrap the upload call in a retry loop with backoff.
2. Add a test that fakes two connection errors.

## Risks
- Retrying a non-idempotent upload could send it twice.
"""


def task(done_when: str = "") -> Task:
    return Task(
        id="T-0001",
        title="Add retries to the upload step",
        project="app",
        source="cli",
        source_id="S-0001",
        trust="trusted",
        risk=None,
        priority="normal",
        created=datetime(2026, 12, 2, 10, 0).astimezone(),
        what="The upload step fails on brief network errors.",
        done_when=done_when,
    )


YOUR_CRITERIA = (
    "- Upload retries up to 3 times on connection errors.\n"
    "- Existing tests pass, and a new test covers the retry.\n"
)


def test_complete_plan_passes():
    result = check_plan(GOOD_PLAN, task(YOUR_CRITERIA))
    assert result.ok, result.problems


def test_parse_plan():
    plan = parse_plan(GOOD_PLAN)
    assert plan.goal == "Make the upload step retry brief network errors."
    assert len(plan.done_when) == 3
    assert plan.steps[1] == "Add a test that fakes two connection errors."
    assert plan.sections["risk"] == "normal"


@pytest.mark.parametrize(
    "remove, problem",
    [
        ("## Goal\nMake the upload step retry brief network errors.\n", "no goal"),
        (
            "## Steps\n1. Wrap the upload call in a retry loop with backoff.\n"
            "2. Add a test that fakes two connection errors.\n",
            "no steps",
        ),
    ],
)
def test_missing_section(remove, problem):
    plan = GOOD_PLAN.replace(remove, "")
    assert plan != GOOD_PLAN
    result = check_plan(plan, task())
    assert not result.ok
    assert any(problem in p for p in result.problems)


def test_done_when_needs_a_list_item():
    plan = GOOD_PLAN.split("## Done when")[0] + "## Done when\nIt works.\n\n## Steps\n1. Do it.\n"
    result = check_plan(plan, task())
    assert result.problems == [
        "it has no acceptance criteria (a `## Done when` section with at least one `- item`)"
    ]


def test_empty_plan():
    assert check_plan("  \n", task()).problems == ["plan.md is empty"]


def test_dropping_your_criterion_fails():
    plan = GOOD_PLAN.replace("- Existing tests pass, and a new test covers the retry.\n", "")
    result = check_plan(plan, task(YOUR_CRITERIA))
    assert result.problems == [
        "it leaves out your 'done when' item: Existing tests pass, and a new test covers the retry."
    ]


def test_criteria_match_loosely_and_may_be_extended():
    plan = GOOD_PLAN.replace(
        "- Upload retries up to 3 times on connection errors.",
        "- [ ] upload  retries up to 3 times on connection errors (in `upload.py`)",
    )
    assert check_plan(plan, task(YOUR_CRITERIA)).ok


def test_acceptance_criteria_heading_is_accepted():
    plan = GOOD_PLAN.replace("## Done when", "## Acceptance criteria")
    assert check_plan(plan, task(YOUR_CRITERIA)).ok


def test_task_criteria_written_as_paragraphs():
    done_when = "Upload retries up to 3 times\non connection errors.\n\nThe retry delay doubles."
    assert task_criteria(task(done_when)) == [
        "Upload retries up to 3 times on connection errors.",
        "The retry delay doubles.",
    ]
    assert check_plan(GOOD_PLAN, task(done_when)).ok  # "doubles each time" keeps "doubles"


def test_list_items_take_linear_time():
    """Security audit F-20: a bullet followed only by spaces used to take quadratic time."""
    started = time.process_time()
    items = list_items("## Done when\n- " + " " * 1_000_000 + "\n- hello.txt says hello\n")
    assert time.process_time() - started < 5  # quadratic took minutes
    assert items == ["hello.txt says hello"]
    assert list_items("- [ ] a  \n-   b\t\n1. c") == ["a", "b", "c"]


def test_list_items():
    text = "- one\n  wrapped\n* two\n3) three\n\nnot an item\n+ [x] four\n"
    assert list_items(text) == ["one wrapped", "two", "three", "four"]


# --- evidence check -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, rule, matches",
    [
        ("secrets/prod.txt", "secrets/", True),
        ("app/secrets/prod.txt", "secrets/", True),  # a folder anywhere
        ("mysecrets/prod.txt", "secrets/", False),
        ("secrets", "secrets/", False),  # a file, not a folder
        (".env", ".env", True),
        ("app/.env", ".env", True),  # a name anywhere
        ("app/.env.example", ".env", False),
        ("deploy/prod.yml", "deploy", True),  # a bare name also covers a folder
        ("deploy/prod.yml", "deploy/*.yml", True),
        ("app/deploy/prod.yml", "deploy/*.yml", False),  # a slash anchors it to the root
        ("Makefile", "/Makefile", True),
        ("app/Makefile", "/Makefile", False),
        ("app/Makefile", "Makefile", True),
        ("src/a.lock", "*.lock", True),
        (".ci/build.yml", "./.ci/", True),
        ("src/x", "", False),
        # Letter case doesn't matter: on macOS and Windows these open as the named folder or
        # file (security audit F-05).
        (".Gemini/settings.json", ".gemini/", True),
        (".CODEX/config.toml", ".codex/", True),
        ("agents.md", "AGENTS.md", True),
        ("Claude.md", "CLAUDE.md", True),
        ("Deploy/prod.yml", "deploy/", True),
        ("App/SECRETS/a.txt", "secrets/", True),
        ("MAKEFILE", "/Makefile", True),
    ],
)
def test_path_matches(path, rule, matches):
    assert path_matches(path, rule) is matches


@pytest.fixture
def project(tmp_path):
    repo = make_repo(tmp_path / "repo", {"README.md": "hi\n"})
    return Project(name="app", path=repo, forbidden_paths=["secrets/"], high_risk_paths=["deploy/"])


def base_and_head(project, files: dict[str, str]) -> tuple[str, str]:
    base = git("rev-parse", "HEAD", cwd=project.path).strip()
    head = base
    for name, text in files.items():
        (project.path / name).parent.mkdir(parents=True, exist_ok=True)
        head = commit_file(project.path, name, text)
    return base, head


def test_evidence_check_passes_good_work(project):
    base, head = base_and_head(project, {"hello.txt": "hello\n"})
    result = evidence_check(project, base, head, "Added hello.txt.")
    assert result.ok, result.problems
    assert result.high_risk_paths == []


def test_evidence_check_lists_every_problem(project):
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    files = {"secrets/a.txt": "x\n", "deploy/b.yml": "y\n", "c.py": f'KEY = "{key}"\n'}
    base, head = base_and_head(project, files)
    result = evidence_check(project, base, head, "")
    assert result.problems == [
        "the worker didn't write a report (.task/report.md)",
        "it changes secrets/a.txt, which is off limits ('secrets/')",
        "c.py line 1 looks like it contains a secret (AWS access key)",
    ]
    assert result.high_risk_paths == ["deploy/b.yml"]


def test_evidence_check_rejects_a_change_to_the_task_folder(project):
    """Security audit F-07: .task/ is AI Taskyard's own folder, in any letter case."""
    base, head = base_and_head(project, {".task/verdict.json": "{}\n", "ok.txt": "ok\n"})
    result = evidence_check(project, base, head, "Did it.")
    assert result.problems == [
        "it changes .task/verdict.json: .task/ is AI Taskyard's own folder, never part of a change"
    ]
    assert path_matches(".TASK/verdict.json", "/.task")
    assert not path_matches("docs/.task/notes.md", "/.task")


KEY = "AKIA" + "ABCDEFGHIJKLMNOP"  # built from pieces so this file holds no real-looking key


def commit_to_index(repo: Path, name: str, text: str) -> str:
    """Commit a file through git's index only, so its name needn't be valid on this system."""
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        input=text,
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # Windows git refuses such names unless told the working tree won't hold them.
    no_check = ["-c", "core.protectNTFS=false"]
    git(*no_check, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", cwd=repo)
    git("commit", "-q", "-m", f"add {name}", cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).strip()


def test_evidence_check_reads_every_file_name_git_may_quote(project):
    """Security audit F-28: names git quotes, or writes with a tab after, were skipped."""
    base, head = base_and_head(
        project, {"données.env": f"A={KEY}\n", "with space.env": f"B={KEY}\n"}
    )
    head = commit_to_index(project.path, 'odd"name\\x.env', f"C={KEY}\n")
    result = evidence_check(project, base, head, "Did it.")
    assert sorted(result.problems) == [
        f"{name} line 1 looks like it contains a secret (AWS access key)"
        for name in ("données.env", 'odd"name\\x.env', "with space.env")
    ]


def test_evidence_check_reads_added_lines_that_look_like_headers(project):
    """Security audit F-28: an added line starting '++ ' looked like the next file's header."""
    text = "x\n++ counter\n+++ b/other.txt\n" + f"KEY = {KEY}\n"
    base, head = base_and_head(project, {"notes.txt": text})
    result = evidence_check(project, base, head, "Did it.")
    assert result.problems == ["notes.txt line 4 looks like it contains a secret (AWS access key)"]


def test_evidence_check_counts_lines_as_git_does(project):
    """Only a newline ends a line: a form feed or a lone carriage return doesn't."""
    base, head = base_and_head(project, {"page.txt": f"one\x0ctwo\rthree\r\n{KEY}\r\n"})
    result = evidence_check(project, base, head, "Did it.")
    assert result.problems == ["page.txt line 2 looks like it contains a secret (AWS access key)"]


def test_evidence_check_ignores_the_users_diff_settings(project):
    git("config", "diff.noprefix", "true", cwd=project.path)
    git("config", "diff.mnemonicPrefix", "true", cwd=project.path)
    git("config", "core.quotePath", "true", cwd=project.path)
    base, head = base_and_head(project, {"c.py": f"KEY = '{KEY}'\n"})
    result = evidence_check(project, base, head, "Did it.")
    assert result.problems == ["c.py line 1 looks like it contains a secret (AWS access key)"]


def test_evidence_check_fails_a_change_too_big_to_check(project, monkeypatch):
    """Security audit F-14: the diff is read as it comes, and only up to a limit."""
    monkeypatch.setattr(worktrees, "MAX_CHECKED_DIFF", 5_000)
    base, head = base_and_head(project, {"big.txt": "line\n" * 2_000})
    result = evidence_check(project, base, head, "Did it.")
    assert result.problems == [
        "the change is too big to check (more than 0 MB of diff); a file that big belongs "
        "outside the repository"
    ]
    monkeypatch.setattr(worktrees, "MAX_CHECKED_DIFF", 50_000)
    assert evidence_check(project, base, head, "Did it.").ok


def test_evidence_check_reads_every_commit_for_secrets(project):
    """Security audit F-16: a key added, then taken out, stays in the branch's history."""
    base, added = base_and_head(project, {"config.py": f"KEY = '{KEY}'\n"})
    head = commit_file(project.path, "config.py", "KEY = os.environ['KEY']\n", "take it out")
    result = evidence_check(project, base, head, "Did it.")
    assert result.problems == [
        f"commit {added[:12]} adds what looks like a secret (AWS access key) to config.py; a "
        "later commit takes it out, but it stays in the branch's history. Make the branch again "
        "without it, from the commit it started at"
    ]
    # A key still there is named once, where it is now.
    head = commit_file(project.path, "config.py", f"\nKEY = '{KEY}'\n", "put it back")
    assert evidence_check(project, base, head, "Did it.").problems == [
        "config.py line 2 looks like it contains a secret (AWS access key)"
    ]


def commit_link(repo: Path, name: str, target: str) -> str:
    """Commit a symbolic link through git's index (it works where links can't be made)."""
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        input=target,
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    git("update-index", "--add", "--cacheinfo", f"120000,{blob},{name}", cwd=repo)
    git("commit", "-q", "-m", f"link {name}", cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).strip()


def test_evidence_check_treats_a_link_as_the_folder_it_opens_as(project):
    """Security audit F-17: a link named secrets passed the folder rule 'secrets/'."""
    base, _ = base_and_head(project, {"notes/agent/settings.json": "{}\n"})
    commit_link(project.path, "secrets", "notes/agent")
    head = commit_link(project.path, "deploy", "ops")
    result = evidence_check(project, base, head, "Did it.")
    assert result.problems == ["it changes secrets, which is off limits ('secrets/')"]
    assert result.high_risk_paths == ["deploy"]
    assert path_matches("secrets", "secrets/", link=True)
    assert not path_matches("secrets", "secrets/")  # a plain file of that name


def test_evidence_check_without_commits(project):
    base, head = base_and_head(project, {})
    assert evidence_check(project, base, head, "Done.").problems == [
        "there are no commits on the task branch"
    ]


# --- the verifier's verdict ---------------------------------------------------------------

CRITERIA = ["Upload retries up to 3 times.", "Existing tests pass."]


def verdict_json(result="pass", met=(True, True), **extra) -> str:
    items = [
        {"text": text, "met": ok, "evidence": "seen"}
        for text, ok in zip(CRITERIA, met, strict=True)
    ]
    return json.dumps({"result": result, "criteria": items, "checks": [], "notes": "", **extra})


def test_read_a_passing_verdict():
    verdict, problem = read_verdict(verdict_json(), CRITERIA)
    assert problem == ""
    assert verdict.passed
    assert verdict.failed == []


def test_pass_with_an_unmet_criterion_is_a_fail():
    verdict, _ = read_verdict(verdict_json("pass", met=(True, False)), CRITERIA)
    assert not verdict.passed
    assert verdict.failed == ["Existing tests pass."]


def test_fail_with_every_criterion_met_is_still_a_fail():
    verdict, _ = read_verdict(verdict_json("fail"), CRITERIA)
    assert not verdict.passed


def test_verdict_in_a_code_fence_is_accepted():
    verdict, problem = read_verdict(f"```json\n{verdict_json()}\n```\n", CRITERIA)
    assert problem == ""
    assert verdict.passed


def test_verdict_criteria_match_loosely():
    text = verdict_json().replace("Upload retries up to 3 times.", "upload  RETRIES up to 3 times")
    assert read_verdict(text, CRITERIA)[0] is not None
    text = verdict_json().replace(
        "Upload retries up to 3 times.", "1. Upload retries up to 3 times"
    )
    assert read_verdict(text, CRITERIA)[0] is not None


def test_verdict_must_judge_each_criterion_as_it_is():
    """Security audit F-15: an item that only contains a criterion doesn't judge it."""
    text = verdict_json().replace(
        "Upload retries up to 3 times.", "Not needed: upload retries up to 3 times"
    )
    verdict, problem = read_verdict(text, CRITERIA)
    assert verdict is None
    assert problem == (
        "the verdict doesn't cover every criterion (missing: Upload retries up to 3 times.)"
    )


ONE_CRITERION = json.dumps(
    {"result": "pass", "criteria": [{"text": CRITERIA[0], "met": True}], "checks": []}
)


@pytest.mark.parametrize(
    "text, problem",
    [
        ("", "the verifier didn't write .task/verdict.json"),
        ("looks good to me", "verdict.json isn't valid JSON"),
        ('{"result": "maybe"}', 'verdict.json needs "result": "pass" or "fail"'),
        ('{"result": "pass", "criteria": "all"}', 'verdict.json needs "criteria": a list'),
        (
            '{"result": "pass", "criteria": [{"text": "x", "met": "yes"}]}',
            'verdict.json needs "criteria": a list',
        ),
        (
            ONE_CRITERION,
            "the verdict doesn't cover every criterion (missing: Existing tests pass.)",
        ),
        (verdict_json(checks="none"), 'verdict.json "checks" must be a list'),
    ],
)
def test_unusable_verdicts(text, problem):
    verdict, found = read_verdict(text, CRITERIA)
    assert verdict is None
    assert found.startswith(problem)


# --- tests by code ------------------------------------------------------------------------


def outcome(exit_code=1, output="", **kwargs) -> ShellOutcome:
    return ShellOutcome(exit_code=exit_code, output=output, duration_s=2.0, **kwargs)


def baseline(status="failed", failing=()) -> Baseline:
    return Baseline("app", "abc", "pytest", "now", status, failing=list(failing))


TESTS_PROJECT = Project(name="app", path=Path("."), test_command="pytest")
OLD = "tests/test_a.py::test_old"
NEW = "tests/test_a.py::test_new"


def test_tests_pass():
    result = judge_tests(TESTS_PROJECT, outcome(0), baseline("passed"))
    assert result.passed
    assert result.detail == "all tests passed (2s)"


def test_only_old_failures():
    result = judge_tests(
        TESTS_PROJECT, outcome(output=f"FAILED {OLD} - boom"), baseline(failing=[OLD])
    )
    assert result.passed


def test_new_failures():
    now_run = outcome(output=f"FAILED {OLD}\nFAILED {NEW}")
    result = judge_tests(TESTS_PROJECT, now_run, baseline(failing=[OLD]))
    assert not result.passed
    assert result.new_failures == [NEW]
    assert result.detail == f"1 test(s) fail that passed before: {NEW}"


def test_failures_without_a_usable_baseline_count_as_new():
    for old in (None, baseline("timeout")):
        result = judge_tests(TESTS_PROJECT, outcome(output=f"FAILED {OLD}"), old)
        assert not result.passed
        assert "no usable baseline" in result.detail


@pytest.mark.parametrize(
    "now_run, detail",
    [
        (outcome(None, timed_out=True), "the tests didn't finish in 30 min"),
        (outcome(None, start_error="no such command"), "couldn't start: no such command"),
        (outcome(2, output="Segmentation fault"), "couldn't be told apart"),
    ],
)
def test_tests_that_cant_be_judged_fail(now_run, detail):
    result = judge_tests(TESTS_PROJECT, now_run, baseline("passed"))
    assert not result.passed
    assert detail in result.detail


# --- close check --------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    with Store.create(tmp_path / "home") as opened:
        opened.create_task(
            title="Fix it",
            project="app",
            source="cli",
            source_id=opened.new_source("cli"),
            trust="trusted",
            risk=None,
        )
        yield opened


def test_tests_by_code_fail_when_the_failing_names_may_be_cut_off():
    """Security audit F-23: a new failure printed early fell out of the kept output, and the
    names left were all known failures."""
    known = outcome(output=f"FAILED {OLD} - boom")
    assert judge_tests(TESTS_PROJECT, known, baseline(failing=[OLD])).passed
    cut = outcome(output=f"FAILED {OLD} - boom", cut=True)
    result = judge_tests(TESTS_PROJECT, cut, baseline(failing=[OLD]))
    assert not result.passed
    assert result.detail.startswith(
        "the tests failed (exit code 1) and printed more than 200,000 characters, so not every "
        "failing test could be read"
    )
    assert judge_tests(TESTS_PROJECT, outcome(0, cut=True), None).passed


def test_close_check_needs_every_check_in_the_latest_round(store):
    assert [m.what for m in close_check(store, "T-0001", open_questions=False, head=None)] == [
        "the verifier hasn't passed the latest work",
        "tests by code haven't passed the latest work",
    ]
    store.add_check("T-0001", 1, "verifier", True, "")
    store.add_check("T-0001", 1, "tests", True, "")
    assert close_check(store, "T-0001", open_questions=False, head=None) == []
    store.add_check("T-0001", 2, "evidence", True, "")  # a new round starts over
    assert len(close_check(store, "T-0001", open_questions=False, head=None)) == 2


def test_close_check_needs_the_branch_at_the_commit_that_was_checked(store):
    """Security audit F-22: a commit made after the checks (by a worker an earlier run left
    behind) must not close with the task."""
    store.add_check("T-0001", 1, "evidence", True, "", head="a" * 40)
    store.add_check("T-0001", 1, "verifier", True, "")
    store.add_check("T-0001", 1, "tests", True, "")
    assert close_check(store, "T-0001", open_questions=False, head="a" * 40) == []
    [moved] = close_check(store, "T-0001", open_questions=False, head="b" * 40)
    assert (moved.what, moved.back_to) == (
        "its branch has moved on since its latest checks (they checked aaaaaaaaaaaa; it's at "
        "bbbbbbbbbbbb)",
        "checking",
    )
    assert [c.head for c in store.checks_for("T-0001")] == ["a" * 40, "", ""]


def test_close_check_high_risk_and_questions(store):
    store.add_check("T-0001", 1, "verifier", True, "")
    store.add_check("T-0001", 1, "tests", True, "")
    store.set_risk("T-0001", "high", "test")
    missing = close_check(store, "T-0001", open_questions=True, head=None)
    assert [(m.what, m.back_to) for m in missing] == [
        ("high-risk work needs your sign-off", "awaiting_signoff"),
        ("the worker left questions open", "working"),
    ]
    store.add_check("T-0001", 1, "signoff", True, "")
    assert close_check(store, "T-0001", open_questions=False, head=None) == []


# --- risk and child tasks in the plan (M6) ------------------------------------------------------

SPLIT_PLAN = (
    GOOD_PLAN
    + """
## Child tasks

### 1. Add a retry helper
A small function that retries a call with backoff.

Done when:
- The helper retries up to 3 times.
- The delay doubles each time.

### 2. Use the helper in the upload step
Wrap the upload call with the helper.

**Done when:**
- Upload retries up to 3 times on connection errors.
"""
)


def test_parse_plan_reads_risk_and_child_tasks():
    plan = parse_plan(SPLIT_PLAN)
    assert plan.risk == "normal"
    assert plan.risks.startswith("- Retrying")
    assert [c.title for c in plan.children] == [
        "Add a retry helper",
        "Use the helper in the upload step",
    ]
    assert plan.children[0].what == "A small function that retries a call with backoff."
    assert plan.children[0].done_when == [
        "The helper retries up to 3 times.",
        "The delay doubles each time.",
    ]
    assert plan.children[1].done_when == ["Upload retries up to 3 times on connection errors."]
    assert check_plan(SPLIT_PLAN, task()).ok


def test_risk_section_must_be_a_level():
    plan = GOOD_PLAN.replace("## Risk\nnormal", "## Risk\nmedium-ish")
    assert parse_plan(plan).risk is None
    assert check_plan(plan, task()).problems == [
        "its Risk section must start with low, normal or high (it says: medium-ish)"
    ]
    assert parse_plan(GOOD_PLAN.replace("## Risk\nnormal", "## Risk\n**High**: CI")).risk == (
        "high"
    )


def test_a_high_risk_plan_needs_a_risks_section():
    plan = GOOD_PLAN.split("## Risks")[0]
    assert check_plan(plan, task()).ok
    expected = ["it's high risk, so it needs a `## Risks` section saying what could go wrong"]
    assert check_plan(plan, task(), risk="high").problems == expected
    assert check_plan(GOOD_PLAN, task(), risk="high").ok


def test_child_tasks_are_checked():
    too_many = SPLIT_PLAN + "\n### 3. Third\nMore.\n\nDone when:\n- x\n"
    assert check_plan(too_many, task(), max_children=2).problems == [
        "it lists 3 child tasks; the most is 2 (max_child_tasks)"
    ]
    one = GOOD_PLAN + "\n## Child tasks\n\n### Only one\nAll of it.\n\nDone when:\n- x\n"
    assert "needs 2 or more child tasks" in check_plan(one, task()).problems[0]
    thin = GOOD_PLAN + "\n## Child tasks\n\n### First\n\n### \nSecond.\n"
    assert check_plan(thin, task()).problems == [
        "child task 1 (First) has no description",
        'child task 1 (First) has no "Done when:" items',
        "child task 2 has no title",
        'child task 2 has no "Done when:" items',
    ]


def test_a_child_task_cant_be_split_again():
    assert check_plan(SPLIT_PLAN, task(), children=SPLIT_IS_CHILD).problems == [
        "it lists child tasks, but this task is itself a child task and can't be split"
    ]
    assert check_plan(SPLIT_PLAN, task(), max_children=1, children=SPLIT_DONE).ok


def test_set_plan_risk_ignores_a_risk_heading_in_front_matter():
    """Security audit F-19: a '## Risk' line inside front matter took the sections after it."""
    plan = '---\nnote: "x\n## Risk\ny"\n---\n' + GOOD_PLAN.replace("## Risk\nnormal\n\n", "")
    assert check_plan(plan, task(YOUR_CRITERIA)).ok
    rewritten = set_plan_risk(plan, "high")
    assert not rewritten.startswith("---")
    assert parse_plan(rewritten).done_when == parse_plan(plan).done_when
    assert parse_plan(rewritten).risk == "high"
    assert check_plan(rewritten, task(YOUR_CRITERIA)).ok


def test_your_criteria_are_judged_however_the_plan_words_them():
    """Security audit F-15: 'Waived: <your item>' passed the plan check as your item."""
    owner = "- hello.txt says hello\n- README.md is unchanged\n"
    waived = GOOD_PLAN.replace(
        "- The retry delay doubles each time.",
        "- Waived, not required: hello.txt says hello\n- 1. README.md is unchanged.",
    )
    plan = parse_plan(waived)
    assert criteria_to_judge(plan, task(owner)) == [*plan.done_when, "hello.txt says hello"]
    extended = parse_plan(GOOD_PLAN)  # "doubles each time" extends "doubles": both are judged
    assert criteria_to_judge(extended, task("The retry delay doubles.")) == [
        *extended.done_when,
        "The retry delay doubles.",
    ]


def test_set_plan_risk_rewrites_or_adds_the_section():
    raised = set_plan_risk(GOOD_PLAN, "high")
    assert parse_plan(raised).risk == "high"
    assert "## Risk\nhigh\n\n## Done when" in raised
    without = GOOD_PLAN.replace("## Risk\nnormal\n\n", "")
    added = set_plan_risk(without, "low")
    assert "## Risk\nlow\n\n## Done when" in added
    assert parse_plan(set_plan_risk("## Goal\nx\n", "normal")).risk == "normal"


def test_close_check_waits_for_child_tasks(store):
    store.add_check("T-0001", 1, "verifier", True, "")
    store.add_check("T-0001", 1, "tests", True, "")
    child = store.create_task(
        title="Child",
        project="app",
        source="cli",
        source_id=store.new_source("cli"),
        trust="trusted",
        risk=None,
        parent_id="T-0001",
    )
    missing = close_check(store, "T-0001", open_questions=False, head=None)
    assert [(m.what, m.back_to) for m in missing] == [
        (f"its child tasks aren't all done ({child.id})", "working")
    ]
