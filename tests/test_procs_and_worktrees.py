import sys
import threading
import time

import pytest

from ai_taskyard.procs import run_shell
from ai_taskyard.worktrees import (
    WorktreeError,
    add_detached,
    branch_commit,
    branch_exists,
    git_version,
    is_repo,
    remove,
    temporary_worktree,
)
from gitrepo import commit_file, git, make_repo

PY = f'"{sys.executable}"'


def test_run_shell_success(tmp_path):
    outcome = run_shell(f"{PY} -c \"print('hello')\"", cwd=tmp_path, timeout_s=60)
    assert outcome.ok
    assert outcome.exit_code == 0
    assert "hello" in outcome.output


def test_run_shell_failure_and_stderr(tmp_path):
    code = "import sys; sys.stderr.write('bad\\n'); sys.exit(4)"
    outcome = run_shell(f'{PY} -c "{code}"', cwd=tmp_path, timeout_s=60)
    assert not outcome.ok
    assert outcome.exit_code == 4
    assert "bad" in outcome.output


def test_run_shell_runs_in_cwd(tmp_path):
    (tmp_path / "marker.txt").write_text("x")
    outcome = run_shell(
        f"{PY} -c \"import os; print(os.listdir('.'))\"", cwd=tmp_path, timeout_s=60
    )
    assert "marker.txt" in outcome.output


def test_run_shell_timeout(tmp_path):
    started = time.monotonic()
    outcome = run_shell(f'{PY} -c "import time; time.sleep(30)"', cwd=tmp_path, timeout_s=1)
    assert outcome.timed_out
    assert outcome.exit_code is None
    assert not outcome.ok
    assert time.monotonic() - started < 20


def test_run_shell_can_be_stopped(tmp_path):
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()
    started = time.monotonic()
    outcome = run_shell(
        f'{PY} -c "import time; time.sleep(30)"', cwd=tmp_path, timeout_s=60, stop=stop
    )
    assert outcome.stopped
    assert not outcome.timed_out
    assert outcome.exit_code is None
    assert not outcome.ok
    assert time.monotonic() - started < 20


def test_run_shell_with_a_stop_event_that_isnt_set(tmp_path):
    outcome = run_shell(f'{PY} -c "print(42)"', cwd=tmp_path, timeout_s=60, stop=threading.Event())
    assert outcome.ok
    assert "42" in outcome.output


def test_run_shell_unknown_command(tmp_path):
    outcome = run_shell("no-such-command-xyz-123", cwd=tmp_path, timeout_s=60)
    assert not outcome.ok


def test_git_helpers(tmp_path):
    assert git_version().startswith("git version")
    repo = make_repo(tmp_path / "repo")
    assert is_repo(repo)
    assert not is_repo(tmp_path)
    head = branch_commit(repo, "main")
    assert head and len(head) == 40
    assert branch_exists(repo, "main")
    assert not branch_exists(repo, "develop")
    assert branch_commit(repo, "develop") is None


def test_detached_worktree_shows_the_commit_and_leaves_main_checkout_alone(tmp_path):
    repo = make_repo(tmp_path / "repo", {"a.txt": "one"})
    first = branch_commit(repo, "main")
    commit_file(repo, "a.txt", "two")
    (repo / "local-only.txt").write_text("uncommitted")

    path = tmp_path / "wt" / "copy"
    add_detached(repo, path, first)
    assert (path / "a.txt").read_text() == "one"
    assert not (path / "local-only.txt").exists()
    (path / "a.txt").write_text("changed in the copy")
    remove(repo, path)

    assert not path.exists()
    assert (repo / "a.txt").read_text() == "two"
    assert (repo / "local-only.txt").exists()
    assert "copy" not in git("worktree", "list", cwd=repo)


def test_temporary_worktree_is_removed_even_after_an_error(tmp_path):
    repo = make_repo(tmp_path / "repo", {"a.txt": "one"})
    head = branch_commit(repo, "main")
    seen = None
    with (
        pytest.raises(RuntimeError),
        temporary_worktree(repo, head, tmp_path / "wt", "base") as path,
    ):
        seen = path
        assert (path / "a.txt").read_text() == "one"
        raise RuntimeError("boom")
    assert seen is not None and not seen.exists()
    assert git("worktree", "list", cwd=repo).count("\n") == 1


def test_add_detached_bad_commit(tmp_path):
    repo = make_repo(tmp_path / "repo")
    with pytest.raises(WorktreeError):
        add_detached(repo, tmp_path / "wt", "0" * 40)
