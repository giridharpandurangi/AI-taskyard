"""Checks done in plain code (SPEC.md 6.3 and 6.8): the plan check, the evidence check,
reading the verifier's verdict, tests by code, and the close check.

The plan check runs before every worker start. It confirms `plan.md` has a goal, at least one
"done when" item and steps, and that it kept every "done when" item from the task: the
orchestrator may add criteria but never remove yours (SPEC.md 6.4). A high-risk plan also needs
its risks section (SPEC.md 6.2), and child tasks must be listed in full and within the limit.

The plan's sections, as the orchestrator writes them:

    ## Goal          the task restated
    ## Risk          low | normal | high
    ## Done when     - one item per acceptance criterion
    ## Steps         1. one item per step
    ## Facts         relevant knowledge-base facts (optional)
    ## Risks         what could go wrong (needed for a high-risk task)
    ## Child tasks   (optional) one `### Title` each, a description, then "Done when:" items
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase as fnmatch
from pathlib import Path, PurePosixPath

from ai_taskyard.baseline import ERROR, FAILED, PASSED, TIMEOUT, UNKNOWN_FAILURES, summarize
from ai_taskyard.config import Project
from ai_taskyard.models import Task, split_front_matter, split_sections
from ai_taskyard.procs import MAX_KEPT_OUTPUT, ShellOutcome, run_shell
from ai_taskyard.redact import find_secrets
from ai_taskyard.risk import HIGH, LEVELS
from ai_taskyard.store import Baseline, Store
from ai_taskyard.worktrees import (
    TASK_FOLDER,
    DiffTooBig,
    WorktreeError,
    added_by_commit,
    added_lines,
    changed_files,
    commit_count,
    linked_paths,
    temporary_worktree,
)

# Heading names accepted for each required section (lower case).
GOAL_HEADINGS = ("goal",)
DONE_WHEN_HEADINGS = ("done when", "acceptance criteria")
STEPS_HEADINGS = ("steps",)
RISK_HEADINGS = ("risk", "risk level")
RISKS_HEADINGS = ("risks",)
CHILD_HEADINGS = ("child tasks",)

# How a plan may treat child tasks (`check_plan`'s `children`).
SPLIT_ALLOWED = "allowed"  # it may list some
SPLIT_IS_CHILD = "child"  # the task is itself a child task: it can't be split again
SPLIT_DONE = "done"  # the task was already split; the section is the record of that

# A list item: its text starts with the first character that isn't a space, so a line of
# spaces after a bullet is read once, not tried every way it could be split.
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(\S.*)$")


@dataclass
class ChildSpec:
    """A child task, as the plan lists it."""

    title: str
    what: str
    done_when: list[str]


@dataclass
class Plan:
    goal: str
    done_when: list[str]
    steps: list[str]
    sections: dict[str, str] = field(default_factory=dict)
    risk: str | None = None  # the level the plan gives, if it's a valid one
    risk_text: str = ""  # what the plan's Risk section says
    risks: str = ""  # what could go wrong
    children: list[ChildSpec] = field(default_factory=list)
    children_text: str = ""  # the Child tasks section as written


@dataclass
class PlanCheck:
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def parse_plan(text: str) -> Plan:
    _, body = split_front_matter(text)
    sections = split_sections(body)
    risk_text = _section(sections, RISK_HEADINGS)
    words = risk_text.replace("*", " ").replace("`", " ").split()
    first = words[0].strip(".,:;").lower() if words else ""
    children_text = _section(sections, CHILD_HEADINGS)
    return Plan(
        goal=_section(sections, GOAL_HEADINGS),
        done_when=list_items(_section(sections, DONE_WHEN_HEADINGS)),
        steps=list_items(_section(sections, STEPS_HEADINGS)),
        sections=sections,
        risk=first if first in LEVELS else None,
        risk_text=risk_text,
        risks=_section(sections, RISKS_HEADINGS),
        children=parse_children(children_text),
        children_text=children_text,
    )


_DONE_WHEN_LINE = re.compile(r"^[\s*_#]*(done when|acceptance criteria)[\s*_:]*$", re.IGNORECASE)
_NUMBERING = re.compile(r"^(?:\d+[.):]|[-*])\s*")


def parse_children(text: str) -> list[ChildSpec]:
    """The child tasks in a plan's Child tasks section: a `### Title` each, then a description,
    then a "Done when:" line and its list."""
    children: list[ChildSpec] = []
    blocks = re.split(r"^###[ \t]*", text, flags=re.MULTILINE)
    for block in blocks[1:]:
        heading, _, body = block.partition("\n")
        title = _NUMBERING.sub("", heading.strip().strip("#").strip()).strip()
        what_lines: list[str] = []
        done_lines: list[str] = []
        target = what_lines
        for line in body.splitlines():
            if target is what_lines and _DONE_WHEN_LINE.match(line):
                target = done_lines
                continue
            target.append(line)
        children.append(
            ChildSpec(title, "\n".join(what_lines).strip(), list_items("\n".join(done_lines)))
        )
    return children


def set_plan_risk(text: str, level: str) -> str:
    """The plan with its Risk section saying `level`, added after the goal if it has none.
    Front matter, which a plan doesn't use, is left out: only the sections the plan check reads
    are looked at, so a "## Risk" line hidden in front matter can't take others with it."""
    _, body = split_front_matter(text)
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("## ") and line[3:].strip().lower() in RISK_HEADINGS:
            end = index + 1
            while end < len(lines) and not lines[end].startswith("## "):
                end += 1
            lines[index + 1 : end] = [level, ""]
            return "\n".join(lines).rstrip() + "\n"
    for index, line in enumerate(lines):
        if line.startswith("## ") and line[3:].strip().lower() in DONE_WHEN_HEADINGS:
            lines[index:index] = ["## Risk", level, ""]
            return "\n".join(lines).rstrip() + "\n"
    return body.rstrip() + f"\n\n## Risk\n{level}\n"


