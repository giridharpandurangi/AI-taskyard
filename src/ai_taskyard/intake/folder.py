"""The watched-folder adapter: files dropped into the workspace's `inbox/` become tasks.

Each file is first moved to `inbox/processed/S-0001-<name>` (claimed), then turned into a
task. If AI Taskyard stops in between, the next poll finds the claimed file and finishes the
job, so a file is never lost and never turned into two tasks.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from ai_taskyard.config import Config
from ai_taskyard.intake.base import IncomingItem
from ai_taskyard.store import Store

ADAPTER = "folder"

# Files that are hidden, or still being written by another program.
_IGNORED_PREFIXES = (".", "~$")
_IGNORED_SUFFIXES = (".tmp", ".part", ".partial", ".crdownload", ".download", ".swp")


class FolderAdapter:
    name = ADAPTER

    def __init__(
        self,
        store: Store,
        config: Config,
        *,
        settle_seconds: float = 1.0,
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.trusted = config.folder.trusted
        self.settle_seconds = settle_seconds  # skip files changed this recently (still copying)
        self.clock = clock

    def poll(self) -> list[IncomingItem]:
        """Return inputs to turn into tasks: unfinished ones from before, then new files."""
        items = self._unfinished()
        inbox = self.store.inbox_dir
        for path in sorted(inbox.iterdir(), key=lambda p: p.name.lower()):
            if self._is_ready(path):
                items.append(self._claim(path))
        return items

    def _is_ready(self, path: Path) -> bool:
        if not path.is_file():
            return False
        name = path.name.lower()
        if name.startswith(_IGNORED_PREFIXES) or name.endswith(_IGNORED_SUFFIXES):
            return False
        return self.clock() - path.stat().st_mtime >= self.settle_seconds

    def _claim(self, path: Path) -> IncomingItem:
        source_id = self.store.new_source(ADAPTER, original_name=path.name)
        claimed = self._claimed_path(source_id, path.name)
        path.replace(claimed)
        self.store.set_source_path(source_id, claimed.relative_to(self.store.workspace).as_posix())
        return self._item(source_id, claimed, path.name)

    def _unfinished(self) -> list[IncomingItem]:
        items = []
        for source in self.store.unfinished_sources(ADAPTER):
            claimed = self._claimed_path(source.id, source.original_name)
            if self.store.tasks_for_source(source.id) or not claimed.is_file():
                # Either the tasks were made and only the "done" mark is missing, or the file
                # was never moved out of the inbox (it will be picked up again as new).
                self.store.finish_source(source.id)
                continue
            items.append(self._item(source.id, claimed, source.original_name))
        return items

    def _item(self, source_id: str, claimed: Path, original_name: str) -> IncomingItem:
        return IncomingItem(
            adapter=ADAPTER,
            source_id=source_id,
            trusted=self.trusted,
            file=claimed,
            file_name=original_name,
        )

    def _claimed_path(self, source_id: str, original_name: str) -> Path:
        return self.store.processed_dir / f"{source_id}-{original_name}"
