"""Running programs: start them in their own process group, read their output in the
background, and stop them together with anything they started."""

from __future__ import annotations

import codecs
import contextlib
import os
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

MAX_KEPT_OUTPUT = 200_000  # characters; the end of the output is kept, where results usually are

# The mailbox login is for AI Taskyard alone (SPEC.md 6.12): no program it starts gets it, not
# the project's commands, the AI tools or git. These are the default names; the email settings
# can name others, which config.py adds.
_HIDDEN = {"AI_TASKYARD_IMAP_USER", "AI_TASKYARD_IMAP_PASSWORD"}


def hide_from_children(*names: str) -> None:
    """Never pass these environment variables to a program AI Taskyard starts."""
    _HIDDEN.update(name.upper() for name in names)


# Windows looks for a program in the current folder before it looks on PATH: cmd.exe does (and
# so do the .cmd launchers npm installs for AI tools, when they start `node`), and so does
# shutil.which. The current folder is often a worktree an AI worker wrote, so a node.cmd or
# git.bat it left there would run as you, outside the AI tool's sandbox. This setting, which
# Windows itself reads, turns that search off.
_NO_CURRENT_FOLDER = "NODEFAULTCURRENTDIRECTORYINEXEPATH"


def never_look_in_the_current_folder() -> None:
    """Windows: programs AI Taskyard looks up (shutil.which) are never taken from the current
    folder. Done once, when this module is first imported."""
    if os.name == "nt":
        os.environ[_NO_CURRENT_FOLDER] = "1"


never_look_in_the_current_folder()


def child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a program AI Taskyard starts: its own without the mailbox login,
    plus `extra`. On Windows the program never looks for others in its own folder first."""
    env = {name: value for name, value in os.environ.items() if name.upper() not in _HIDDEN}
    env.update(extra or {})
    if os.name == "nt":
        env = {name: value for name, value in env.items() if name.upper() != _NO_CURRENT_FOLDER}
        env[_NO_CURRENT_FOLDER] = "1"
    return env


def new_process_group() -> dict:
    """Popen settings that put the program in its own group, so it can be stopped as a whole."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


class Program(subprocess.Popen):
    """A program started in its own group, so `kill_tree` stops it with every program it
    starts, also ones still running after it ended. On Windows the group is a job object
    (see winjob.py), which Windows also ends if AI Taskyard itself is killed."""

    def __init__(self, args, **kwargs) -> None:
        self._job: int | None = None
        self._job_lock = threading.Lock()
        if os.name != "nt":
            super().__init__(args, **new_process_group(), **kwargs)
            return
        from ai_taskyard import winjob

        # Started paused, so it can't start anything before it is in its job.
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | winjob.CREATE_SUSPENDED
        super().__init__(args, creationflags=flags, **kwargs)
        self._job = winjob.job_for(self.pid)  # None if Windows refused: taskkill, as before
        if not winjob.resume(self.pid):
            self.kill()
            self.wait()
            self.end_job()
            for stream in (self.stdin, self.stdout, self.stderr):
                if stream is not None:
                    stream.close()
            raise OSError("the program started but could not be let run")

    def end_job(self) -> bool:
        """Windows: stop everything in the program's job. False if it has none (any more)."""
        with self._job_lock:
            job, self._job = self._job, None
        if job is None:
            return False
        from ai_taskyard import winjob

        winjob.end(job)
        return True


def process_of(handle: object) -> tuple[int, str]:
    """The process number of a run's program, and when it started (see `process_started`), or
    (0, "") for a run with no program of its own."""
    pid = getattr(handle, "pid", None) or 0
    return (pid, process_started(pid)) if pid else (0, "")


def process_started(pid: int) -> str:
    """When the running process `pid` started, as the system says. With the number, it tells
    the process apart from a later one given the same number. "" if no such process is
    running, or it can't be told."""
    if pid <= 0:
        return ""
    if os.name == "nt":
        return _windows_started(pid)
    if Path("/proc/self/stat").exists():  # Linux
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()
        except OSError:
            return ""
        if len(fields) < 20 or fields[0] in ("Z", "X"):  # gone, or ended and not yet reaped
            return ""
        return f"started {fields[19]}"
    try:  # macOS and others
        done = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    state, _, started = done.stdout.strip().partition(" ")
    return "" if not started or state.startswith("Z") else f"started {started.strip()}"


