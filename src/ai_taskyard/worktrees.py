"""git helpers, and creating and removing git worktrees (separate working copies).

Your main checkout is never touched: everything that runs code works in a worktree.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ai_taskyard.procs import child_env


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
            env=child_env({"GIT_TERMINAL_PROMPT": "0"}),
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


def commit_exists(repo: Path, commit: str) -> bool:
    return git(["cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo).ok


def is_ancestor(repo: Path, ancestor: str, commit: str) -> bool:
    """True if `ancestor` is `commit` or in its history."""
    return git(["merge-base", "--is-ancestor", ancestor, commit], cwd=repo).ok


def fast_forward(repo: Path, worktree: Path, commit: str) -> None:
    """Move the worktree's branch forward to `commit`, which must build on it. Git hooks
    don't run."""
    with _no_hooks() as off:
        result = git(
            [*in_worktree(repo, worktree), *off, "merge", "--ff-only", "--quiet", commit],
            cwd=worktree,
            timeout_s=600,
        )
    if not result.ok:
        raise WorktreeError(f"couldn't move {worktree} forward: {result.stderr.strip()}")


def move_branch(repo: Path, worktree: Path, commit: str) -> None:
    """Point the worktree's branch at `commit` and check that out, leaving out the branch's
    commits that `commit` doesn't build on. Git hooks don't run."""
    with _no_hooks() as off:
        result = git(
            [*in_worktree(repo, worktree), *off, "reset", "--hard", "--quiet", commit],
            cwd=worktree,
            timeout_s=600,
        )
    if not result.ok:
        raise WorktreeError(f"couldn't move {worktree} to {commit[:12]}: {result.stderr.strip()}")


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


# --- task worktrees and branches ---------------------------------------------------------------

TASK_FOLDER = ".task"  # inside a worktree: AI Taskyard's files, ignored by git


def add_on_new_branch(repo: Path, path: Path, branch: str, commit: str) -> None:
    """Create a worktree at `path` on a new branch that starts at `commit`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    result = git(["worktree", "add", "-b", branch, str(path), commit], cwd=repo, timeout_s=600)
    if not result.ok:
        raise WorktreeError(f"couldn't create a worktree at {path}: {result.stderr.strip()}")


def add_on_branch(repo: Path, path: Path, branch: str) -> None:
    """Create a worktree at `path` on an existing branch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    result = git(["worktree", "add", str(path), branch], cwd=repo, timeout_s=600)
    if not result.ok:
        raise WorktreeError(f"couldn't create a worktree at {path}: {result.stderr.strip()}")


def worktree_branch(repo: Path, path: Path) -> str | None:
    """The branch checked out in the worktree at `path`, if git knows that worktree."""
    result = git(["worktree", "list", "--porcelain"], cwd=repo)
    if not result.ok:
        return None
    current: Path | None = None
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree ") :])
        elif line.startswith("branch ") and current is not None and _same(current, path):
            return line[len("branch ") :].removeprefix("refs/heads/")
    return None


def delete_branch(repo: Path, branch: str) -> None:
    result = git(["branch", "-D", branch], cwd=repo)
    if not result.ok and branch_exists(repo, branch):
        raise WorktreeError(f"couldn't delete branch {branch}: {result.stderr.strip()}")


def head_commit(repo: Path, worktree: Path) -> str | None:
    try:
        pinned = in_worktree(repo, worktree)
    except WorktreeError:
        return None
    result = git([*pinned, "rev-parse", "HEAD"], cwd=worktree)
    return result.stdout.strip() if result.ok else None


