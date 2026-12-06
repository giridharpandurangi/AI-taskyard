"""`ai-taskyard doctor`: check config, git, projects, runners and intake sources (SPEC.md 6.13).

Plain code, no AI. Each check reports ok, a warning, or a problem.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ai_taskyard.config import Config, ConfigError, load_config
from ai_taskyard.intake.email_imap import ADAPTER as EMAIL
from ai_taskyard.intake.email_imap import MailError, check_mailbox
from ai_taskyard.intake.folder import ADAPTER as FOLDER
from ai_taskyard.intake.read import READERS, missing_add_ons
from ai_taskyard.owner_only import others_can_change
from ai_taskyard.runners import RunnerSetup, load_runner_setup
from ai_taskyard.store import WORKSPACE_DIRS, PausedRunner, SourceHealth, Store, WorkspaceError
from ai_taskyard.worktrees import branch_exists, git_version, is_repo

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Finding:
    level: str
    message: str


@dataclass
class Section:
    title: str
    findings: list[Finding] = field(default_factory=list)

    def ok(self, message: str) -> None:
        self.findings.append(Finding(OK, message))

    def warn(self, message: str) -> None:
        self.findings.append(Finding(WARN, message))

    def fail(self, message: str) -> None:
        self.findings.append(Finding(FAIL, message))


def run_doctor(workspace: Path) -> list[Section]:
    sections: list[Section] = []

    ws = Section("Workspace")
    sections.append(ws)
    try:
        with Store.open(workspace) as store:
            paused = store.paused_runners()
            health = store.source_health()
    except WorkspaceError as exc:
        ws.fail(str(exc))
        return sections
    missing = [name for name in WORKSPACE_DIRS if not (workspace / name).is_dir()]
    if missing:
        ws.fail(f"missing folders: {', '.join(missing)} (run `ai-taskyard init` to add them)")
    else:
        ws.ok("state.db and folders are in place")
    _check_owner_only(ws, workspace)

    cfg = Section("Config")
    sections.append(cfg)
    try:
        config = load_config(workspace)
    except ConfigError as exc:
        cfg.fail(str(exc))
        return sections
    cfg.ok("config.toml read")

    sections.append(_check_git())
    sections.append(_check_projects(config))
    setup = load_runner_setup(config.raw)
    sections.append(_check_runners(setup, paused))
    sections.append(_check_roles(setup))
    sections.append(_check_intake(workspace, config, health))
    return sections


def _check_owner_only(section: Section, workspace: Path) -> None:
    """Other accounts on this computer that can change the config, inbox, state or facts
    could have commands run as you (security audit NV-12)."""
    try:
        parts, who = others_can_change(workspace)
    except OSError as exc:
        section.warn(f"couldn't check who else can change the workspace: {exc}")
        return
    if not parts:
        section.ok("only you can change its config, inbox, state and facts")
        return
    if os.name == "nt":
        how = "in the folder's Properties > Security, leave only you, SYSTEM and Administrators"
    else:
        how = f"chmod 700 {workspace}"
    section.warn(
        f"other accounts on this computer ({', '.join(who)}) can change {', '.join(parts)}, "
        f"so they could have AI Taskyard run commands as you. Make the workspace yours alone: "
        f"{how}"
    )


def _check_git() -> Section:
    section = Section("Git")
    version = git_version()
    if version is None:
        section.fail("git is not installed or not on PATH")
    else:
        section.ok(version)
    return section


def _check_projects(config: Config) -> Section:
    section = Section("Projects")
    if not config.projects:
        section.warn("no projects in config.toml: add one under [projects.NAME]")
    for project in config.projects.values():
        label = f"{project.name}:"
        if not project.path.is_dir():
            section.fail(f"{label} folder {project.path} doesn't exist")
            continue
        if not is_repo(project.path):
            section.fail(f"{label} {project.path} is not a git repository")
            continue
        branch = project.base_branch
        if not branch_exists(project.path, branch):
            section.fail(f"{label} base branch {branch!r} not found in {project.path}")
            continue
        section.ok(f"{label} git repository at {project.path}, base branch {branch!r}")
    return section


def _check_runners(setup: RunnerSetup, paused: Mapping[str, PausedRunner]) -> Section:
    section = Section("Runners")
    for problem in setup.problems:
        if not problem.startswith("[roles]"):
            section.fail(problem)
    if not setup.runners and not section.findings:
        section.fail("no runners in config.toml: add one under [runners.NAME]")
    used = set(setup.roles.values())
    for name, runner in setup.runners.items():
        result = runner.check()
        note = "" if name in used else " (not used by any role)"
        if name in paused:  # answering a version check doesn't show it's signed in again
            section.fail(
                f"{name}: paused since {paused[name].since[:16].replace('T', ' ')}: "
                f"{paused[name].reason}. Fix it, then `ai-taskyard retry` a task that uses it"
                f"{note}"
            )
            continue
        if result.ok:
            section.ok(f"{name}: {result.message}{note}")
        else:
            section.fail(f"{name}: {result.message}{note}")
    return section


def _check_roles(setup: RunnerSetup) -> Section:
    section = Section("Roles")
    for problem in setup.problems:
        if problem.startswith("[roles]"):
            section.fail(problem)
    for role, name in setup.roles.items():
        if name in setup.runners:
            section.ok(f"{role} -> {name}")

    worker, verifier = setup.roles.get("worker"), setup.roles.get("verifier")
    if worker in setup.runners and verifier in setup.runners:
        same = worker == verifier or (
            setup.runners[worker].identity() == setup.runners[verifier].identity()
        )
        if same:
            section.warn(
                "worker and verifier use the same model. The verifier should be a different "
                "model, ideally from another provider, so it checks the work independently."
            )
    fallback = setup.roles.get("worker_fallback")
    if (
        worker in setup.runners
        and fallback in setup.runners
        and setup.runners[worker].identity() == setup.runners[fallback].identity()
    ):
        section.warn("worker_fallback is the same model as worker, so switching won't help")
    return section


def _check_intake(workspace: Path, config: Config, health: dict[str, SourceHealth]) -> Section:
    section = Section("Intake")
    trust = "trusted" if config.cli_trusted else "needs your approval"
    section.ok(f"command line: on, {trust}")

    if not config.folder.enabled:
        section.ok("inbox folder: switched off")
    else:
        inbox = workspace / "inbox"
        trust = "trusted" if config.folder.trusted else "needs your approval"
        if _writable(inbox):
            section.ok(f"inbox folder: {inbox}, {trust}")
        else:
            section.fail(f"inbox folder: can't write to {inbox}")
        _source_health(section, "inbox folder", health.get(FOLDER))

    missing = missing_add_ons()
    readable = [kind for kind in sorted(READERS) if kind not in missing]
    section.ok(f"files read: {', '.join(readable)}")
    for kind, how in missing.items():
        section.warn(f"{kind} files can't be read until you add the add-on: {how}")

    _check_email(section, config, health)
    return section


def _check_email(section: Section, config: Config, health: dict[str, SourceHealth]) -> None:
    email = config.email
    if not email.enabled:
        section.ok("email: switched off")
        return
    try:
        found = check_mailbox(email)
    except MailError as exc:
        section.fail(f"email: {exc}")
    else:
        trust = "trusted" if email.trusted else "needs your approval"
        senders = ", ".join(email.allow_senders)
        section.ok(f"email: {found}; {trust}; taken only from {senders}")
    if email.trusted:
        section.warn(
            "email is trusted, so its tasks don't wait for your approval, though anyone can fake "
            "a From address. Emails whose sender the mail server didn't confirm still wait."
        )
    _source_health(section, "email", health.get(EMAIL))


def _source_health(section: Section, label: str, health: SourceHealth | None) -> None:
    """A source that failed its last checks needs you (SPEC.md 6.1)."""
    if health is None or health.healthy:
        return
    since = health.unhealthy_since[:16].replace("T", " ")
    section.warn(
        f"{label}: unhealthy since {since}, {health.failed_in_row} failed checks in a row; "
        f"last error: {health.last_error}"
    )


def _writable(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    try:
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


def count(sections: list[Section], level: str) -> int:
    return sum(1 for s in sections for f in s.findings if f.level == level)