def _windows_started(pid: int) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")  # its own copy, so the types set here stay here
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
            return ""  # 259: STILL_ACTIVE
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return ""
        return f"started {times[0].dwHighDateTime << 32 | times[0].dwLowDateTime}"
    finally:
        kernel32.CloseHandle(handle)


def stop_left_behind(pid: int, started: str) -> bool:
    """Stop a program that an earlier AI Taskyard started and left running when it was killed
    (with everything that program started), if process `pid` is still that program: it
    started when recorded. Returns True if it was stopped."""
    if not started or process_started(pid) != started:
        return False
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)  # its own group: new_process_group()
    return True


def kill_tree(proc: subprocess.Popen, grace_s: float = 5.0) -> None:
    """Stop a program and every program it started: also, once it has ended, any it left
    running, and any that ignore the polite request to stop. Called when a run ends, however
    it ended, so nothing a run started outlives it."""
    if os.name == "nt":
        if not (isinstance(proc, Program) and proc.end_job()) and proc.poll() is None:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
    else:
        _end_group(proc, grace_s)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _end_group(proc: subprocess.Popen, grace_s: float) -> None:
    """POSIX: ask everything in the program's group to stop, and make whatever is still there
    after `grace_s` stop. The group, numbered after the program (start_new_session), lasts
    while anything is left in it, even after the program ended, and its number isn't given
    to another program until then."""
    group = proc.pid
    if not _signal_group(group, signal.SIGTERM):
        return  # nothing left in it
    deadline = time.monotonic() + grace_s
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace_s)
    while time.monotonic() < deadline and _signal_group(group, 0):
        time.sleep(0.05)
    _signal_group(group, signal.SIGKILL)


def _signal_group(group: int, sig: int) -> bool:
    """Send `sig` to a process group; False if nothing is left in it."""
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # something is there, but not ours to signal
    return True


def start_reader(proc: subprocess.Popen, on_text: Callable[[str], None]) -> threading.Thread:
    """Read the program's output in the background, so it never blocks on a full pipe."""

    def read() -> None:
        assert proc.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = proc.stdout.read1(65536)
            text = decoder.decode(chunk, final=not chunk)
            if text:
                on_text(text)
            if not chunk:
                return

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread


@dataclass
class ShellOutcome:
    exit_code: int | None  # None if it never started or was stopped at the time limit
    output: str
    duration_s: float
    timed_out: bool = False
    start_error: str = ""  # why it couldn't start, if it couldn't
    stopped: bool = False  # stopped on request before it finished
    cut: bool = False  # it printed more than MAX_KEPT_OUTPUT: the start of `output` is gone

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.stopped


def run_shell(
    command: str,
    cwd: Path,
    timeout_s: float,
    env: Mapping[str, str] | None = None,
    stop: threading.Event | None = None,
) -> ShellOutcome:
    """Run one of the project's own commands (like `make test`) through the system shell,
    with AI Taskyard's environment minus the mailbox login, plus `env`.

    Setting `stop` ends it early, with anything it started.
    """
    started = time.monotonic()
    chunks: deque[str] = deque()
    size = 0
    cut = False
    lock = threading.Lock()

    def keep(text: str) -> None:
        nonlocal size, cut
        with lock:
            chunks.append(text)
            size += len(text)
            while size > MAX_KEPT_OUTPUT and len(chunks) > 1:
                size -= len(chunks.popleft())
                cut = True

    try:
        proc = Program(
            command,
            shell=True,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=child_env(env),
        )
    except OSError as exc:
        return ShellOutcome(None, "", time.monotonic() - started, start_error=str(exc))

    reader = start_reader(proc, keep)
    deadline = started + timeout_s
    timed_out = stopped = False
    while True:
        remaining = max(deadline - time.monotonic(), 0)
        try:
            proc.wait(timeout=min(remaining, 0.2) if stop is not None else remaining)
            break
        except subprocess.TimeoutExpired:
            if stop is not None and stop.is_set():
                stopped = True
            elif time.monotonic() >= deadline:
                timed_out = True
            else:
                continue
            break
    kill_tree(proc)  # with what it started, still running or left running after it ended
    reader.join(timeout=10)
    with lock:
        output = "".join(chunks)
    return ShellOutcome(
        exit_code=None if timed_out or stopped else proc.returncode,
        output=output,
        duration_s=time.monotonic() - started,
        timed_out=timed_out,
        stopped=stopped,
        cut=cut,
    )
