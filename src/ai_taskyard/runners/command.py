"""The command runner: runs any command-line AI tool, set up by a block in config.toml.

    [runners.standard]
    type = "command"
    command = ["some-agent-cli", "--model", "some-model"]
    prompt = "stdin"            # stdin | arg | file
    version_command = ["some-agent-cli", "--version"]
    startup_block_patterns = ["sign in", "log in", "trust this folder"]

With `prompt = "arg"` the prompt is added as the last argument, or put where `{prompt}` appears.
With `prompt = "file"` it is written to `.task/prompt-<role>.md` in the working folder, and that
path is added the same way (or put where `{prompt_file}` appears).

Optional text patterns (regular expressions, case-insensitive) say how to recognise a sign-in
prompt, a rate limit or a login error when the tool exits with an error, and `cost_pattern`
reads the cost if the tool prints it.
"""

from __future__ import annotations

import codecs
import contextlib
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ai_taskyard.runners.base import CheckResult, FailureKind, RunRequest, RunResult

PROMPT_MODES = ("stdin", "arg", "file")
VERSION_TIMEOUT_S = 30
PLACEHOLDER_RE = re.compile(r"<[^<>\s][^<>]*>")

# Used when the config doesn't list its own patterns. Only checked when the tool exits with
# an error, so ordinary output that mentions these words can't turn a success into a failure.
DEFAULT_RATE_LIMIT_PATTERNS = (r"rate.?limit", r"too many requests", r"\b429\b", r"quota")
DEFAULT_AUTH_ERROR_PATTERNS = (
    r"not (logged|signed) in",
    r"(log|sign) ?in (has )?expired",
    r"unauthori[sz]ed",
    r"invalid api key",
    r"\b401\b",
)


@dataclass
class CommandSpec:
    name: str
    command: list[str]
    prompt: str = "stdin"
    version_command: list[str] | None = None
    startup_block_patterns: list[str] = field(default_factory=list)
    rate_limit_patterns: list[str] = field(default_factory=lambda: [*DEFAULT_RATE_LIMIT_PATTERNS])
    auth_error_patterns: list[str] = field(default_factory=lambda: [*DEFAULT_AUTH_ERROR_PATTERNS])
    cost_pattern: str | None = None

    def placeholders(self) -> list[str]:
        """Unfilled `<...>` parts, like `<agent-cli>` in the example config."""
        found: list[str] = []
        for part in [*self.command, *(self.version_command or [])]:
            for match in PLACEHOLDER_RE.findall(part):
                if match not in found:
                    found.append(match)
        return found


