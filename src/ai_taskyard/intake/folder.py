"""The watched-folder adapter: files dropped into the workspace's `inbox/` become tasks.

Each file is first moved to `inbox/processed/S-0001-<name>` (claimed), then turned into a
task. If AI Taskyard stops in between, the next poll finds the claimed file and finishes the
job, so a file is never lost and never turned into two tasks.

A file that can't be moved (another program has it open, say) is left where it is and tried
again at the next check; the check counts as failed, so a file stuck for good shows up as an
unhealthy inbox (SPEC.md 6.1).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from ai_taskyard.config import Config
from ai_taskyard.intake.base import IncomingItem, source_label
from ai_taskyard.store import Store

ADAPTER = "folder"
CHECK_EVERY_S = 10  # SPEC.md section 12
SKIPPED_DIR = "skipped"  # inbox/skipped/: files there before the inbox was first switched on

# Files that are hidden, or still being written by another program.
_IGNORED_PREFIXES = (".", "~$")
_IGNORED_SUFFIXES = (".tmp", ".part", ".partial", ".crdownload", ".download", ".swp")


class FolderAdapter:
    name = ADAPTER
    label = source_label(ADAPTER)
    check_every_s = CHECK_EVERY_S
    skip_hint = f"moved to inbox/{SKIPPED_DIR}/; move a file back into the inbox to take it in"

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
        self.problems: list[str] = []
        self.news: list[str] = []
        self.more_waiting = False

    def skip_existing(self) -> list[str]:
        """First connection: move what's already in the inbox to `inbox/skipped/`."""
        skipped = []
        folder = self.store.inbox_dir / SKIPPED_DIR
        for path in self._ready_files():
            folder.mkdir(exist_ok=True)
            path.replace(_free_name(folder, path.name))
            skipped.append(path.name)
        return skipped

    def poll(self) -> list[IncomingItem]:
        """Return inputs to turn into tasks: unfinished ones from before, then new files."""
        self.problems = []
        items = self._unfinished()
        for path in self._ready_files():
            try:
                items.append(self._claim(path))
            except OSError as exc:
                self.problems.append(f"can't move {path.name} out of the inbox ({exc})")
        return items

    def _ready_files(self) -> list[Path]:
        inbox = self.store.inbox_dir
        if not inbox.is_dir():
            raise FileNotFoundError(f"the inbox folder {inbox} is missing")
        paths = sorted(inbox.iterdir(), key=lambda p: p.name.lower())
        return [path for path in paths if self._is_ready(path)]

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
        try:
            path.replace(claimed)
        except OSError:
            self.store.drop_source(source_id)  # nothing taken in; the file is tried again
            raise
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


def _free_name(folder: Path, name: str) -> Path:
    """`folder/name`, or `folder/name (2)` and so on if that's taken."""
    path = folder / name
    number = 2
    while path.exists():
        stem, suffix = Path(name).stem, Path(name).suffix
        path = folder / f"{stem} ({number}){suffix}"
        number += 1
    return path