def worktree_git_dir(repo: Path, worktree: Path) -> Path:
    """git's own folder for the linked worktree at `worktree` (`.git/worktrees/<name>` in the
    project), found through the project repository. Never through the worktree's `.git` file:
    a worker can rewrite that, and git would then use a config, filters and hooks of the
    worker's choosing, run by AI Taskyard outside the AI tool's sandbox."""
    found = git(["rev-parse", "--git-common-dir"], cwd=repo)
    if not found.ok or not found.stdout.strip():
        raise WorktreeError(f"couldn't find the git folder of {repo}: {found.stderr.strip()}")
    common = Path(found.stdout.strip())
    if not common.is_absolute():
        common = repo / common
    records = common / "worktrees"
    for admin in sorted(records.iterdir()) if records.is_dir() else []:
        try:
            recorded = (admin / "gitdir").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if recorded and _same(Path(recorded).parent, worktree):
            return admin
    raise WorktreeError(f"{repo} has no record of a worktree at {worktree}")


def in_worktree(repo: Path, worktree: Path) -> list[str]:
    """git options for working in a task's worktree: the git folder is pinned to the one
    the project repository recorded (see `worktree_git_dir`), and fsmonitor is off."""
    admin = worktree_git_dir(repo, worktree)
    return [
        f"--git-dir={admin}",
        f"--work-tree={worktree}",
        "-c",
        "core.fsmonitor=false",
    ]


@contextlib.contextmanager
def _no_hooks() -> Iterator[list[str]]:
    """git options that point the hooks folder at an empty one, so no git hook runs."""
    with tempfile.TemporaryDirectory(prefix="ai-taskyard-no-hooks-") as empty:
        yield ["-c", f"core.hooksPath={empty}"]


MAX_LEFTOVER_FILES = 1000  # more than this left uncommitted is a mess, not work to keep
FALLBACK_IDENTITY = ("AI Taskyard", "ai-taskyard@localhost")  # if git has no user set up


@dataclass
class Leftovers:
    """What a worker left uncommitted, and whether AI Taskyard committed it."""

    files: int
    committed: bool
    problem: str = ""


def commit_leftovers(repo: Path, worktree: Path, message: str) -> Leftovers:
    """Commit everything git doesn't ignore in a worktree, for a worker that couldn't commit
    (some tools keep the git folder read-only). The project's git hooks don't run, the commit
    isn't signed, and git uses the project's own git folder, not one the worker's `.git` file
    points at, so nothing a worker planted runs and nothing waits for a passphrase."""
    try:
        safe = in_worktree(repo, worktree)
    except WorktreeError as exc:
        return Leftovers(0, False, str(exc))
    status = git([*safe, "status", "--porcelain", "--untracked-files=all"], cwd=worktree)
    if not status.ok:
        return Leftovers(0, False, status.stderr.strip() or "git status failed")
    files = len(status.stdout.splitlines())
    if not files:
        return Leftovers(0, False)
    if files > MAX_LEFTOVER_FILES:
        return Leftovers(files, False, f"more than {MAX_LEFTOVER_FILES} files, too many to keep")
    added = git([*safe, "add", "-A"], cwd=worktree)
    if not added.ok:
        return Leftovers(files, False, added.stderr.strip() or "git add failed")
    identity: list[str] = []
    name, email = FALLBACK_IDENTITY
    if not git([*safe, "config", "user.name"], cwd=worktree).ok:
        identity += ["-c", f"user.name={name}"]
    if not git([*safe, "config", "user.email"], cwd=worktree).ok:
        identity += ["-c", f"user.email={email}"]
    with _no_hooks() as off:
        committed = git(
            [
                *safe,
                *off,
                "-c",
                "commit.gpgsign=false",
                *identity,
                "commit",
                "--no-verify",
                "-q",
                "-m",
                message,
            ],
            cwd=worktree,
        )
    if not committed.ok:
        problem = (committed.stderr or committed.stdout).strip() or "git commit failed"
        return Leftovers(files, False, problem)
    return Leftovers(files, True)


# `.task/` sits in a folder an AI tool can write to, but AI Taskyard reads and writes it from
# outside the tool's sandbox. So a link there, which could point anywhere, is never followed:
# `.task` must be a real folder, links in it are removed, files are read only if they are plain
# files with no other name (no hard link), and files are written by putting a new file in place.


