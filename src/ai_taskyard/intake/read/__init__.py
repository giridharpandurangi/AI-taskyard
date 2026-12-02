"""Shared file readers: every intake adapter can read every supported file type (SPEC.md 6.1)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ai_taskyard.intake.read.text import read_text


@dataclass
class ReadResult:
    text: str
    readable: bool
    note: str = ""  # anything you should be told about the file


# Built in for v1: .txt and .md. PDF and Word come with milestone M8.
READERS: dict[str, Callable[[Path], ReadResult]] = {}


def _text_reader(path: Path) -> ReadResult:
    text, clean = read_text(path)
    note = "" if clean else "some characters were not valid UTF-8 and were replaced"
    return ReadResult(text=text, readable=True, note=note)


READERS[".txt"] = _text_reader
READERS[".md"] = _text_reader


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in READERS


def read_file(path: Path) -> ReadResult:
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        kind = path.suffix.lower() or "files without an extension"
        return ReadResult(text="", readable=False, note=f"not readable: {kind} can't be read yet")
    return reader(path)
