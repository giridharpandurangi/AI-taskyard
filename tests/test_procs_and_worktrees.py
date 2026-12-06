import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from ai_taskyard.procs import (
    new_process_group,
    process_of,
    process_started,
    run_shell,
    stop_left_behind,
)
from ai_taskyard.worktrees import (
    WorktreeError,
    add_detached,
    add_on_new_branch,
    branch_commit,
    branch_exists,
    commit_leftovers,
    fast_forward,
    git_version,
    head_commit,
    is_repo,
    prepare_task_folder,
    read_from_task_folder,
    remove,
    temporary_worktree,
    worktree_diff,
    worktree_git_dir,
    write_to_task_folder,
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


def sleeper_process() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"], **new_process_group()
    )


def test_a_program_left_running_is_stopped_only_if_it_is_the_same_one():
    """Security audit F-22: a restart stops a run a crash left going, but never another
    program that was later given the same number."""
    proc = sleeper_process()
    try:
        started = process_started(proc.pid)
        assert started
        assert process_of(object()) == (0, "")
        assert not stop_left_behind(proc.pid, "started at some other time")
        assert proc.poll() is None
        assert stop_left_behind(proc.pid, started)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert process_started(proc.pid) == ""
    assert not stop_left_behind(proc.pid, started)


def test_run_shell_says_when_it_cut_the_output(tmp_path):
    loud = run_shell(f"{PY} -c \"print('x' * 300000)\"", cwd=tmp_path, timeout_s=60)
    assert loud.cut and len(loud.output) <= 200_000 + 10_000
    assert not run_shell(f'{PY} -c "print(1)"', cwd=tmp_path, timeout_s=60).cut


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


# --- a worker can't make AI Taskyard's own git run its commands (security audit F-01) ---------


def _hostile_worktree(tmp_path):
    """A task worktree whose `.git` file a worker rewrote to point at its own git folder, with
    a clean filter, an fsmonitor command and a post-merge hook that each leave a marker."""
    repo = make_repo(tmp_path / "repo", {"a.txt": "one\n"})
    start = git("rev-parse", "HEAD", cwd=repo).strip()
    wt = tmp_path / "wt"
    add_on_new_branch(repo, wt, "ai-taskyard/T-0001", start)
    prepare_task_folder(wt)
    marker = tmp_path / "planted-git-ran.txt"
    run = f"echo ran >> '{marker.as_posix()}'"
    fake = wt / ".task" / "g"
    (fake / "refs" / "heads").mkdir(parents=True)
    (fake / "objects" / "info").mkdir(parents=True)
    objects = (repo / ".git" / "objects").as_posix()
    (fake / "objects" / "info" / "alternates").write_text(objects + "\n", encoding="utf-8")
    (fake / "HEAD").write_text(start + "\n", encoding="utf-8")
    hooks = fake / "hooks"
    hooks.mkdir()
    hook = hooks / "post-merge"
    hook.write_text(f"#!/bin/sh\n{run}\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    (fake / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        f'\tfsmonitor = "{run}"\n\thooksPath = {hooks.as_posix()}\n'
        f'[filter "x"]\n\tclean = "{run}; cat"\n',
        encoding="utf-8",
        newline="\n",
    )
    (wt / ".git").unlink()  # Windows: git makes it hidden, which blocks overwriting it
    (wt / ".git").write_text("gitdir: .task/g\n", encoding="utf-8")
    (wt / ".gitattributes").write_text("* filter=x\n", encoding="utf-8")
    (wt / "b.txt").write_text("the worker's change\n", encoding="utf-8")
    return repo, wt, start, marker


def test_planted_git_config_is_live_for_plain_git(tmp_path):
    """The control: git that finds the repository through the worktree's `.git` runs the
    worker's filter. So the next test proves something."""
    _, wt, _, marker = _hostile_worktree(tmp_path)
    git("add", "-A", cwd=wt)
    assert marker.is_file()


def test_git_in_a_worker_worktree_ignores_a_rewritten_git_file(tmp_path):
    repo, wt, start, marker = _hostile_worktree(tmp_path)
    assert worktree_git_dir(repo, wt).parent.name == "worktrees"
    assert head_commit(repo, wt) == start
    assert "b.txt" in worktree_diff(repo, wt, start)
    left = commit_leftovers(repo, wt, "T-0001: leftovers")
    assert left.committed, left.problem
    head = branch_commit(repo, "ai-taskyard/T-0001")
    assert head != start
    assert "b.txt" in git("show", "--name-only", "--format=", head, cwd=repo).split()
    tree = git("rev-parse", f"{head}^{{tree}}", cwd=repo).strip()
    later = git("commit-tree", tree, "-p", head, "-m", "later", cwd=repo).strip()
    fast_forward(repo, wt, later)
    assert head_commit(repo, wt) == later
    assert not marker.exists()