def prepare_task_folder(worktree: Path) -> Path:
    """The `.task/` folder in a worktree, with a .gitignore so git never sees it. Links left in
    it, and files with another name elsewhere (hard links), are removed."""
    folder = _task_folder(worktree)
    for entry in folder.iterdir():
        try:
            info = entry.lstat()
        except OSError:
            continue
        hard_link = stat.S_ISREG(info.st_mode) and info.st_nlink > 1
        if stat.S_ISLNK(info.st_mode) or entry.is_junction() or hard_link:
            _remove_link(entry)
    write_to_task_folder(worktree, ".gitignore", "*\n")
    return folder


def clear_from_task_folder(worktree: Path, *names: str) -> None:
    """Remove `.task/<name>` for each name, whatever is there (a file, a folder or a link, never
    what a link points at), so only what the next run writes there is read back. A checkout of
    a task branch may hold such files if the worker committed them."""
    folder = _task_folder(worktree)
    for name in names:
        path = folder / name
        if _real_folder(path):
            shutil.rmtree(path)
        elif path.is_symlink() or path.is_junction() or path.exists():
            _remove_link(path)


def read_from_task_folder(worktree: Path, name: str) -> str | None:
    """The text of `.task/<name>` in a worktree or a checkout (`name` may be in a subfolder:
    "decisions/T-0001.md"), or None if it's missing or isn't a plain file of its own."""
    path = worktree / TASK_FOLDER
    *folders, leaf = PurePosixPath(name).parts
    for part in folders:
        if not _real_folder(path):
            return None
        path = path / part
    if not _real_folder(path):
        return None
    path = path / leaf
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        handle = os.open(path, flags)
    except OSError:
        return None
    with os.fdopen(handle, "rb") as file:
        after = os.fstat(file.fileno())
        if not stat.S_ISREG(after.st_mode) or after.st_ino != before.st_ino:
            return None
        data = file.read()
    text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def write_to_task_folder(worktree: Path, name: str, text: str) -> Path:
    """Write `.task/<name>` in a worktree: a new file takes the name's place, so a link left
    there is replaced, never written through. Returns the file's path."""
    folder = _task_folder(worktree)
    path = folder / name
    if _real_folder(path):
        shutil.rmtree(path)
    handle, temp = tempfile.mkstemp(prefix=".new-", dir=folder)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return path


def _task_folder(worktree: Path) -> Path:
    """`.task` in a worktree as a real folder: anything else in its place is removed first."""
    folder = worktree / TASK_FOLDER
    if not _real_folder(folder) and (folder.is_symlink() or folder.exists()):
        _remove_link(folder)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _real_folder(path: Path) -> bool:
    """A folder itself, not a link to one (or a Windows junction)."""
    try:
        return stat.S_ISDIR(path.lstat().st_mode) and not path.is_junction()
    except OSError:
        return False


def _remove_link(path: Path) -> None:
    """Remove a file, or a link (to a file or a folder) itself, never what it points at."""
    try:
        path.unlink()
    except (IsADirectoryError, PermissionError):
        os.rmdir(path)  # Windows: a link to a folder, or a junction


# --- what changed on a branch ------------------------------------------------------------------


MAX_CHECKED_DIFF = 50_000_000  # bytes of diff the evidence check reads; more is too big


class DiffTooBig(WorktreeError):
    """The change is too big to read through."""


@dataclass
class AddedLine:
    path: str
    line: int
    text: str
    commit: str = ""  # the commit that added it, when reading commit by commit


def commit_count(repo: Path, base: str, head: str) -> int:
    result = git(["rev-list", "--count", f"{base}..{head}"], cwd=repo)
    return int(result.stdout.strip()) if result.ok and result.stdout.strip().isdigit() else 0


def changed_files(repo: Path, base: str, head: str) -> list[str]:
    """Every path added, changed or deleted between two commits (renames as delete + add)."""
    result = git(["diff", "--name-only", "--no-renames", "-z", base, head], cwd=repo)
    if not result.ok:
        raise WorktreeError(f"couldn't list the changed files: {result.stderr.strip()}")
    return [name for name in result.stdout.split("\0") if name]


