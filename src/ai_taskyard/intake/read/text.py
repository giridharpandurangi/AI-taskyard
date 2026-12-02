"""Read plain text and Markdown files."""

from __future__ import annotations

from pathlib import Path


def read_text(path: Path) -> tuple[str, bool]:
    """Return the file's text and whether it was clean UTF-8.

    Line endings are normalised to "\\n". Bytes that aren't UTF-8 are replaced rather than
    failing, so a file saved in another encoding still becomes a task.
    """
    data = path.read_bytes()
    try:
        text, clean = data.decode("utf-8-sig"), True
    except UnicodeDecodeError:
        text, clean = data.decode("utf-8", errors="replace"), False
    return text.replace("\r\n", "\n").replace("\r", "\n"), clean
