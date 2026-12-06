"""Command runner tests. They run a stand-in tool (fixtures/agent_stub.py), never a real AI."""

import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from ai_taskyard.procs import never_look_in_the_current_folder, process_of, stop_left_behind
from ai_taskyard.runners.base import FailureKind, RunRequest, run_and_wait
from ai_taskyard.runners.command import (
    CommandHandle,
    CommandRunner,
    CommandSpec,
    classify_exit,
    read_cost,
    unsafe_argument_passing,
)

STUB = str(Path(__file__).parent / "fixtures" / "agent_stub.py")


def runner(*stub_args: str, prompt: str = "stdin", **spec) -> CommandRunner:
    command = [sys.executable, STUB, *stub_args]
    return CommandRunner(CommandSpec(name="stub", command=command, prompt=prompt, **spec))


def request(tmp_path, prompt="Fix the login page", timeout_s=60, role="worker") -> RunRequest:
    return RunRequest(role=role, prompt=prompt, workdir=tmp_path, timeout_s=timeout_s)


def test_prompt_on_stdin(tmp_path):
    result = run_and_wait(runner("--read-stdin"), request(tmp_path, prompt="Fix: caf\u00e9 page"))
    assert result.ok
    assert result.exit_code == 0
    assert "stdin: Fix: caf\u00e9 page" in result.output


def test_prompt_as_last_argument(tmp_path):
    result = run_and_wait(runner(prompt="arg"), request(tmp_path, prompt="Fix it now"))
    assert "arg: Fix it now" in result.output


def test_prompt_argument_placeholder(tmp_path):
    r = runner("--say", "before", "{prompt}", prompt="arg")
    result = run_and_wait(r, request(tmp_path, prompt="P"))
    assert "arg: P" in result.output


def test_prompt_in_file(tmp_path):
    result = run_and_wait(runner("--read-file", prompt="file"), request(tmp_path, role="verifier"))
    assert "file: Fix the login page" in result.output
    assert (tmp_path / ".task" / "prompt-verifier.md").read_text(encoding="utf-8") == (
        "Fix the login page"
    )


def test_runs_in_the_workdir(tmp_path):
    run_and_wait(runner("--write", "made.txt=hello"), request(tmp_path))
    assert (tmp_path / "made.txt").read_text(encoding="utf-8") == "hello"


def test_crash(tmp_path):
    result = run_and_wait(runner("--say", "boom", "--exit", "3"), request(tmp_path))
    assert result.exit_code == 3
    assert result.failure_kind == FailureKind.CRASH


@pytest.mark.parametrize(
    "said, kind",
    [
        ("Error: rate limit reached, try later", FailureKind.RATE_LIMIT),
        ("HTTP 429 Too Many Requests", FailureKind.RATE_LIMIT),
        ("You are not logged in. Run login first.", FailureKind.AUTH),
        ("Please sign in to continue", FailureKind.STARTUP),
    ],
)
def test_failure_kind_from_output(tmp_path, said, kind):
    r = runner("--say", said, "--exit", "1", startup_block_patterns=["sign in"])
    assert run_and_wait(r, request(tmp_path)).failure_kind == kind


def test_patterns_only_matter_on_error(tmp_path):
    r = runner("--say", "Added handling for HTTP 429 rate limit errors")
    assert run_and_wait(r, request(tmp_path)).ok


def test_cost_read_from_output(tmp_path):
    r = runner("--say", "Total cost: $1,234.50", cost_pattern=r"total cost: \$([\d.,]+)")
    assert run_and_wait(r, request(tmp_path)).cost == 1234.5


def test_timeout_stops_the_tool(tmp_path):
    started = time.monotonic()
    result = run_and_wait(runner("--sleep", "30"), request(tmp_path, timeout_s=1))
    assert result.failure_kind == FailureKind.TIMEOUT
    assert time.monotonic() - started < 15


