"""A task's own worktree and branch: `worktrees/T-0012` on branch `ai-taskyard/T-0012`.

The branch starts from the project's base branch when the task's first worker starts. A retried
task carries on in the same worktree and branch, so earlier work is kept. `cleanup` removes
both (SPEC.md 6.7).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ai_taskyard.config import Project
from ai_taskyard.store import Store, TaskWork, now
from ai_taskyard.worktrees import (
    WorktreeError,
    add_on_branch,
    add_on_new_branch,
    branch_commit,
    branch_exists,
    delete_branch,
    prepare_task_folder,
    remove,
    worktree_branch,
)


def task_branch(task_id: str) -> str:
    """The branch a task's work goes on (SPEC.md section 12)."""
    return f"ai-taskyard/{task_id}"


def task_worktree_path(store: Store, task_id: str) -> Path:
    return store.workspace / "worktrees" / task_id


def ensure_worktree(
    store: Store, project: Project, task_id: str, start: str | None = None
) -> TaskWork:
    """The task's worktree, ready for a worker: reused if it's there, else created from
    `start` (a child task starts from the work before it) or the project's base branch."""
    work = store.get_work(task_id)
    if work is None:
        base = start or branch_commit(project.path, project.base_branch)
        if base is None:
            raise WorktreeError(f"base branch {project.base_branch!r} not found")
        path = task_worktree_path(store, task_id)
        branch = task_branch(task_id)
        add_on_new_branch(project.path, path, branch, base)
        work = TaskWork(task_id, project.name, base, branch, path, now().isoformat())
        store.save_work(work)
    elif not work.worktree.is_dir():
        if not branch_exists(project.path, work.branch):
            raise WorktreeError(
                f"branch {work.branch} is gone. Run `ai-taskyard cleanup {task_id}` to start over."
            )
        add_on_branch(project.path, work.worktree, work.branch)
    prepare_task_folder(work.worktree)
    return work


@dataclass
class WorktreeState:
    ok: bool
    detail: str


def check_worktree(store: Store, project: Project, task_id: str) -> WorktreeState:
    """Can this task's worktree be created, or reused from an earlier attempt? (preflight)"""
    work = store.get_work(task_id)
    path = task_worktree_path(store, task_id)
    branch = task_branch(task_id)
    hint = f"Run `ai-taskyard cleanup {task_id}` to remove it (this deletes any work on it)."
    if work is not None:
        if work.worktree.is_dir():
            if worktree_branch(project.path, work.worktree) == work.branch:
                return WorktreeState(True, f"reusing {work.worktree} from the last attempt")
            return WorktreeState(
                False, f"{work.worktree} isn't a worktree on {work.branch} any more. {hint}"
            )
        if branch_exists(project.path, work.branch):
            return WorktreeState(True, f"will recreate the worktree from {work.branch}")
        return WorktreeState(
            False, f"branch {work.branch} was removed. Run `ai-taskyard cleanup {task_id}`."
        )
    problems = []
    if path.exists():
        problems.append(f"a leftover folder is in the way: {path}.")
    if branch_exists(project.path, branch):
        problems.append(f"a leftover branch {branch} is in the way.")
    if problems:
        return WorktreeState(False, " ".join([*problems, hint]))
    return WorktreeState(True, "nothing in the way")


def remove_worktree(store: Store, project: Project, task_id: str) -> None:
    """Remove the task's worktree folder; its branch (the result) stays."""
    work = store.get_work(task_id)
    if work is not None and work.worktree.exists():
        remove(project.path, work.worktree)


def cleanup(store: Store, project: Project | None, task_id: str) -> list[str]:
    """Remove a task's worktree and branch. Returns what was removed."""
    removed = []
    work = store.get_work(task_id)
    path = work.worktree if work else task_worktree_path(store, task_id)
    branch = work.branch if work else task_branch(task_id)
    if path.exists():
        if project is None:
            raise WorktreeError(f"the task's project isn't in config.toml; delete {path} by hand")
        remove(project.path, path)
        removed.append(f"worktree {path}")
    if project is not None and branch_exists(project.path, branch):
        delete_branch(project.path, branch)
        removed.append(f"branch {branch}")
    store.delete_work(task_id)
    return removed