def check_plan(
    text: str,
    task: Task,
    *,
    risk: str | None = None,
    max_children: int = 3,
    children: str = SPLIT_ALLOWED,
) -> PlanCheck:
    """What, if anything, is missing from a plan. An empty list of problems means it's complete.

    `risk` is the task's level, if known: a high-risk plan needs a risks section. `children`
    says whether the plan may split the task into child tasks (SPLIT_ALLOWED, SPLIT_IS_CHILD
    or SPLIT_DONE).
    """
    result = PlanCheck()
    if not text.strip():
        result.problems.append("plan.md is empty")
        return result
    plan = parse_plan(text)
    if not plan.goal:
        result.problems.append("it has no goal (a `## Goal` section)")
    if not plan.done_when:
        result.problems.append(
            "it has no acceptance criteria (a `## Done when` section with at least one `- item`)"
        )
    if not plan.steps:
        result.problems.append("it has no steps (a `## Steps` section with at least one item)")
    kept = [_normal(item) for item in plan.done_when]
    for item in task_criteria(task):
        if not any(_normal(item) in plan_item for plan_item in kept):
            result.problems.append(f"it leaves out your 'done when' item: {item}")
    if plan.risk_text and plan.risk is None:
        result.problems.append(
            f"its Risk section must start with low, normal or high (it says: "
            f"{plan.risk_text.splitlines()[0][:60]})"
        )
    if risk == HIGH and not plan.risks:
        result.problems.append(
            "it's high risk, so it needs a `## Risks` section saying what could go wrong"
        )
    if plan.children_text and children != SPLIT_DONE:
        result.problems.extend(_child_problems(plan, max_children, children))
    return result


def _child_problems(plan: Plan, max_children: int, children: str) -> list[str]:
    if children == SPLIT_IS_CHILD:
        return ["it lists child tasks, but this task is itself a child task and can't be split"]
    count = len(plan.children)
    if count < 2:
        return [
            "its Child tasks section needs 2 or more child tasks, each a `### Title`, a "
            'description, then a "Done when:" list (or leave the section out)'
        ]
    problems = []
    if count > max_children:
        problems.append(
            f"it lists {count} child tasks; the most is {max_children} (max_child_tasks)"
        )
    for number, child in enumerate(plan.children, 1):
        name = f"child task {number}" + (f" ({child.title})" if child.title else "")
        if not child.title:
            problems.append(f"{name} has no title")
        if not child.what:
            problems.append(f"{name} has no description")
        if not child.done_when:
            problems.append(f'{name} has no "Done when:" items')
    return problems


