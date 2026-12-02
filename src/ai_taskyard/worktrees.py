"""git helpers, and creating and removing git worktrees (separate working copies).

Your main checkout is never touched: everything that runs code works in a worktree.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path


class WorktreeError(Exception):
    """A worktree couldn't be created or removed."""


@dataclass
class GitResult:
    ok: bool
    stdout: str
    stderr: str


def git(args: list[str], cwd: Path | None = None, timeout_s: float = 120) -> GitResult:
    """Run git. Never prompts for a password: it fails instead."""
    program = shutil.which("git")
    if program is None:
        return GitResult(False, "", "git is not installed or not on PATH")
    try:
        done = subprocess.run(
            [program, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        return GitResult(False, "", f"git {' '.join(args[:2])} took longer than {timeout_s}s")
    except OSError as exc:
        return GitResult(False, "", str(exc))
    return GitResult(done.returncode == 0, done.stdout, done.stderr)


def git_version() -> str | None:
    result = git(["--version"])
    return result.stdout.strip() if result.ok else None


def is_repo(path: Path) -> bool:
    return git(["rev-parse", "--is-inside-work-tree"], cwd=path).ok


def branch_commit(repo: Path, branch: str) -> str | None:
    """The commit a local branch points at, or None if there's no such branch."""
    result = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"], cwd=repo)
    return result.stdout.strip() if result.ok and result.stdout.strip() else None


def branch_exists(repo: Path, branch: str) -> bool:
    return branch_commit(repo, branch) is not None


def add_detached(repo: Path, path: Path, commit: str) -> None:
    """Create a worktree at `path` showing `commit`, not on any branch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    result = git(["worktree", "add", "--detach", str(path), commit], cwd=repo, timeout_s=600)
    if not result.ok:
        raise WorktreeError(f"couldn't create a worktree at {path}: {result.stderr.strip()}")


def remove(repo: Path, path: Path) -> None:
    """Remove a worktree and git's record of it. Changes in it are thrown away."""
    result = git(["worktree", "remove", "--force", str(path)], cwd=repo, timeout_s=600)
    if not result.ok and path.exists():
        shutil.rmtree(path, ignore_errors=True)
    git(["worktree", "prune"], cwd=repo)
    if path.exists():
        raise WorktreeError(f"couldn't remove the worktree at {path}; delete the folder by hand")


@contextlib.contextmanager
def temporary_worktree(repo: Path, commit: str, parent: Path, label: str) -> Iterator[Path]:
    """A throwaway worktree of `commit`, removed afterwards whatever happens."""
    path = parent / f"_{label}-{uuid.uuid4().hex[:8]}"
    add_detached(repo, path, commit)
    try:
        yield path
    finally:
        with contextlib.suppress(WorktreeError):
            remove(repo, path)
