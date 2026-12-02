"""Only one `ai-taskyard run` works on a workspace at a time.

The lock is held by the operating system on `run.lock`, so it is released when the process
ends, even after a crash or a reboot: there's no stale lock to clean up by hand.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import IO


class RunLock:
    def __init__(self, workspace: Path):
        self.path = workspace / "run.lock"
        self._file: IO[str] | None = None

    def acquire(self) -> bool:
        """Take the lock. Returns False if another run holds it."""
        handle = self.path.open("a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._file = handle
        return True

    def release(self) -> None:
        if self._file is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._file.close()
        self._file = None

    def __enter__(self) -> RunLock:
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()
