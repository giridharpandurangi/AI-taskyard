import pytest

from ai_taskyard.config import Project
from ai_taskyard.store import Store
from ai_taskyard.taskwork import check_worktree, cleanup, ensure_worktree, remove_worktree
from ai_taskyard.worktrees import (
    WorktreeError,
    added_lines,
    branch_commit,
    branch_exists,
    changed_files,
    commit_count,
    diff_text,
    worktree_branch,
)
from gitrepo import commit_file, git, make_repo


@pytest.fixture
def setup(tmp_path):
    repo = make_repo(tmp_path / "repo", {"app.py": "print('hi')\n"})
    store = Store.create(tmp_path / "home")
    task = store.create_task(
        title="Fix it",
        project="app",
        source="cli",
        source_id=store.new_source("cli"),
        trust="trusted",
        risk=None,
    )
    yield store, Project(name="app", path=repo), task.id
    store.close()


def test_first_worker_gets_a_new_branch_from_the_base(setup):
    store, project, task_id = setup
    work = ensure_worktree(store, project, task_id)
    assert work.branch == f"ai-taskyard/{task_id}"
    assert work.base_commit == branch_commit(project.path, "main")
    assert worktree_branch(project.path, work.worktree) == work.branch
    assert (work.worktree / ".task" / ".gitignore").read_text() == "*\n"
    assert store.get_work(task_id) == work


def test_task_folder_is_ignored_by_git(setup):
    store, project, task_id = setup
    work = ensure_worktree(store, project, task_id)
    (work.worktree / ".task" / "report.md").write_text("done")
    assert git("status", "--porcelain", cwd=work.worktree) == ""


def test_a_retry_reuses_the_worktree_and_its_work(setup):
    store, project, task_id = setup
    work = ensure_worktree(store, project, task_id)
    commit_file(work.worktree, "app.py", "print('fixed')\n")
    again = ensure_worktree(store, project, task_id)
    assert again == work
    assert (again.worktree / "app.py").read_text() == "print('fixed')\n"


def test_a_removed_worktree_is_recreated_from_the_branch(setup):
    store, project, task_id = setup
    work = ensure_worktree(store, project, task_id)
    commit_file(work.worktree, "app.py", "print('fixed')\n")
    remove_worktree(store, project, task_id)
    assert not work.worktree.exists()
    assert check_worktree(store, project, task_id).detail.startswith("will recreate")
    again = ensure_worktree(store, project, task_id)
    assert (again.worktree / "app.py").read_text() == "print('fixed')\n"


def test_check_worktree(setup):
    store, project, task_id = setup
    assert check_worktree(store, project, task_id).ok
    ensure_worktree(store, project, task_id)
    state = check_worktree(store, project, task_id)
    assert state.ok and "reusing" in state.detail


def test_cleanup_removes_worktree_and_branch(setup):
    store, project, task_id = setup
    work = ensure_worktree(store, project, task_id)
    removed = cleanup(store, project, task_id)
    assert removed == [f"worktree {work.worktree}", f"branch {work.branch}"]
    assert not work.worktree.exists()
    assert not branch_exists(project.path, work.branch)
    assert store.get_work(task_id) is None
    assert cleanup(store, project, task_id) == []


def test_gone_branch_needs_cleanup(setup):
    store, project, task_id = setup
    work = ensure_worktree(store, project, task_id)
    remove_worktree(store, project, task_id)
    git("branch", "-D", work.branch, cwd=project.path)
    assert not check_worktree(store, project, task_id).ok
    with pytest.raises(WorktreeError, match="cleanup"):
        ensure_worktree(store, project, task_id)


def test_what_changed_on_the_branch(setup):
    store, project, task_id = setup
    work = ensure_worktree(store, project, task_id)
    commit_file(work.worktree, "app.py", "print('hi')\nprint('more')\n")
    commit_file(work.worktree, "new.txt", "a\nb\n")
    head = branch_commit(project.path, work.branch)
    assert commit_count(project.path, work.base_commit, head) == 2
    assert changed_files(project.path, work.base_commit, head) == ["app.py", "new.txt"]
    lines = [(a.path, a.line, a.text) for a in added_lines(project.path, work.base_commit, head)]
    assert lines == [("app.py", 2, "print('more')"), ("new.txt", 1, "a"), ("new.txt", 2, "b")]
    assert "new.txt" in diff_text(project.path, work.base_commit, head)
    cut = diff_text(project.path, work.base_commit, head, limit=10)
    assert cut.endswith("[... diff cut here ...]") and len(cut) < 40


def test_cleanup_command(run, home, tmp_path):
    repo = make_repo(tmp_path / "repo")
    run("add", "Fix it", "--project", "example-app")
    with Store.open(home) as store:
        ensure_worktree(store, Project(name="example-app", path=repo), "T-0001")
        store.set_state("T-0001", "cancelled", "test")
    code, out, _ = run("cleanup", "T-0001")
    assert code == 0
    assert "Removed branch ai-taskyard/T-0001" in out
    code, out, _ = run("cleanup", "T-0001")
    assert "has no worktree or branch" in out


def test_cleanup_refuses_a_busy_task(run, home):
    run("add", "Fix it", "--project", "example-app")
    with Store.open(home) as store:
        store.set_state("T-0001", "preflight", "test")
        store.set_state("T-0001", "planning", "test")
    code, _, err = run("cleanup", "T-0001")
    assert code == 1
    assert "T-0001 is planning, so its worktree is in use" in err
