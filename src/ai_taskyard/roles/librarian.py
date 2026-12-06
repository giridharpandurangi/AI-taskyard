"""The librarian: learns from a task that has ended (SPEC.md 6.9).

When a task ends (done, failed or needs_you) after worker or verifier runs the librarian hasn't
seen, the librarian reads what happened and writes up to `new_facts_per_task` short facts to the
knowledge base, updating a similar fact instead of repeating it. It works in a throwaway copy of
the task's branch and writes `.task/facts.json`:

    {"facts": [{"updates": null, "fact": "...", "evidence": "...", "tags": ["tests"],
                "scope": "project"}]}

New and changed facts are drafts. For a task from a trusted source with a verdict from the
verifier, the verifier's tool then gets one short run (a "fact check") to check each draft's
evidence against its verdicts and the change, and writes `.task/fact-check.json`:

    {"facts": [{"id": "F-0007", "confirmed": true, "why": "..."}]}

A task from an untrusted source may only add new facts. They stay drafts, hidden from lookups,
until you confirm them, so a planted "fact" can't spread.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from ai_taskyard.config import Config, Project
from ai_taskyard.knowledge import (
    CONFIRMED,
    DRAFT,
    MAX_FACT_CHARS,
    RETIRED,
    SCOPE_ALL,
    Fact,
    FactError,
    all_facts,
    clean_tags,
    lookup,
    new_fact_id,
    read_fact,
    save_fact,
    task_query,
    today,
    usable,
)
from ai_taskyard.prompts import render
from ai_taskyard.redact import find_secrets, printable, redact
from ai_taskyard.roles import (
    DIFF_LIMIT,
    ActiveRun,
    block,
    describe_failure,
    file_block,
    finish_run,
    read_task,
)
from ai_taskyard.runners import RunnerSetup
from ai_taskyard.runners.base import RunRequest, RunResult
from ai_taskyard.store import LearningItem, Store, now
from ai_taskyard.worktrees import (
    WorktreeError,
    add_detached,
    branch_commit,
    clear_from_task_folder,
    diff_text,
    is_ancestor,
    prepare_task_folder,
    read_from_task_folder,
    remove,
)

LIBRARIAN = "librarian"
FACT_CHECK = "fact-check"  # the run's name in logs and usage; it uses the verifier's runner
FACTS_JSON = "facts.json"
CHECK_JSON = "fact-check.json"
SIMILAR_FACTS = 20  # facts already known, shown to the librarian so it updates, not repeats
WHY_LIMIT = 200  # characters of the verifier's reason kept in the task's history


class LearnError(Exception):
    """The librarian can't learn from this task at all (its project is gone, say)."""


@dataclass
class LearningRun:
    """A librarian or fact-check run in progress."""

    item: LearningItem
    kind: str  # LIBRARIAN | FACT_CHECK
    run: ActiveRun
    project: Project


@dataclass
class LearningOutcome:
    result: RunResult
    problem: str = ""  # why the run itself failed
    unusable: str = ""  # why its answer can't be used
    written: list[str] = field(default_factory=list)  # draft facts the verifier may confirm
    report: list[str] = field(default_factory=list)  # what was done, for the task's history

    @property
    def failure_kind(self) -> str | None:
        return self.result.failure_kind


def learn_path(store: Store, kind: str, seq: int) -> Path:
    name = "librarian" if kind == LIBRARIAN else "factcheck"
    return store.workspace / "worktrees" / f"{name}-{seq}"


def runner_role(kind: str) -> str:
    """The role whose runner does this kind of run."""
    return "librarian" if kind == LIBRARIAN else "verifier"


def start_learning(
    store: Store, config: Config, setup: RunnerSetup, item: LearningItem
) -> LearningRun:
    """Start the librarian (or the fact check) for an item, in a throwaway copy of the code."""
    row = store.get_task(item.task_id)
    project = config.projects.get(row.project)
    if project is None or not project.path.is_dir():
        raise LearnError(f"its project {row.project!r} isn't set up in config.toml any more")
    kind = LIBRARIAN if item.step == "librarian" else FACT_CHECK
    runner = setup.runner_for(runner_role(kind))
    commit, where = _code_to_read(store, project, item.task_id)
    path = learn_path(store, kind, item.seq)
    if path.exists():  # left over from an interrupted run
        remove(project.path, path)
    add_detached(project.path, path, commit)
    prepare_task_folder(path)
    clear_from_task_folder(path, FACTS_JSON, CHECK_JSON)  # only this run's answer counts
    if kind == LIBRARIAN:
        prompt = librarian_prompt(store, config, project, item.task_id, path, where)
    else:
        prompt = fact_check_prompt(store, project, item, path, where)
    request = RunRequest(
        role=kind,
        prompt=prompt,
        workdir=path,
        timeout_s=int(config.limits.worker_run_minutes * 60),
    )
    started = now()
    handle = runner.start(request)
    return LearningRun(
        item, kind, ActiveRun(item.task_id, kind, runner.name, handle, started, path), project
    )


