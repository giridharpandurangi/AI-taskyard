"""Shared file readers: every intake adapter can read every supported file type (SPEC.md 6.1).

Built in: plain text and Markdown (`.txt`, `.md`) and Word (`.docx`, read with the standard
library). PDF needs the optional add-on (`pip install "ai-taskyard[pdf]"`). Any other file is
kept with its task, marked "not readable", and you are told.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ai_taskyard.intake.read.common import MAX_TEXT_CHARS, ReadResult, unreadable
from ai_taskyard.intake.read.pdf import PDF_ADD_ON, pdf_add_on_missing, read_pdf
from ai_taskyard.intake.read.text import read_text
from ai_taskyard.intake.read.word import read_docx

__all__ = ["READERS", "ReadResult", "is_supported", "missing_add_ons", "read_file"]

MAX_FILE_BYTES = 50 * 1024 * 1024  # a bigger file isn't read; it's still kept with its task


def _text_reader(path: Path) -> ReadResult:
    text, clean = read_text(path)
    note = "" if clean else "some characters were not valid UTF-8 and were replaced"
    return ReadResult(text=text, readable=True, note=note)


READERS: dict[str, Callable[[Path], ReadResult]] = {
    ".txt": _text_reader,
    ".md": _text_reader,
    ".pdf": read_pdf,
    ".docx": read_docx,
}


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in READERS


def missing_add_ons() -> dict[str, str]:
    """File types that can't be read here until an add-on is installed, and how to add it."""
    return {".pdf": PDF_ADD_ON} if pdf_add_on_missing() else {}


def read_file(path: Path) -> ReadResult:
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        kind = f"{path.suffix.lower()} files" if path.suffix else "files without an extension"
        return unreadable(f"{kind} can't be read")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        limit = _megabytes(MAX_FILE_BYTES)
        return unreadable(f"it's too big to read ({_megabytes(size)}; the limit is {limit})")
    result = reader(path)
    if result.readable and len(result.text) > MAX_TEXT_CHARS:
        cut = f"only its first {MAX_TEXT_CHARS:,} characters are used; the whole file is kept"
        result.text = result.text[:MAX_TEXT_CHARS]
        result.note = "; ".join(filter(None, [result.note, cut]))
    return result


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.0f} MB"