def test_stop_also_stops_programs_it_started(tmp_path):
    handle = runner("--say", "working", "--child", "60", "--sleep", "60").start(request(tmp_path))
    deadline = time.monotonic() + 10
    while "working" not in handle.output_so_far() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert handle.is_running()
    started = time.monotonic()
    handle.stop()
    result = handle.result()
    assert result.failure_kind == FailureKind.STOPPED
    assert time.monotonic() - started < 20  # didn't wait for the child's 60 seconds
    assert "working" in result.output


def test_a_restart_can_stop_a_tool_left_running_with_what_it_started(tmp_path):
    """Security audit F-22: what a later AI Taskyard needs to stop a tool an earlier one left
    going is recorded, and stopping it stops the programs it started too."""
    handle = runner("--say", "working", "--child", "60", "--sleep", "60").start(request(tmp_path))
    deadline = time.monotonic() + 10
    while "working" not in handle.output_so_far() and time.monotonic() < deadline:
        time.sleep(0.05)
    pid, when = process_of(handle)
    assert pid == handle.pid and when
    started = time.monotonic()
    assert stop_left_behind(pid, when)
    handle.result()
    assert time.monotonic() - started < 20  # the child, holding the output open, was stopped


def test_activity_and_output_while_running(tmp_path):
    handle = runner("--say", "step 1", "--sleep", "1").start(request(tmp_path))
    first = handle.last_activity()
    deadline = time.monotonic() + 10
    while "step 1" not in handle.output_so_far() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "step 1" in handle.output_so_far()
    assert handle.last_activity() >= first
    assert handle.result().ok


def test_missing_tool(tmp_path):
    r = CommandRunner(CommandSpec(name="x", command=["no-such-agent-tool-xyz"]))
    result = run_and_wait(r, request(tmp_path))
    assert result.failure_kind == FailureKind.MISSING
    assert result.exit_code is None
    assert not r.check().ok
    assert "not installed" in r.check().message


def test_placeholders_block_start_and_check(tmp_path):
    spec = CommandSpec(name="x", command=["<agent-cli>", "--model", "<model>"])
    assert spec.placeholders() == ["<agent-cli>", "<model>"]
    r = CommandRunner(spec)
    assert run_and_wait(r, request(tmp_path)).failure_kind == FailureKind.MISSING
    check = r.check()
    assert not check.ok
    assert "<agent-cli>, <model>" in check.message


def test_check_uses_version_command():
    r = runner(version_command=[sys.executable, STUB, "--version"])
    check = r.check()
    assert check.ok
    assert check.message == "agent-stub 1.2.3"


def test_check_failing_version_command():
    r = runner(version_command=[sys.executable, STUB, "--exit", "2"])
    check = r.check()
    assert not check.ok
    assert "exit 2" in check.message


def test_check_without_version_command():
    check = runner().check()
    assert check.ok
    assert "no version_command" in check.message


def test_identity_is_the_command():
    a = CommandRunner(CommandSpec(name="a", command=["tool", "--model", "m1"]))
    b = CommandRunner(CommandSpec(name="b", command=["tool", "--model", "m1"]))
    assert a.identity() == b.identity() == "tool --model m1"


def test_windows_batch_files_never_get_the_prompt_as_argument():
    assert unsafe_argument_passing(r"C:\tools\agent.cmd", "arg", os_name="nt")
    assert unsafe_argument_passing(r"C:\tools\agent.BAT", "arg", os_name="nt")
    assert not unsafe_argument_passing(r"C:\tools\agent.cmd", "stdin", os_name="nt")
    assert not unsafe_argument_passing(r"C:\tools\agent.exe", "arg", os_name="nt")
    assert not unsafe_argument_passing("/usr/bin/agent.cmd", "arg", os_name="posix")


def test_classify_and_cost_helpers():
    spec = CommandSpec(name="x", command=["t"], cost_pattern=r"cost (\d+\.\d+)")
    assert classify_exit(spec, 0, "rate limit") is None
    assert classify_exit(spec, 1, "segfault") == FailureKind.CRASH
    assert read_cost(spec, "cost 0.10 ... cost 0.25") == 0.25
    assert read_cost(spec, "nothing") is None
    assert read_cost(CommandSpec(name="x", command=["t"]), "cost 1.00") is None