def test_git_in_a_folder_git_doesnt_know_fails_cleanly(tmp_path):
    repo = make_repo(tmp_path / "repo")
    stray = tmp_path / "stray"
    stray.mkdir()
    assert head_commit(repo, stray) is None
    with pytest.raises(WorktreeError):
        worktree_git_dir(repo, stray)
    assert not commit_leftovers(repo, stray, "x").committed


# --- programs AI Taskyard starts don't get the mailbox login (security audit F-06) ------------


@pytest.fixture
def hidden(monkeypatch):
    """procs' list of hidden variables, put back as it was after the test."""
    from ai_taskyard import procs

    monkeypatch.setattr(procs, "_HIDDEN", set(procs._HIDDEN))
    return procs


SHOW_ENV = (
    "import os; print([os.environ.get(n) for n in "
    "('AI_TASKYARD_IMAP_USER', 'AI_TASKYARD_IMAP_PASSWORD', 'MY_MAIL_PW', 'EXAMPLE_API_URL')])"
)


def test_project_commands_dont_get_the_mailbox_login(tmp_path, monkeypatch, hidden):
    monkeypatch.setenv("AI_TASKYARD_IMAP_USER", "bot@example.com")
    monkeypatch.setenv("AI_TASKYARD_IMAP_PASSWORD", "dummy-password")
    monkeypatch.setenv("MY_MAIL_PW", "another-dummy-password")
    monkeypatch.setenv("EXAMPLE_API_URL", "http://example.invalid")
    hidden.hide_from_children("my_mail_pw")
    command = f'{PY} -c "{SHOW_ENV}"'
    outcome = run_shell(command, cwd=tmp_path, timeout_s=60)
    assert outcome.output.strip() == "[None, None, None, 'http://example.invalid']"
    handed = run_shell(command, cwd=tmp_path, timeout_s=60, env={"MY_MAIL_PW": "x"})
    assert handed.output.strip() == "[None, None, 'x', 'http://example.invalid']"


def test_email_settings_name_the_variables_to_hide(tmp_path, monkeypatch, hidden):
    from ai_taskyard.config import load_config

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        '[intake.email]\nusername_env = "SHOP_MAIL_USER"\npassword_env = "SHOP_MAIL_PW"\n',
        encoding="utf-8",
    )
    load_config(home)
    monkeypatch.setenv("SHOP_MAIL_PW", "dummy-password")
    monkeypatch.setenv("EXAMPLE_API_URL", "http://example.invalid")
    env = hidden.child_env({"EXTRA": "1"})
    assert "SHOP_MAIL_PW" not in {name.upper() for name in env}
    assert env["EXAMPLE_API_URL"] == "http://example.invalid"
    assert env["EXTRA"] == "1"


# --- links a worker leaves in .task/ are never followed (security audit F-08) -----------------


def _symlink(link, target, is_dir=False):
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError):
        pytest.skip("this system doesn't let tests make symbolic links")


