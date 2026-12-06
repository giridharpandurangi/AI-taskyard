"""Keeping the workspace yours alone. It holds what AI Taskyard trusts fully: config.toml (the
commands it runs as you), the inbox (trusted by default), state.db and the facts it learned.
Another account on this computer that could change them could have commands run as you."""

from __future__ import annotations

import os
from pathlib import Path

TRUSTED_PARTS = (".", "config.toml", "inbox", "state.db", "knowledge")


def make_owner_only(folder: Path) -> bool:
    """Let only you (and on Windows SYSTEM and the administrators) into `folder` and all that
    will be in it. False if this file system can't do that."""
    if os.name == "nt":
        from ai_taskyard import winacl

        return winacl.make_private(folder)
    try:
        folder.chmod(0o700)
        return not folder.stat().st_mode & 0o077
    except OSError:
        return False


def others_can_change(workspace: Path) -> tuple[list[str], list[str]]:
    """The parts of the workspace AI Taskyard trusts that another account on this computer
    can change, and who can. Raises OSError if that can't be read."""
    parts: list[str] = []
    who: list[str] = []
    for name in TRUSTED_PARTS:
        path = workspace / name
        if not path.exists():
            continue
        found = _who_else(path, workspace)
        if found:
            parts.append("the workspace folder" if name == "." else name)
            who += [account for account in found if account not in who]
    return parts, who


def _who_else(path: Path, workspace: Path) -> list[str]:
    if os.name == "nt":
        from ai_taskyard import winacl

        return winacl.others_who_can_change(path)
    if path != workspace and _shut(workspace):
        return []  # no other account can get into the workspace folder, so not to this
    status = path.stat()
    found = []
    if status.st_uid != os.getuid():
        found.append("the account that owns it")
    if status.st_mode & 0o020:
        found.append("its group")
    if status.st_mode & 0o002:
        found.append("every account")
    return found


def _shut(folder: Path) -> bool:
    status = folder.stat()
    return status.st_uid == os.getuid() and not status.st_mode & 0o033