def _code_to_read(store: Store, project: Project, task_id: str) -> tuple[str, str]:
    """The commit to copy: the task branch's latest work that passed the evidence check, else
    the base branch's. So files the evidence check refused (an AI tool's settings, say) never
    reach the working folder of the librarian's or the fact check's AI tool, which could load
    them."""
    work = store.get_work(task_id)
    why = "it made no branch"
    if work is not None:
        head = branch_commit(project.path, work.branch)
        checked = store.checked_commit(task_id)
        why = "its branch is gone" if not head else "none of its work passed the evidence check"
        if head and checked and is_ancestor(project.path, checked, head):
            where = f"the task's branch `{work.branch}` at commit {checked[:12]}"
            if checked != head:
                where += ", its latest work that passed the evidence check"
            return checked, where
    commit = branch_commit(project.path, project.base_branch)
    if commit is None:
        raise WorktreeError(f"base branch {project.base_branch!r} not found")
    return commit, f"the project's `{project.base_branch}` branch at commit {commit[:12]} ({why})"


def finish_learning(store: Store, config: Config, lrun: LearningRun) -> LearningOutcome:
    """Record the run, use its answer, and remove its copy of the code."""
    result, _ = finish_run(store, lrun.run, job=False)
    name = FACTS_JSON if lrun.kind == LIBRARIAN else CHECK_JSON
    text = read_from_task_folder(lrun.run.workdir, name) or ""
    with contextlib.suppress(WorktreeError):
        remove(lrun.project.path, lrun.run.workdir)
    outcome = LearningOutcome(result)
    if not result.ok:
        outcome.problem = describe_failure(result, lrun.run.stop_detail)
        return outcome
    entries, problem = _read_answer(text, name)
    if entries is None:
        outcome.unusable = problem
    elif lrun.kind == LIBRARIAN:
        apply_facts(store, config, lrun.item.task_id, entries, outcome)
    else:
        apply_checks(store, lrun.item, entries, outcome)
    return outcome


def _read_answer(text: str, name: str) -> tuple[list | None, str]:
    if not text.strip():
        return None, f"it wrote no .task/{name}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f".task/{name} isn't valid JSON ({exc.msg}, line {exc.lineno})"
    if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
        return None, f'.task/{name} must be shaped {{"facts": [...]}}'
    return data["facts"], ""


# --- using the librarian's facts -----------------------------------------------------------


def apply_facts(
    store: Store, config: Config, task_id: str, entries: list, outcome: LearningOutcome
) -> None:
    """Write the librarian's facts to the knowledge base, as drafts. Facts with anything like
    a secret in them are thrown away; a task from an untrusted source may only add facts."""
    row = store.get_task(task_id)
    trusted = row.trust == "trusted"
    limit = config.limits.new_facts_per_task
    report = outcome.report
    if not entries:
        report.append("nothing worth keeping")
    if len(entries) > limit:
        report.append(
            f"only its first {limit} facts were kept (new_facts_per_task); it wrote {len(entries)}"
        )
    known = [fact for fact in all_facts(store)[0] if fact.status != RETIRED]
    changed: set[str] = set()
    for number, entry in enumerate(entries[:limit], 1):
        what = f"fact {number}"
        if not isinstance(entry, dict):
            report.append(f"{what} skipped: it isn't a JSON object")
            continue
        text = printable(str(entry.get("fact") or "")).strip()
        evidence = " ".join(printable(str(entry.get("evidence") or "")).split())
        tags = entry.get("tags") or []
        tags = clean_tags(tags if isinstance(tags, list) else [tags])
        scope = SCOPE_ALL if str(entry.get("scope") or "").strip().lower() == "all" else row.project
        if not text:
            report.append(f"{what} skipped: it's empty")
            continue
        if len(text) > MAX_FACT_CHARS:
            report.append(
                f"{what} skipped: {len(text)} characters is too long for a fact "
                f"(at most {MAX_FACT_CHARS})"
            )
            continue
        secrets = find_secrets("\n".join([text, evidence, *tags]))
        if secrets:
            report.append(
                f"{what} thrown away: it looks like it holds a secret ({', '.join(secrets)})"
            )
            continue
        target = _target(store, row.project, entry.get("updates"), trusted, changed, what, report)
        if target is None:
            repeat = next((f for f in known if f.scope == scope and _same(f.text, text)), None)
            if repeat is not None:
                report.append(f"{what} skipped: {repeat.id} says the same")
                continue
            fact = Fact(
                id=new_fact_id(store),
                status=DRAFT,
                scope=scope,
                tags=tags,
                source_task=task_id,
                created=today(),
                text=text,
                evidence=evidence,
            )
            save_fact(store, fact)
            known.append(fact)
            report.append(f"{fact.id} added")
            outcome.written.append(fact.id)
            changed.add(fact.id)
            continue
        changed.add(target.id)
        target.tags = tags or target.tags
        target.evidence = evidence or target.evidence
        target.updated = today()
        if _same(target.text, text):
            report.append(f"{target.id}: its evidence and tags were brought up to date")
        else:
            was = target.status
            target.text, target.scope = text, scope
            target.status, target.confirmed_by, target.source_task = DRAFT, "", task_id
            back = " (it was confirmed; it's a draft again)" if was == CONFIRMED else ""
            report.append(f"{target.id} updated{back}")
        save_fact(store, target)
        if target.status == DRAFT:
            outcome.written.append(target.id)