# How the diffs below are asked for: exact file names (not quoted for being non-English),
# a/ and b/ in front of them whatever your git settings say, and no programs of the project's
# own (external diff or textconv drivers) run.
_PLAIN_DIFF = ["--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/"]
_EXACT_NAMES = ["-c", "core.quotePath=false"]


LINK_MODES = ("120000", "160000")  # how git stores a symbolic link and a submodule


def linked_paths(repo: Path, base: str, head: str) -> set[str]:
    """The changed paths that are links or submodules at `head`. Git stores each as one entry,
    but it opens as a folder, so its own name may be a folder's name."""
    result = git(["diff", "--raw", "-z", "--no-renames", "--no-abbrev", base, head], cwd=repo)
    if not result.ok:
        raise WorktreeError(f"couldn't list the changed files: {result.stderr.strip()}")
    fields = result.stdout.split("\0")
    links = set()
    for meta, path in zip(fields[::2], fields[1::2], strict=False):
        modes = meta.lstrip(":").split(" ")
        if len(modes) > 1 and modes[1] in LINK_MODES:
            links.add(path)
    return links


def added_lines(repo: Path, base: str, head: str) -> Iterator[AddedLine]:
    """The lines added between two commits, with their file and line number, read as git
    writes them. Raises DiffTooBig past MAX_CHECKED_DIFF bytes."""
    args = [*_EXACT_NAMES, "diff", *_PLAIN_DIFF, "--no-renames", "-U0", base, head]
    yield from _added(_git_lines(args, repo, MAX_CHECKED_DIFF))


def added_by_commit(repo: Path, base: str, head: str) -> Iterator[AddedLine]:
    """The lines each commit between two commits added, oldest first, so a line one commit
    adds and a later one takes out is here too. Merges are left out: what a merge brings in is
    in the commits it merges. Raises DiffTooBig past MAX_CHECKED_DIFF bytes."""
    args = [
        *_EXACT_NAMES,
        "log",
        "--reverse",
        "--format=%x00%H",
        "-p",
        *_PLAIN_DIFF,
        "--no-renames",
        "-U0",
        f"{base}..{head}",
    ]
    yield from _added(_git_lines(args, repo, MAX_CHECKED_DIFF))


def _added(lines: Iterable[bytes]) -> Iterator[AddedLine]:
    """The added lines in a `-U0` diff. Header lines are read only between hunks, and each
    hunk's line counts say where it ends, so an added line that looks like a header (`++ x`
    shows as `+++ x`) is still an added line."""
    commit, path, number = "", "", 0
    removed = added = 0  # lines of the current hunk still to come
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").removesuffix("\n").removesuffix("\r")
        if removed or added:
            if line.startswith("+") and added:
                if path:
                    yield AddedLine(path, number, line[1:], commit)
                number += 1
                added -= 1
            elif line.startswith("-") and removed:
                removed -= 1
            continue  # anything else is "\ No newline at end of file"
        if line.startswith("\0"):  # git log's line for each commit (see added_by_commit)
            commit, path = line[1:].strip(), ""
        elif line.startswith("diff "):
            path = ""
        elif line.startswith("+++ "):
            path = _diff_path(line[4:])
        elif hunk := _HUNK.match(line):
            removed = int(hunk.group(1) or 1)
            number = int(hunk.group(2))
            added = int(hunk.group(3) or 1)


_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}


def _diff_path(target: str) -> str:
    """The file a `+++ ` line names, or "" for /dev/null (a deleted file)."""
    target = target.removesuffix("\t")  # git adds a tab after a name with a space in it
    if target.startswith('"'):  # quoted: it has a quote, backslash or control character
        target = _unquote(target)
    return target[2:] if target.startswith("b/") else ""


