"""Read PDF files, with the optional pypdf add-on (`pip install "ai-taskyard[pdf]"`).

Only the text inside the PDF is read. A scanned PDF (pictures of pages, no text) is flagged:
reading scanned pages (OCR) isn't supported.
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
from collections.abc import Iterator
from pathlib import Path

from ai_taskyard.intake.read.common import MAX_TEXT_CHARS, ReadResult, unreadable

PDF_ADD_ON = 'pip install "ai-taskyard[pdf]"'
MAX_PAGES = 1000  # pages read from one PDF; the text limit usually stops it sooner


def pdf_add_on_missing() -> bool:
    return importlib.util.find_spec("pypdf") is None


def read_pdf(path: Path) -> ReadResult:
    try:
        import pypdf
    except ImportError:
        return unreadable(f"reading PDF files needs the PDF add-on ({PDF_ADD_ON})")
    pages: list[str] = []
    try:
        with _quiet():
            reader = pypdf.PdfReader(path)
            if reader.is_encrypted and not _opens_without_password(reader):
                return unreadable("the PDF is protected with a password")
            size = 0
            for number, page in enumerate(reader.pages):
                if number >= MAX_PAGES or size > MAX_TEXT_CHARS:
                    break
                text = (page.extract_text() or "").strip()
                size += len(text)
                if text:
                    pages.append(text)
    except Exception as exc:  # pypdf raises many kinds of error on a damaged file
        return unreadable(f"the PDF can't be read ({type(exc).__name__}: {exc})")
    text = "\n\n".join(pages).replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return unreadable(
            "the PDF has no text in it (a scanned image?); reading scanned pages isn't supported"
        )
    return ReadResult(text=text + "\n", readable=True)


def _opens_without_password(reader) -> bool:
    """Many PDFs are "encrypted" only to restrict printing or copying, with no password."""
    try:
        return bool(reader.decrypt(""))
    except Exception:  # e.g. an encryption that needs a further package
        return False


@contextlib.contextmanager
def _quiet() -> Iterator[None]:
    """pypdf logs a warning for every small flaw in a file; they aren't for you."""
    logger = logging.getLogger("pypdf")
    level = logger.level
    logger.setLevel(logging.ERROR + 10)
    try:
        yield
    finally:
        logger.setLevel(level)