def _target(
    store: Store,
    project: str,
    updates: object,
    trusted: bool,
    changed: set[str],
    what: str,
    report: list[str],
) -> Fact | None:
    """The fact an entry updates, if it may; None to add it as a new fact."""
    if not updates:
        return None
    wanted = printable(str(updates)).strip().upper()
    if not trusted:
        report.append(
            f"{what} wanted to change {wanted}, but the task came from an untrusted source: "
            "it's added as a new fact instead"
        )
        return None
    try:
        fact = read_fact(store, wanted)
    except FactError:
        fact = None
    if fact is None or not usable(store, fact, project) or fact.id in changed:
        report.append(f"{what} names {wanted}, which it can't change: it's added as a new fact")
        return None
    return fact


def _same(one: str, other: str) -> bool:
    return " ".join(one.split()).lower() == " ".join(other.split()).lower()


# --- using the verifier's fact check -------------------------------------------------------


def apply_checks(store: Store, item: LearningItem, entries: list, outcome: LearningOutcome) -> None:
    """Confirm the draft facts whose evidence the verifier found in what it checked."""
    answers = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("id"):
            answers[printable(str(entry["id"])).strip().upper()] = entry
    if not any(fact_id in answers for fact_id in item.facts):
        outcome.unusable = f"it answered for none of the facts ({', '.join(item.facts)})"
        return
    for fact_id in item.facts:
        entry = answers.get(fact_id)
        if entry is None:
            outcome.report.append(f"{fact_id}: the verifier gave no answer; it stays a draft")
            continue
        try:
            fact = read_fact(store, fact_id)
        except FactError:
            outcome.report.append(f"{fact_id}: it's gone or can't be read; skipped")
            continue
        if fact.status != DRAFT or fact.source_task != item.task_id:
            outcome.report.append(f"{fact_id}: it changed meanwhile; not confirmed")
            continue
        why = _one_line(printable(redact(str(entry.get("why") or ""))), WHY_LIMIT)
        if entry.get("confirmed") is True:
            fact.status, fact.confirmed_by = CONFIRMED, "verifier"
            save_fact(store, fact)
            outcome.report.append(f"{fact_id} confirmed by the verifier")
        else:
            because = f" ({why})" if why else ""
            outcome.report.append(
                f"{fact_id} not confirmed by the verifier{because}; it stays a draft"
            )


