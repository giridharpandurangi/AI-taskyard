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
MAX_CONTENT_BYTES = 8 * 1024 * 1024  # page drawing instructions read, all pages together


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
            size = content = 0
            stopped = None  # the page where reading stopped, if it stopped early
            seen: set[object] = set()
            for number, page in enumerate(reader.pages):
                if number >= MAX_PAGES or size > MAX_TEXT_CHARS:
                    break
                # Pages that share their drawing instructions with an earlier page have nothing
                # new to read, and each read costs as much as the instructions are long.
                key = _contents_key(page)
                if key is not None and key in seen:
                    continue
                seen.add(key)
                content += _contents_size(page)
                if content > MAX_CONTENT_BYTES:
                    stopped = number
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
    note = ""
    if stopped is not None:
        note = f"only its first {stopped} pages were read: the rest would take too long to read"
    return ReadResult(text=text + "\n", readable=True, note=note)


def _contents_key(page) -> object:
    """What a page's drawing instructions (its /Contents) are, by object number, or None."""
    contents = page.raw_get("/Contents") if "/Contents" in page else None
    if contents is None:
        return None
    refs = contents if isinstance(contents, list) else [contents]
    numbers = tuple((getattr(r, "idnum", None), getattr(r, "generation", None)) for r in refs)
    return None if any(number is None for number, _ in numbers) else numbers


def _contents_size(page) -> int:
    """How long a page's drawing instructions are, unpacked."""
    contents = page.get_contents()
    return len(contents.get_data()) if contents is not None else 0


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