def task_criteria(task: Task) -> list[str]:
    """The task's own "done when" items: its list items, or its paragraphs if it has no list."""
    items = list_items(task.done_when)
    if items:
        return items
    paragraphs = re.split(r"\n\s*\n", task.done_when.strip())
    return [" ".join(p.split()) for p in paragraphs if p.strip()]


def criteria_to_judge(plan: Plan, task: Task) -> list[str]:
    """What the verifier judges: the plan's "done when" items, then each of yours word for word
    that the plan doesn't have as it is. So yours are judged however the plan words them (a
    plan item like "Waived: <your item>" can't stand in for it)."""
    criteria = list(plan.done_when)
    have = {_normal(item) for item in criteria}
    for item in task_criteria(task):
        if _normal(item) not in have:
            criteria.append(item)
            have.add(_normal(item))
    return criteria


def list_items(text: str) -> list[str]:
    """The items of the Markdown lists in `text`. Wrapped lines join their item."""
    items: list[str] = []
    in_item = False
    for line in text.splitlines():
        match = _ITEM.match(line)
        if match:
            items.append(match.group(1).rstrip())
            in_item = True
        elif not line.strip() or line.lstrip().startswith("#"):
            in_item = False
        elif in_item:
            items[-1] += " " + line.strip()
    return [item.strip() for item in items if item.strip()]