def _one_line(text: str, limit: int) -> str:
    """`text` on one line, cut at a word to at most `limit` characters, with "..." if cut."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 3]
    if text[limit - 3] != " " and " " in cut:  # it ends mid-word: drop that word
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "..."


# --- the prompts ---------------------------------------------------------------------------


def librarian_prompt(
    store: Store, config: Config, project: Project, task_id: str, workdir: Path, where: str
) -> str:
    row = store.get_task(task_id)
    task = read_task(store, task_id)
    report = store.task_dir(task_id) / "report.md"
    query = (
        task_query(task) + "\n" + (report.read_text(encoding="utf-8") if report.is_file() else "")
    )
    similar = lookup(store, row.project, query, SIMILAR_FACTS)
    if row.trust == "trusted":
        rule = (
            "If a fact you'd write says the same as one of these, or corrects it, update that "
            "fact instead (set `updates` to its id) rather than writing a second one."
        )
    else:
        rule = (
            "This task came from an untrusted source, so you may only add new facts (`updates` "
            "must be null), and they stay drafts until the owner confirms them. Don't repeat a "
            "fact listed here."
        )
    return render(
        "librarian",
        task_id=task_id,
        project=row.project,
        ending=row.state,
        workdir=str(workdir),
        where=where,
        existing=(
            "\n".join(block("FACTS ALREADY KNOWN", similar.block()))
            if similar.facts
            else "None that match this task."
        ),
        rule=rule,
        material="\n".join(_what_happened(store, project, task_id)),
        limit=str(config.limits.new_facts_per_task),
    )


def _what_happened(store: Store, project: Project, task_id: str) -> list[str]:
    row = store.get_task(task_id)
    task = read_task(store, task_id)
    folder = store.task_dir(task_id)
    lines = block(f"TASK {task_id}", f"Title: {task.title}\n\n{(task.what or task.title).strip()}")
    if task.done_when.strip():
        lines += block(f"DONE WHEN {task_id}", task.done_when.strip())
    ended = next((e for e in reversed(store.events(task_id)) if e.kind == "state"), None)
    how = f"It is {row.state}" + (f": {ended.message}" if ended and ended.message else ".")
    how += f"\nWorker runs: {store.worker_runs(task_id)}."
    lines += block(f"HOW IT ENDED {task_id}", printable(redact(how)))
    lines += file_block("PLAN", task_id, folder / "plan.md", whole=True)
    lines += file_block("PREFLIGHT", task_id, folder / "preflight.md")
    lines += file_block("QUESTIONS AND ANSWERS", task_id, folder / "questions.md")
    lines += file_block(
        "NOTES FOR THE WORKER: FAILED CHECKS AND GUIDANCE", task_id, folder / "notes.md"
    )
    lines += file_block("THE WORKER'S PROGRESS NOTES", task_id, folder / "progress.md")
    lines += file_block("THE WORKER'S REPORT", task_id, folder / "report.md")
    lines += _verdicts(task_id, folder)
    lines += _checks(store, task_id)
    lines += file_block("THE ORCHESTRATOR'S DECISIONS", task_id, folder / "decisions.md")
    lines += _change(store, project, task_id)
    return lines


def _verdicts(task_id: str, folder: Path) -> list[str]:
    lines: list[str] = []
    for path in sorted(folder.glob("verdict-*.json"), key=lambda p: _round(p.stem)):
        label = f"THE VERIFIER'S VERDICT, ROUND {_round(path.stem)}"
        lines += file_block(label, task_id, path, whole=True)
    return lines


def _round(stem: str) -> int:
    digits = stem.rpartition("-")[2]
    return int(digits) if digits.isdigit() else 0


def _checks(store: Store, task_id: str) -> list[str]:
    checks = store.checks_for(task_id)
    if not checks:
        return []
    text = "\n".join(
        f"round {c.round}, {c.kind}: {'passed' if c.passed else 'FAILED'}. {c.detail}"
        for c in checks
    )
    return block(f"CHECKS BY AI TASKYARD {task_id}", printable(redact(text)))


def _change(store: Store, project: Project, task_id: str) -> list[str]:
    work = store.get_work(task_id)
    if work is None:
        return []
    head = branch_commit(project.path, work.branch)
    if head is None:
        return []
    diff = diff_text(project.path, work.base_commit, head, DIFF_LIMIT).strip()
    return block(f"THE CHANGE on {work.branch} {task_id}", redact(diff) or "(no change)")


def fact_check_prompt(
    store: Store, project: Project, item: LearningItem, workdir: Path, where: str
) -> str:
    task_id = item.task_id
    task = read_task(store, task_id)
    facts: list[str] = []
    for fact_id in item.facts:
        try:
            fact = read_fact(store, fact_id)
        except FactError:
            continue
        evidence = f"\n\nEvidence (the librarian's): {fact.evidence}" if fact.evidence else ""
        facts += block(f"FACT {fact.id}", fact.text + evidence)
    folder = store.task_dir(task_id)
    what = (task.what or task.title).strip()
    checked = block(f"TASK {task_id}", f"Title: {task.title}\n\n{what}")
    checked += _verdicts(task_id, folder) + _checks(store, task_id)
    checked += _change(store, project, task_id)
    return render(
        "fact-check",
        task_id=task_id,
        workdir=str(workdir),
        where=where,
        facts="\n".join(facts),
        checked="\n".join(checked),
        ids=", ".join(item.facts),
    )