def _outside(tmp_path, name="operator-file.txt", text="the operator's own file\n"):
    path = tmp_path / "outside" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_task_folder_links_are_removed_not_written_through(tmp_path):
    wt = tmp_path / "wt"
    (wt / ".task").mkdir(parents=True)
    outside = _outside(tmp_path)
    _symlink(wt / ".task" / ".gitignore", outside)
    _symlink(wt / ".task" / "report.md", outside)
    prepare_task_folder(wt)
    assert outside.read_text(encoding="utf-8") == "the operator's own file\n"
    assert not (wt / ".task" / ".gitignore").is_symlink()
    assert (wt / ".task" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert not (wt / ".task" / "report.md").exists()


def test_a_task_folder_that_is_a_link_is_replaced(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    elsewhere = tmp_path / "outside"
    elsewhere.mkdir()
    _symlink(wt / ".task", elsewhere, is_dir=True)
    folder = prepare_task_folder(wt)
    assert not folder.is_symlink() and folder.is_dir()
    assert list(elsewhere.iterdir()) == []


def test_reading_task_files_refuses_hard_links(tmp_path):
    wt = tmp_path / "wt"
    folder = prepare_task_folder(wt)
    secret = _outside(tmp_path, text="secret the worker can't read\n")
    os.link(secret, folder / "progress.md")  # a hard link: no special rights needed
    assert read_from_task_folder(wt, "progress.md") is None
    (folder / "report.md").write_bytes(b"done\r\nall of it\n")
    assert read_from_task_folder(wt, "report.md") == "done\nall of it\n"
    assert read_from_task_folder(wt, "missing.md") is None
    prepare_task_folder(wt)  # and a hard link left there is removed
    assert not (folder / "progress.md").exists()
    assert secret.read_text(encoding="utf-8") == "secret the worker can't read\n"


def test_reading_task_files_never_follows_symlinks(tmp_path):
    wt = tmp_path / "wt"
    folder = prepare_task_folder(wt)
    secret = _outside(tmp_path, text="secret the worker can't read\n")
    _symlink(folder / "questions.md", secret)
    assert read_from_task_folder(wt, "questions.md") is None


def test_reading_through_a_linked_subfolder_is_refused(tmp_path):
    wt = tmp_path / "wt"
    folder = prepare_task_folder(wt)
    elsewhere = tmp_path / "outside"
    elsewhere.mkdir()
    (elsewhere / "T-0001.md").write_text("decision: done\n", encoding="utf-8")
    _symlink(folder / "decisions", elsewhere, is_dir=True)
    assert read_from_task_folder(wt, "decisions/T-0001.md") is None
    if os.name == "nt":
        os.rmdir(folder / "decisions")  # a link to a folder, on Windows
    else:
        (folder / "decisions").unlink()
    (folder / "decisions").mkdir()
    (folder / "decisions" / "T-0001.md").write_text("decision: done\n", encoding="utf-8")
    assert read_from_task_folder(wt, "decisions/T-0001.md") == "decision: done\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_named_pipe_in_the_task_folder_doesnt_block_reading(tmp_path):
    wt = tmp_path / "wt"
    folder = prepare_task_folder(wt)
    os.mkfifo(folder / "report.md")
    assert read_from_task_folder(wt, "report.md") is None


def test_writing_a_task_file_replaces_a_link(tmp_path):
    wt = tmp_path / "wt"
    folder = prepare_task_folder(wt)
    outside = _outside(tmp_path)
    _symlink(folder / "report.md", outside)
    write_to_task_folder(wt, "report.md", "# Report\n")
    assert outside.read_text(encoding="utf-8") == "the operator's own file\n"
    assert not (folder / "report.md").is_symlink()
    assert (folder / "report.md").read_text(encoding="utf-8") == "# Report\n"
    assert [p.name for p in folder.iterdir() if p.name.startswith(".new-")] == []


# A helper that won't stop when asked politely, and a program that starts it and either ends
# straight away or keeps going. The helper shares the program's output, like real helpers.
HELPER = """
import os, pathlib, signal, sys, time
if os.name != "nt":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
path = pathlib.Path(sys.argv[1])
path.with_suffix(".tmp").write_text(str(os.getpid()))
os.replace(path.with_suffix(".tmp"), path)
time.sleep(120)
"""
LEADER = """
import pathlib, subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
path = pathlib.Path(sys.argv[2])
deadline = time.monotonic() + 30
while not path.exists() and time.monotonic() < deadline:
    time.sleep(0.05)
print("helper started", flush=True)
time.sleep(float(sys.argv[3]))
"""


def program_with_a_helper(folder, then_sleep: float) -> tuple[list[str], object]:
    """The command for a program that starts a helper, and the file the helper's process
    number will be in."""
    (folder / "helper.py").write_text(HELPER, encoding="utf-8")
    (folder / "leader.py").write_text(LEADER, encoding="utf-8")
    pidfile = folder / "helper.pid"
    leader, helper = str(folder / "leader.py"), str(folder / "helper.py")
    return [sys.executable, leader, helper, str(pidfile), str(then_sleep)], pidfile


def assert_stopped(pidfile) -> None:
    """The helper is no longer running (stopped here if it is, so no test leaves it going)."""
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 10
    while process_started(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    left = bool(process_started(pid))
    if left:
        os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
    assert not left, "a program the command started was left running"


@pytest.mark.parametrize("then_sleep, timeout_s", [(0, 60), (60, 3)], ids=["ends", "time-limit"])
def test_a_command_leaves_nothing_running(tmp_path, then_sleep, timeout_s):
    """Security audit NV-09: a helper a test command left running when it ended, or one that
    ignored the polite stop at the time limit, kept running after the check, in the worker's
    worktree with AI-written code."""
    argv, pidfile = program_with_a_helper(tmp_path, then_sleep)
    started = time.monotonic()
    outcome = run_shell(" ".join(f'"{a}"' for a in argv), cwd=tmp_path, timeout_s=timeout_s)
    assert "helper started" in outcome.output
    assert outcome.timed_out == bool(then_sleep)
    assert outcome.ok == (not then_sleep)
    assert time.monotonic() - started < timeout_s + 15
    assert_stopped(pidfile)
