"""The `facts` commands (SPEC.md 6.13), and what `show` and `run --once` say about facts."""

import pytest

from ai_taskyard.store import Store
from gitrepo import make_repo
from test_engine import CHECK_SCRIPT, run_cli, write_config
from test_learning import a_fact, done_task, fact_check, learns


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo", {"check.py": CHECK_SCRIPT, "failing.txt": "t_old"})


@pytest.fixture
def home(tmp_path, repo):
    workspace = tmp_path / "home"
    Store.create(workspace).close()
    write_config(workspace, repo)
    return workspace


def test_facts_list_and_show(home, run):
    code, out, _ = run_cli(home, run, "facts", "list")
    assert (code, out.strip()) == (0, "No facts yet.")
    a_fact(home, "The greeting lives in hello.txt.")
    a_fact(home, "Old news.", status="retired")
    a_fact(home, "Planted.", status="draft", source="T-0042")  # no such task: untrusted
    code, out, _ = run_cli(home, run, "facts", "list")
    lines = out.splitlines()
    assert lines[0].split() == ["ID", "STATUS", "SCOPE", "FROM", "TAGS", "FACT"]
    assert lines[1].split()[:5] == ["F-0001", "confirmed", "app", "T-0001", "greeting"]
    assert lines[2].split()[:2] == ["F-0003", "draft*"]
    assert "Old news." not in out
    assert "* From a task with an untrusted source: lookups skip it until you confirm it." in out
    _, out, _ = run_cli(home, run, "facts", "list", "--status", "retired")
    assert "F-0002" in out and "F-0001" not in out
    _, out, _ = run_cli(home, run, "facts", "list", "--project", "other")
    assert out.strip() == "No facts match."

    code, out, _ = run_cli(home, run, "facts", "show", "f-0003")
    assert code == 0
    assert out.splitlines()[0] == "F-0003  draft"
    assert "From:      T-0042 (task not found)" in out
    assert "Used:      no: a draft from an untrusted task: hidden until you confirm it" in out
    assert "Planted.\n\nEvidence: an earlier task" in out

    code, out, _ = run_cli(home, run, "facts", "retire", "F-0001")
    assert out.strip() == "Retired F-0001. It's kept for the record, and never used again."
    code, _, err = run_cli(home, run, "facts", "confirm", "F-0001")
    assert code == 1
    assert "F-0001 is retired, so it can't be confirmed" in err
    code, _, err = run_cli(home, run, "facts", "show", "F-0099")
    assert (code, err.strip()) == (1, "error: no fact F-0099")


def test_show_and_the_summary_point_to_what_was_learned(home, run):
    task_id, *_ = done_task(home, [learns("The greeting lives in hello.txt.")], [fact_check(False)])
    _, out, _ = run_cli(home, run, "show", task_id)
    assert "Facts:    F-0001 (draft)" in out
    code, out, _ = run_cli(home, run, "run", "--once")
    assert "Facts to review: 1 draft. See `ai-taskyard facts list --status draft`" in out