def _section(sections: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        if sections.get(name):
            return sections[name]
    return ""


_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")


def _normal(text: str) -> str:
    """Compare criteria loosely: case, spacing, backticks, a list marker in front and end
    punctuation don't matter."""
    text = _MARKER.sub("", text)
    return " ".join(text.replace("`", "").casefold().split()).rstrip(".;:,!")


# --- evidence check (SPEC.md 6.8, step 1) ----------------------------------------------------


@dataclass
class EvidenceCheck:
    problems: list[str] = field(default_factory=list)  # anything here fails the check
    high_risk_paths: list[str] = field(default_factory=list)  # changed files that raise the risk

    @property
    def ok(self) -> bool:
        return not self.problems


def evidence_check(project: Project, base: str, head: str, report: str) -> EvidenceCheck:
    """Cheap checks on the worker's result, before a verifier run is spent on it."""
    result = EvidenceCheck()
    if not report.strip():
        result.problems.append("the worker didn't write a report (.task/report.md)")
    if commit_count(project.path, base, head) == 0:
        result.problems.append("there are no commits on the task branch")
        return result
    changed = changed_files(project.path, base, head)
    if not changed:
        result.problems.append("the commits on the task branch change nothing")
    links = linked_paths(project.path, base, head)
    for path in changed:
        link = path in links
        rule = next((r for r in project.forbidden_paths if path_matches(path, r, link)), None)
        if rule:
            result.problems.append(f"it changes {path}, which is off limits ({rule!r})")
        elif path_matches(path, "/" + TASK_FOLDER):
            result.problems.append(
                f"it changes {path}: {TASK_FOLDER}/ is AI Taskyard's own folder, never part of "
                "a change"
            )
    result.problems += _secrets_added(project, base, head)
    result.high_risk_paths = [
        path
        for path in changed
        if any(path_matches(path, r, path in links) for r in project.high_risk_paths)
    ]
    return result


def _secrets_added(project: Project, base: str, head: str) -> list[str]:
    """Anything that looks like a secret in what the branch adds, then in what each of its
    commits adds: one taken out again by a later commit is still in the branch's history, and
    a merge that keeps history would publish it."""
    problems: list[str] = []
    found: set[tuple[str, str]] = set()
    try:
        for added in added_lines(project.path, base, head):
            kinds = find_secrets(added.text)
            if kinds:
                found.add((added.path, kinds[0]))
                problems.append(
                    f"{added.path} line {added.line} looks like it contains a secret ({kinds[0]})"
                )
        for added in added_by_commit(project.path, base, head):
            kinds = find_secrets(added.text)
            if kinds and (added.path, kinds[0]) not in found:
                found.add((added.path, kinds[0]))
                problems.append(
                    f"commit {added.commit[:12]} adds what looks like a secret ({kinds[0]}) to "
                    f"{added.path}; a later commit takes it out, but it stays in the branch's "
                    "history. Make the branch again without it, from the commit it started at"
                )
    except DiffTooBig as exc:
        problems.append(str(exc))
    return problems


def path_matches(path: str, rule: str, link: bool = False) -> bool:
    """Does a changed file match a `forbidden_paths` or `high_risk_paths` entry?

    Like .gitignore: "secrets/" is a folder of that name anywhere in the project, ".env" a file
    or folder of that name anywhere, and a rule that starts with a slash or has one in the middle
    ("/Makefile", "deploy/*.yml") is matched from the project root. A match on a folder covers
    everything in it. `*` may match across folders, so a rule errs on the side of matching.
    Letter case doesn't matter: on macOS and Windows `.Gemini/` and `.gemini/` are one folder.
    A `link` (a symbolic link or submodule) opens as a folder, so a folder rule covers its name.
    """
    rule = rule.strip().replace("\\", "/").removeprefix("./").casefold()
    body = rule.strip("/")
    if not body:
        return False
    parts = PurePosixPath(path.casefold()).parts
    # What the rule may name: the folders the file is in, and the file itself unless the rule
    # ends in a slash (a folder only).
    names = parts[:-1] if rule.endswith("/") and not link else parts
    if rule.startswith("/") or "/" in body:  # anchored at the project root
        prefixes = ["/".join(parts[: i + 1]) for i in range(len(names))]
        return any(fnmatch(prefix, body) for prefix in prefixes)
    return any(fnmatch(name, body) for name in names)


# --- the verifier's verdict (SPEC.md 6.8, step 2) --------------------------------------------


@dataclass
class Verdict:
    passed: bool
    criteria: list[dict]
    checks: list[dict]
    notes: str
    failed: list[str]  # the criteria not met, for the record and for the worker


def read_verdict(text: str, criteria: list[str]) -> tuple[Verdict | None, str]:
    """Read verdict.json. Returns (verdict, "") or (None, what's wrong with it)."""
    if not text.strip():
        return None, "the verifier didn't write .task/verdict.json"
    try:
        data = json.loads(_strip_code_fence(text))
    except json.JSONDecodeError as exc:
        return None, f"verdict.json isn't valid JSON ({exc})"
    if not isinstance(data, dict) or data.get("result") not in ("pass", "fail"):
        return None, 'verdict.json needs "result": "pass" or "fail"'
    items = data.get("criteria")
    if not isinstance(items, list) or not all(_is_criterion(item) for item in items):
        return None, 'verdict.json needs "criteria": a list of {"text", "met", "evidence"}'
    checks = data.get("checks", [])
    if not isinstance(checks, list):
        return None, 'verdict.json "checks" must be a list'
    judged = {_normal(item["text"]) for item in items}  # each criterion as it is, not inside
    missing = [c for c in criteria if _normal(c) not in judged]  # a longer item
    if missing:
        return None, f"the verdict doesn't cover every criterion (missing: {missing[0]})"
    failed = [item["text"] for item in items if item["met"] is not True]
    notes = data.get("notes", "")
    passed = data["result"] == "pass" and not failed
    return Verdict(
        passed, items, checks, notes if isinstance(notes, str) else str(notes), failed
    ), ""


def _is_criterion(item: object) -> bool:
    return (
        isinstance(item, dict)
        and isinstance(item.get("text"), str)
        and isinstance(item.get("met"), bool)
    )


def _strip_code_fence(text: str) -> str:
    """Some tools wrap JSON in ```json ... ```; accept that."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = stripped.rsplit("```", 1)[0]
    return stripped


# --- tests by code (SPEC.md 6.8, step 3) -----------------------------------------------------


@dataclass
class TestsByCode:
    passed: bool
    detail: str
    new_failures: list[str] = field(default_factory=list)


def judge_tests(project: Project, outcome: ShellOutcome, baseline: Baseline | None) -> TestsByCode:
    """Did the change make any test fail that wasn't already failing in the baseline?"""
    now_run = summarize(project, "", outcome)
    took = f"{outcome.duration_s:.0f}s"
    if now_run.status == PASSED:
        return TestsByCode(True, f"all tests passed ({took})")
    if now_run.status == TIMEOUT:
        return TestsByCode(False, f"the tests didn't finish in {project.test_timeout_minutes} min")
    if now_run.status == ERROR:
        return TestsByCode(False, f"the test command couldn't start: {outcome.start_error}")
    if now_run.status == UNKNOWN_FAILURES:
        return TestsByCode(
            False,
            f"the tests failed (exit code {outcome.exit_code}) and the failing tests couldn't "
            "be told apart from ones that failed before; set failed_test_patterns if your test "
            "tool isn't a common one",
        )
    if outcome.cut:  # a failure printed early may be in the part that's gone
        return TestsByCode(
            False,
            f"the tests failed (exit code {outcome.exit_code}) and printed more than "
            f"{MAX_KEPT_OUTPUT:,} characters, so not every failing test could be read; make "
            "the test command print less (fewer passing tests listed, less logging)",
            now_run.failing,
        )
    known = set(baseline.failing) if baseline and baseline.status == FAILED else set()
    if baseline is None or baseline.status not in (PASSED, FAILED):
        return TestsByCode(
            False,
            f"{len(now_run.failing)} test(s) fail and there is no usable baseline to compare "
            "with, so they may be new",
            now_run.failing,
        )
    new = [name for name in now_run.failing if name not in known]
    if new:
        shown = ", ".join(new[:5]) + (f" and {len(new) - 5} more" if len(new) > 5 else "")
        return TestsByCode(False, f"{len(new)} test(s) fail that passed before: {shown}", new)
    return TestsByCode(
        True, f"only tests that already failed before the change fail ({len(known)}; {took})"
    )


def run_tests_by_code(
    project: Project, commit: str, parent: Path, baseline: Baseline | None
) -> TestsByCode:
    """Run the project's tests on `commit` in a throwaway worktree, outside any AI."""
    if not project.test_command:
        return TestsByCode(True, "no test command is set for this project")
    try:
        with temporary_worktree(project.path, commit, parent, "tests") as worktree:
            outcome = run_shell(project.test_command, worktree, project.test_timeout_minutes * 60)
    except WorktreeError as exc:
        return TestsByCode(False, f"couldn't make a copy to test in: {exc}")
    return judge_tests(project, outcome, baseline)


# --- close check (SPEC.md 6.8, step 5) -------------------------------------------------------


@dataclass
class Missing:
    what: str
    back_to: str  # the state that supplies it


def close_check(
    store: Store, task_id: str, open_questions: bool, head: str | None
) -> list[Missing]:
    """What's still missing before the task can be done. Empty means it can close. `head` is
    the commit the task's branch is at now: its latest checks must have checked that commit."""
    row = store.get_task(task_id)
    round_ = store.latest_round(task_id)
    checks = store.checks_for(task_id, round_) if round_ else []
    results = {c.kind: c.passed for c in checks}
    checked = next((c.head for c in checks if c.kind == "evidence"), "")
    missing = []
    if round_ and head is not None and checked != head:
        missing.append(
            Missing(
                f"its branch has moved on since its latest checks (they checked "
                f"{checked[:12] or 'an earlier commit'}; it's at {head[:12]})",
                "checking",
            )
        )
    if not results.get("verifier"):
        missing.append(Missing("the verifier hasn't passed the latest work", "checking"))
    if not results.get("tests"):
        missing.append(Missing("tests by code haven't passed the latest work", "checking"))
    if row.risk == "high" and not results.get("signoff"):
        missing.append(Missing("high-risk work needs your sign-off", "awaiting_signoff"))
    if open_questions:
        missing.append(Missing("the worker left questions open", "working"))
    unfinished = [child.id for child in store.children(task_id) if child.state != "done"]
    if unfinished:
        missing.append(
            Missing(f"its child tasks aren't all done ({', '.join(unfinished)})", "working")
        )
    return missing
