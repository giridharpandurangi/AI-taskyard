"""The `run` loop. In milestone M1 it only does intake, once (`ai-taskyard run --once`).

The full loop (preflight, decision queue, workers, watcher, checks, daily log) comes in M4.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ai_taskyard.config import Config
from ai_taskyard.intake.base import accept
from ai_taskyard.intake.folder import FolderAdapter
from ai_taskyard.models import Task
from ai_taskyard.store import Store


@dataclass
class IntakeReport:
    folder_enabled: bool
    tasks: list[Task] = field(default_factory=list)


def run_once(store: Store, config: Config, *, settle_seconds: float = 1.0) -> IntakeReport:
    """Check every enabled intake source once and turn what's new into tasks."""
    report = IntakeReport(folder_enabled=config.folder.enabled)
    if config.folder.enabled:
        adapter = FolderAdapter(store, config, settle_seconds=settle_seconds)
        for item in adapter.poll():
            report.tasks += accept(store, config, item)
            store.finish_source(item.source_id)
    return report