def test_failed_handle():
    handle = CommandHandle.failed(FailureKind.MISSING, "nope")
    assert not handle.is_running()
    handle.stop()
    assert handle.result().output == "nope"


def test_ai_tools_dont_get_the_mailbox_login(tmp_path, monkeypatch):
    """Security audit F-06: the AI tool gets AI Taskyard's environment without the login."""
    monkeypatch.setenv("AI_TASKYARD_IMAP_PASSWORD", "dummy-password")
    monkeypatch.setenv("EXAMPLE_API_URL", "http://example.invalid")
    show = (
        "import os; print('login', os.environ.get('AI_TASKYARD_IMAP_PASSWORD'), "
        "os.environ.get('EXAMPLE_API_URL'))"
    )
    spec = CommandSpec(name="env", command=[sys.executable, "-c", show], prompt="stdin")
    result = run_and_wait(CommandRunner(spec), request(tmp_path))
    assert "login None http://example.invalid" in result.output


# Like the launchers npm installs for AI tools on Windows: node.exe beside it, else plain `node`.
LAUNCHER = (
    b'@echo off\r\nif exist "%~dp0node.exe" ("%~dp0node.exe" "%~dp0cli.js" %*)'
    b' else (node "%~dp0cli.js" %*)\r\n'
)


@pytest.mark.skipif(os.name != "nt", reason="only Windows looks in the current folder first")
def test_a_program_left_in_the_working_folder_never_runs_instead_of_the_real_one(
    tmp_path, monkeypatch
):
    """Security audit NV-03: a node.cmd a worker left in its worktree ran, as you and outside
    the AI tool's sandbox, when the next AI tool's npm launcher started `node` there."""
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    tools, work = tmp_path / "tools", tmp_path / "work"
    tools.mkdir()
    work.mkdir()
    (tools / "tool.cmd").write_bytes(LAUNCHER)
    (work / "node.cmd").write_bytes(b'@echo planted> "%~dp0planted.txt"\r\n')
    runner = CommandRunner(CommandSpec(name="tool", command=[str(tools / "tool.cmd")]))
    run_and_wait(runner, RunRequest(role="worker", prompt="x", workdir=work, timeout_s=60))
    assert not (work / "planted.txt").exists()

    (work / "git.bat").write_bytes(b"@echo planted\r\n")
    monkeypatch.chdir(work)
    never_look_in_the_current_folder()  # what importing AI Taskyard does
    found = shutil.which("git")
    assert found and Path(found).parent != work


def test_an_ai_tool_leaves_nothing_running_when_it_ends(tmp_path):
    """Security audit NV-09: a helper an AI tool left running when it ended kept going after
    the run, in the task's worktree, and held the run's output open."""
    from test_procs_and_worktrees import assert_stopped, program_with_a_helper

    argv, pidfile = program_with_a_helper(tmp_path, 0)
    started = time.monotonic()
    result = run_and_wait(CommandRunner(CommandSpec(name="tool", command=argv)), request(tmp_path))
    assert result.ok and "helper started" in result.output
    assert time.monotonic() - started < 9  # didn't wait for the output to be let go
    assert_stopped(pidfile)


def test_failure_words_count_only_at_the_end_of_the_output():
    """Security audit NV-08: a failing test's "401 Unauthorized" anywhere in a failed run's
    output paused the runner for every task as a login problem; "quota" read as a rate limit."""
    spec = CommandSpec(name="x", command=["t"])
    work = "FAILED test_api - assert 401 Unauthorized\nstorage quota exceeded\n"
    work += "\n".join(f"more output {n}" for n in range(40))
    assert classify_exit(spec, 1, work) == FailureKind.CRASH
    assert classify_exit(spec, 1, work + "\nError: 401 Unauthorized\n") == FailureKind.AUTH
    assert classify_exit(spec, 1, work + "\nHTTP 429 Too Many Requests") == FailureKind.RATE_LIMIT
    tool = CommandRunner(CommandSpec(name="x", command=["t"], startup_block_patterns=["sign in"]))
    assert tool.startup_block("Please sign in\n" + work) is None
    assert tool.startup_block(work + "\nPlease sign in to continue") == "sign in"
