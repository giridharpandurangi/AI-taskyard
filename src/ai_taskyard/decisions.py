"""The decision queue (SPEC.md 6.4): everything that needs the orchestrator's judgement waits
here, in state.db, and is handled in batches, one orchestrator call at a time.

- **Order:** worker questions and failures first, since they hold up work that's under way;
  then check-ins on running workers; then plans.
- **Merging:** everything waiting for one task is one item for the orchestrator. "Worker
  stalled" and "check-in due" become one question about that worker.
- **Batches:** a call takes up to `decision_batch` tasks (5 by default), all from one project,
  because the orchestrator works in a throwaway copy of that project's code.
- **Waiting too long:** an item that has waited over `decision_wait_minutes` (60 by default),
  for example because the orchestrator's tool is down, needs you.

What the orchestrator may decide depends on what the item is about (its mode):

    plan       write the plan, or ask you what the task means
    question   answer the worker's questions, or pass them to you
    failure    retry with guidance, re-plan, switch runner, or escalate to you (SPEC.md 6.7)
    running    a running worker: continue, restart with guidance, or stop (SPEC.md 6.6)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ai_taskyard.store import DecisionItem, Store

# Kinds of item.
PLAN = "plan"  # a task needs its plan
PLAN_FIX = "plan_fix"  # the plan check found the plan incomplete; it goes back once to be fixed
QUESTION = "question"  # the worker stopped to ask questions
FAILURE = "failure"  # a check failed the work (a second time, for evidence and verifier)
STALLED = "stalled"  # the worker has shown no activity for a while, but is still running
CHECKIN = "checkin"  # a worker has run another 30 minutes

KINDS = (PLAN, PLAN_FIX, QUESTION, FAILURE, STALLED, CHECKIN)

# Lower goes first.
_RANK = {QUESTION: 0, FAILURE: 0, STALLED: 0, CHECKIN: 1, PLAN: 2, PLAN_FIX: 2}

# Modes, and the kinds that call for each.
MODE_PLAN = "plan"
MODE_QUESTION = "question"
MODE_FAILURE = "failure"
MODE_RUNNING = "running"

_MODE_OF = {
    PLAN: MODE_PLAN,
    PLAN_FIX: MODE_PLAN,
    QUESTION: MODE_QUESTION,
    FAILURE: MODE_FAILURE,
    STALLED: MODE_RUNNING,
    CHECKIN: MODE_RUNNING,
}
# If one task has items of several modes (which the loop avoids), the first of these wins.
_MODE_ORDER = (MODE_QUESTION, MODE_FAILURE, MODE_RUNNING, MODE_PLAN)

# What the orchestrator may decide, per mode.
CHOICES = {
    MODE_PLAN: ("plan", "ask_you"),
    MODE_QUESTION: ("answer", "ask_you"),
    MODE_FAILURE: ("retry", "replan", "switch_runner", "escalate"),
    MODE_RUNNING: ("continue", "restart", "stop"),
}

# Kinds that are about a worker that is still running. They're dropped when its run ends.
WHILE_RUNNING = (STALLED, CHECKIN)


@dataclass
class Group:
    """One task's waiting items, merged: one item for the orchestrator."""

    task_id: str
    project: str
    items: list[DecisionItem]
    # Who may share an orchestrator call with this task: your trusted tasks share one, and a
    # task from a source you don't trust shares only with tasks from that same source (an
    # email and the child tasks split from it), so its text can't steer your other tasks.
    circle: str = "trusted"

    @property
    def kinds(self) -> list[str]:
        return list(dict.fromkeys(item.kind for item in self.items))

    @property
    def mode(self) -> str:
        modes = {_MODE_OF[kind] for kind in self.kinds}
        return next(mode for mode in _MODE_ORDER if mode in modes)

    @property
    def rank(self) -> int:
        return min(_RANK[kind] for kind in self.kinds)

    @property
    def created(self) -> datetime:
        return min(_parse(item.created) for item in self.items)

    @property
    def seqs(self) -> list[int]:
        return [item.seq for item in self.items]

    @property
    def tries(self) -> int:
        return max(item.tries for item in self.items)

    def details(self) -> list[str]:
        """What each merged item is about, oldest first."""
        return [item.detail for item in self.items if item.detail.strip()]


def waiting_groups(store: Store) -> list[Group]:
    """Everything waiting for the orchestrator, merged per task, in the order it's handled."""
    by_task: dict[str, list[DecisionItem]] = {}
    for item in store.decisions("waiting"):
        by_task.setdefault(item.task_id, []).append(item)
    groups = []
    for task_id, items in by_task.items():
        row = store.get_task(task_id)
        circle = "trusted" if row.trust == "trusted" else f"{row.trust} {row.source_id}"
        groups.append(Group(task_id, row.project, items, circle))
    return sorted(groups, key=lambda g: (g.rank, g.created, g.items[0].seq))


def next_batch(groups: list[Group], limit: int) -> list[Group]:
    """The next batch: the first group in line, and the ones after it from the same project
    and the same circle of trust, up to `limit` tasks."""
    if not groups:
        return []
    first = groups[0]
    same = [g for g in groups if (g.project, g.circle) == (first.project, first.circle)]
    return same[: max(1, limit)]


def overdue(groups: list[Group], now: datetime, wait_minutes: float) -> list[Group]:
    """Groups that have waited longer than `wait_minutes`."""
    limit = timedelta(minutes=wait_minutes)
    return [g for g in groups if now - g.created > limit]


def pending(store: Store, task_id: str) -> list[DecisionItem]:
    """A task's items that are waiting for the orchestrator or being decided now."""
    return store.decisions(("waiting", "taken"), task_id)


def drop(store: Store, task_id: str, kinds: tuple[str, ...], why: str) -> int:
    """Drop a task's waiting items of these kinds, as no longer needed. Returns how many."""
    dropped = 0
    for item in store.decisions("waiting", task_id):
        if item.kind in kinds:
            store.finish_decision(item.seq, "dropped", why)
            dropped += 1
    return dropped


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)
