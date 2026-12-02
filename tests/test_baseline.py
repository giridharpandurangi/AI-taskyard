import sys
from pathlib import Path

import pytest

from ai_taskyard.baseline import (
    ERROR,
    FAILED,
    PASSED,
    TIMEOUT,
    UNKNOWN_FAILURES,
    cached_baseline,
    describe,
    run_baseline,
    summarize,
)
from ai_taskyard.config import Project
from ai_taskyard.procs import ShellOutcome
from ai_taskyard.store import Store
from ai_taskyard.testresults import failing_tests
from ai_taskyard.worktrees import branch_commit, temporary_worktree
from gitrepo import commit_file, make_repo

# A tiny "test suite": prints FAILED lines for names listed in failing.txt, like pytest does.
CHECK_SCRIPT = """\
import os, sys
from pathlib import Path
counter = os.environ.get("BASELINE_COUNTER")
if counter:
    with open(counter, "a") as f:
        f.write("ran\\n")
names = [n for n in Path("failing.txt").read_text().split() if n]
for name in names:
    print(f"FAILED {name} - AssertionError")
print(f"{len(names)} failed")
sys.exit(1 if names else 0)
"""


@pytest.fixture
def store(tmp_path):
    with Store.create(tmp_path / "home") as s:
        yield s


def project_for(repo: Path, **extra) -> Project:
    command = f'"{sys.executable}" check.py'
    return Project(name="app", path=repo, test_command=command, **extra)


def baseline_for(store, project, tmp_path):
    sha = branch_commit(project.path, project.base_branch)
    cached = cached_baseline(store, project, sha)
    if cached:
        return cached
    with temporary_worktree(project.path, sha, tmp_path / "wt", "baseline") as wt:
        return run_baseline(store, project, sha, wt)


def test_failing_tests_already_there_are_recorded(store, tmp_path):
    repo = make_repo(
        tmp_path / "repo",
        {"check.py": CHECK_SCRIPT, "failing.txt": "tests/test_a.py::test_one\ntests/test_b.py::x"},
    )
    baseline = baseline_for(store, project_for(repo), tmp_path)
    assert baseline.status == FAILED
    assert baseline.failing == ["tests/test_a.py::test_one", "tests/test_b.py::x"]
    assert baseline.exit_code == 1
    assert "2 failed" in baseline.output_tail


def test_passing_tests(store, tmp_path):
    repo = make_repo(tmp_path / "repo", {"check.py": CHECK_SCRIPT, "failing.txt": ""})
    baseline = baseline_for(store, project_for(repo), tmp_path)
    assert baseline.status == PASSED
    assert baseline.failing == []


def test_runs_on_the_committed_base_branch_not_local_changes(store, tmp_path):
    repo = make_repo(tmp_path / "repo", {"check.py": CHECK_SCRIPT, "failing.txt": "t1"})
    (repo / "failing.txt").write_text("t1 t2 t3")  # uncommitted edit in the main checkout
    baseline = baseline_for(store, project_for(repo), tmp_path)
    assert baseline.failing == ["t1"]
    assert (repo / "failing.txt").read_text() == "t1 t2 t3"  # main checkout untouched


def test_cached_per_commit_and_command(store, tmp_path, monkeypatch):
    counter = tmp_path / "counter.txt"
    monkeypatch.setenv("BASELINE_COUNTER", str(counter))
    repo = make_repo(tmp_path / "repo", {"check.py": CHECK_SCRIPT, "failing.txt": "t1"})
    project = project_for(repo)

    baseline_for(store, project, tmp_path)
    baseline_for(store, project, tmp_path)
    assert counter.read_text().count("ran") == 1  # second time came from the cache

    commit_file(repo, "failing.txt", "t1 t2")  # new commit on main: runs again
    assert baseline_for(store, project, tmp_path).failing == ["t1", "t2"]
    assert counter.read_text().count("ran") == 2

    changed = project_for(repo)
    changed.test_command += " --verbose"  # a different command: runs again
    baseline_for(store, changed, tmp_path)
    assert counter.read_text().count("ran") == 3


def test_unknown_failures(store, tmp_path):
    repo = make_repo(tmp_path / "repo", {"check.py": "import sys; print('oops'); sys.exit(2)"})
    baseline = baseline_for(store, project_for(repo), tmp_path)
    assert baseline.status == UNKNOWN_FAILURES
    assert baseline.exit_code == 2


def test_custom_failed_test_patterns(store, tmp_path):
    script = "import sys; print('BROKEN: alpha'); print('BROKEN: beta'); sys.exit(1)"
    repo = make_repo(tmp_path / "repo", {"check.py": script})
    project = project_for(repo, failed_test_patterns=[r"^BROKEN: (\S+)"])
    assert baseline_for(store, project, tmp_path).failing == ["alpha", "beta"]


def test_no_test_command(store, tmp_path):
    repo = make_repo(tmp_path / "repo")
    project = Project(name="app", path=repo)
    assert cached_baseline(store, project, "abc") is None
    assert "No test command" in describe(None, project)[0]


@pytest.mark.parametrize(
    "outcome, status",
    [
        (ShellOutcome(0, "ok", 1.0), PASSED),
        (ShellOutcome(None, "", 1800.0, timed_out=True), TIMEOUT),
        (ShellOutcome(None, "", 0.0, start_error="no shell"), ERROR),
        (ShellOutcome(1, "FAILED a::b", 1.0), FAILED),
        (ShellOutcome(1, "segfault", 1.0), UNKNOWN_FAILURES),
    ],
)
def test_summarize(tmp_path, outcome, status):
    project = Project(name="app", path=tmp_path, test_command="make test")
    baseline = summarize(project, "abc", outcome)
    assert baseline.status == status
    assert describe(baseline, project)  # every status can be described


def test_describe_lists_failing_tests(tmp_path):
    project = Project(name="app", path=tmp_path, test_command="make test")
    baseline = summarize(project, "a" * 40, ShellOutcome(1, "FAILED a::b\nFAILED c::d", 2.0))
    text = "\n".join(describe(baseline, project))
    assert "2 test(s) already fail" in text
    assert "- `a::b`" in text
    assert "commit aaaaaaaaaaaa" in text


@pytest.mark.parametrize(
    "output, expected",
    [
        ("FAILED tests/test_x.py::test_y - AssertionError: 1 != 2", ["tests/test_x.py::test_y"]),
        ("ERROR tests/test_z.py - ImportError", ["tests/test_z.py"]),
        (
            "FAIL: test_y (tests.test_x.TestX.test_y)\nFAILED (failures=1)",
            ["test_y (tests.test_x.TestX.test_y)"],
        ),
        (
            "--- FAIL: TestParse (0.00s)\n    --- FAIL: TestParse/empty (0.00s)",
            [
                "TestParse",
                "TestParse/empty",
            ],
        ),
        ("test parser::tests::empty ... FAILED", ["parser::tests::empty"]),
        ("  ✕ adds two numbers (5 ms)", ["adds two numbers"]),
        ("rspec ./spec/math_spec.rb:12 # Math adds", ["./spec/math_spec.rb:12"]),
        ("  Failed MyTests.AddsNumbers [12 ms]", ["MyTests.AddsNumbers"]),
        ("\x1b[31mFAILED\x1b[0m tests/a.py::b", ["tests/a.py::b"]),  # colour codes removed
        ("FAILED a::b\nFAILED a::b", ["a::b"]),  # no repeats
        ("10 passed", []),
    ],
)
def test_failing_test_names(output, expected):
    assert failing_tests(output) == expected