def _unquote(text: str) -> str:
    """A name as git quotes it ("b/a\\"b.txt", octal for other bytes), unquoted."""
    body = text[1:-1] if len(text) > 1 and text.endswith('"') else text[1:]
    out = bytearray()
    index = 0
    while index < len(body):
        char = body[index]
        index += 1
        if char != "\\" or index == len(body):
            out += char.encode("utf-8")
            continue
        code = body[index]
        if code in "01234567":
            digits = body[index : index + 3]
            out.append(int(digits, 8) & 0xFF)
            index += len(digits)
        else:
            out.append(_ESCAPES.get(code, ord(code) if code.isascii() else 63))
            index += 1
    return out.decode("utf-8", errors="replace")


def _git_lines(
    args: list[str], cwd: Path, max_bytes: int, timeout_s: float = 600
) -> Iterator[bytes]:
    """Run git and give its output line by line as it comes, never holding more than a line.
    Raises DiffTooBig once more than `max_bytes` has come, WorktreeError if git fails."""
    program = shutil.which("git")
    if program is None:
        raise WorktreeError("git is not installed or not on PATH")
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(
                [program, *args],
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=errors,
                env=child_env({"GIT_TERMINAL_PROMPT": "0"}),
            )
        except OSError as exc:
            raise WorktreeError(str(exc)) from exc
        assert proc.stdout is not None
        timed_out = threading.Event()

        def stop() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout_s, stop)
        timer.start()
        read = 0
        try:
            while line := proc.stdout.readline(max_bytes - read + 1):
                read += len(line)
                if read > max_bytes:
                    raise DiffTooBig(
                        f"the change is too big to check (more than {max_bytes // 1_000_000} MB "
                        "of diff); a file that big belongs outside the repository"
                    )
                yield line
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        if timed_out.is_set():
            raise WorktreeError(f"git took longer than {timeout_s:g}s")
        if proc.returncode != 0:
            errors.seek(0)
            message = errors.read().decode("utf-8", errors="replace").strip()
            raise WorktreeError(f"couldn't read the diff: {message or 'git failed'}")


def diff_text(repo: Path, base: str, head: str, limit: int = 60_000) -> str:
    """A summary and the full diff between two commits, cut to `limit` characters."""
    return _diff(repo, [base, head], limit)


def worktree_diff(repo: Path, worktree: Path, base: str, limit: int = 60_000) -> str:
    """What has changed in a worktree since `base`, committed or not, cut to `limit`
    characters. New files not yet added to git are listed by name."""
    try:
        pinned = in_worktree(repo, worktree)
    except WorktreeError as exc:
        return f"(couldn't read the worktree: {exc})"
    text = _diff(worktree, [base], limit, pinned)
    new = git([*pinned, "ls-files", "--others", "--exclude-standard"], cwd=worktree)
    names = [name for name in new.stdout.splitlines() if name.strip()]
    if names:
        shown = names[:50] + ([f"... and {len(names) - 50} more"] if len(names) > 50 else [])
        text += "\n\nNew files not yet added to git:\n" + "\n".join(shown)
    return text


def _diff(cwd: Path, revisions: list[str], limit: int, options: list[str] | None = None) -> str:
    """The summary and diff, read only as far as `limit`: git is stopped there."""
    plain = [*(options or []), "diff", *_PLAIN_DIFF]
    stat = git([*plain, "--stat", *revisions], cwd=cwd)
    text = stat.stdout.rstrip() + "\n\n"
    wanted = max(limit - len(text), 0) * 4 + 4  # bytes: a character is at most 4
    data = bytearray()
    cut = False
    try:
        for line in _git_lines([*plain, *revisions], cwd, wanted):
            data += line
    except DiffTooBig:
        cut = True
    except WorktreeError as exc:
        text += f"({exc})"
    text += data.decode("utf-8", errors="replace")
    if len(text) > limit:
        text, cut = text[:limit], True
    return text + ("\n\n[... diff cut here ...]" if cut else "")


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))