class CommandRunner:
    def __init__(self, spec: CommandSpec):
        self.spec = spec
        self.name = spec.name

    def identity(self) -> str:
        return " ".join(self.spec.command)

    def check(self) -> CheckResult:
        placeholders = self.spec.placeholders()
        if placeholders:
            return CheckResult(
                False,
                f"replace the placeholders {', '.join(placeholders)} with a real tool and model",
            )
        program = _find_program(self.spec.command[0])
        if program is None:
            return CheckResult(False, f"{self.spec.command[0]!r} is not installed or not on PATH")
        if not self.spec.version_command:
            return CheckResult(True, f"found {program} (no version_command set)")
        version_program = _find_program(self.spec.version_command[0])
        if version_program is None:
            name = self.spec.version_command[0]
            return CheckResult(False, f"{name!r} is not installed or not on PATH")
        try:
            done = subprocess.run(
                [version_program, *self.spec.version_command[1:]],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=VERSION_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(False, f"version command didn't answer in {VERSION_TIMEOUT_S}s")
        except OSError as exc:
            return CheckResult(False, f"version command couldn't start: {exc}")
        text = (done.stdout + done.stderr).decode("utf-8", errors="replace")
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        if done.returncode != 0:
            return CheckResult(False, f"version command failed (exit {done.returncode}) {first}")
        return CheckResult(True, first[:120] or "responds")

    def start(self, request: RunRequest) -> CommandHandle:
        placeholders = self.spec.placeholders()
        if placeholders:
            return CommandHandle.failed(
                FailureKind.MISSING, f"runner {self.name!r} still has placeholders"
            )
        program = _find_program(self.spec.command[0])
        if program is None:
            return CommandHandle.failed(
                FailureKind.MISSING, f"{self.spec.command[0]!r} is not installed or not on PATH"
            )
        if unsafe_argument_passing(program, self.spec.prompt):
            return CommandHandle.failed(
                FailureKind.CRASH,
                f"{Path(program).name} is a Windows batch file; passing the prompt as an argument "
                'through it is not safe. Use prompt = "stdin" or prompt = "file".',
            )
        argv, stdin_text = self._build(program, request)
        return CommandHandle(self.spec, request, argv, stdin_text)

    def _build(self, program: str, request: RunRequest) -> tuple[list[str], str | None]:
        args = self.spec.command[1:]
        mode = self.spec.prompt
        if mode == "stdin":
            return [program, *args], request.prompt
        if mode == "arg":
            return [program, *_place(args, "{prompt}", request.prompt)], None
        prompt_file = request.workdir / ".task" / f"prompt-{request.role}.md"
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(request.prompt, encoding="utf-8", newline="\n")
        return [program, *_place(args, "{prompt_file}", str(prompt_file))], None


class CommandHandle:
    """One running tool. Output is read in the background, so the tool never blocks on a full
    pipe, and a timer stops it (with any programs it started) when it runs too long."""

    def __init__(
        self,
        spec: CommandSpec,
        request: RunRequest,
        argv: list[str],
        stdin_text: str | None,
    ):
        self._spec = spec
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self._started = time.monotonic()
        self._last_activity = datetime.now().astimezone()
        self._stop_reason: str | None = None
        self._done = threading.Event()
        self._result: RunResult | None = None
        self._proc: subprocess.Popen[bytes] | None = None

        try:
            self._proc = subprocess.Popen(
                argv,
                cwd=request.workdir,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                **_new_process_group(),
            )
        except OSError as exc:
            kind = FailureKind.MISSING if isinstance(exc, FileNotFoundError) else FailureKind.CRASH
            self._finish(RunResult(None, f"could not start: {exc}", 0.0, kind))
            return

        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        if stdin_text is not None:
            threading.Thread(target=self._feed, args=(stdin_text,), daemon=True).start()
        threading.Thread(target=self._watch, args=(request.timeout_s,), daemon=True).start()

    @classmethod
    def failed(cls, kind: str, message: str) -> CommandHandle:
        """A handle for a run that couldn't start at all."""
        handle = cls.__new__(cls)
        handle._lock = threading.Lock()
        handle._chunks = [message]
        handle._last_activity = datetime.now().astimezone()
        handle._done = threading.Event()
        handle._proc = None
        handle._stop_reason = None
        handle._finish(RunResult(None, message, 0.0, kind))
        return handle

    # --- RunHandle ---------------------------------------------------------------------------

    def is_running(self) -> bool:
        return not self._done.is_set()

    def last_activity(self) -> datetime:
        with self._lock:
            return self._last_activity

    def output_so_far(self) -> str:
        with self._lock:
            return "".join(self._chunks)

    def stop(self) -> None:
        with self._lock:
            if self._done.is_set() or self._proc is None or self._proc.poll() is not None:
                return
            self._stop_reason = self._stop_reason or FailureKind.STOPPED
        _kill_tree(self._proc)
        self._done.wait(timeout=30)

    def result(self) -> RunResult:
        self._done.wait()
        assert self._result is not None
        return self._result

    # --- background threads ------------------------------------------------------------------

    def _read(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        stream = self._proc.stdout
        while True:
            chunk = stream.read1(65536)
            text = decoder.decode(chunk, final=not chunk)
            if text:
                with self._lock:
                    self._chunks.append(text)
                    self._last_activity = datetime.now().astimezone()
            if not chunk:
                return

    def _feed(self, text: str) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        try:
            self._proc.stdin.write(text.encode("utf-8"))
            self._proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass  # the tool exited or closed its input early; its exit code tells the story

    def _watch(self, timeout_s: float) -> None:
        assert self._proc is not None
        try:
            self._proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            with self._lock:
                self._stop_reason = self._stop_reason or FailureKind.TIMEOUT
            _kill_tree(self._proc)
        # Programs the tool started may still hold the output pipe open; don't wait forever.
        self._reader.join(timeout=10)
        duration = time.monotonic() - self._started
        output = self.output_so_far()
        self._finish(
            RunResult(
                exit_code=self._proc.returncode,
                output=output,
                duration_s=duration,
                failure_kind=self._stop_reason
                or classify_exit(self._spec, self._proc.returncode, output),
                cost=read_cost(self._spec, output),
            )
        )

    def _finish(self, result: RunResult) -> None:
        self._result = result
        self._done.set()


# --- helpers ---------------------------------------------------------------------------------


def classify_exit(spec: CommandSpec, exit_code: int | None, output: str) -> str | None:
    """None for success; otherwise why the tool failed, judged from its output."""
    if exit_code == 0:
        return None
    for kind, patterns in (
        (FailureKind.AUTH, spec.auth_error_patterns),
        (FailureKind.STARTUP, spec.startup_block_patterns),
        (FailureKind.RATE_LIMIT, spec.rate_limit_patterns),
    ):
        if any(re.search(p, output, re.IGNORECASE) for p in patterns):
            return kind
    return FailureKind.CRASH


def read_cost(spec: CommandSpec, output: str) -> float | None:
    if not spec.cost_pattern:
        return None
    matches = list(re.finditer(spec.cost_pattern, output, re.IGNORECASE))
    if not matches:
        return None
    try:
        return float(matches[-1].group(1).replace(",", ""))
    except (IndexError, ValueError):
        return None


def unsafe_argument_passing(program: str, prompt_mode: str, os_name: str = os.name) -> bool:
    """On Windows, .bat and .cmd files run through cmd.exe, which can misread special
    characters in arguments. Task text must never be passed that way."""
    return (
        os_name == "nt"
        and prompt_mode == "arg"
        and Path(program).suffix.lower() in {".bat", ".cmd"}
    )


def _place(args: list[str], token: str, value: str) -> list[str]:
    if any(token in arg for arg in args):
        return [arg.replace(token, value) for arg in args]
    return [*args, value]


def _find_program(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    path = Path(name).expanduser()
    return str(path) if path.is_file() else None


def _new_process_group() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop the tool and every program it started."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
