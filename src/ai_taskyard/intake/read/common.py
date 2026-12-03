"""What every file reader returns, and the limits they share."""

from __future__ import annotations

from dataclasses import dataclass

MAX_TEXT_CHARS = 100_000  # the text a task gets from one file; the rest stays in the original


@dataclass
class ReadResult:
    text: str
    readable: bool
    note: str = ""  # why it can't be read, or anything else you should be told about it


def unreadable(why: str) -> ReadResult:
    return ReadResult(text="", readable=False, note=why)
