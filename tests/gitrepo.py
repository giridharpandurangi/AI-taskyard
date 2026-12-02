"""Helpers for tests that need a throwaway git repository."""

import subprocess
from pathlib import Path

TEST_IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]


def git(*args: str, cwd: Path) -> str:
    done = subprocess.run(
        ["git", *TEST_IDENTITY, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return done.stdout


def make_repo(path: Path, files: dict[str, str] | None = None, branch: str = "main") -> Path:
    """A git repository with one commit on `branch` containing `files`."""
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", branch, cwd=path)
    for name, content in (files or {}).items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    git("add", "-A", cwd=path)
    git("commit", "-q", "--allow-empty", "-m", "start", cwd=path)
    return path


def commit_file(repo: Path, name: str, content: str, message: str = "change") -> str:
    (repo / name).write_text(content, encoding="utf-8", newline="\n")
    git("add", name, cwd=repo)
    git("commit", "-q", "-m", message, cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).strip()
