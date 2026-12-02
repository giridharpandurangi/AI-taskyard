"""Read plain text and Markdown files."""

from __future__ import annotations

import codecs
from pathlib import Path


def read_text(path: Path) -> tuple[str, bool]:
    """Return the file's text and whether it decoded cleanly.

    UTF-8 is expected. UTF-16 is accepted when the file starts with a byte-order mark (Windows
    PowerShell 5.1 writes it with `>`). Bytes that can't be decoded are replaced rather than
    failing, so a file saved in another encoding still becomes a task. Line endings are
    normalised to "\\n".
    """
    data = path.read_bytes()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    else:
        encoding = "utf-8-sig"
    try:
        text, clean = data.decode(encoding), True
    except UnicodeDecodeError:
        text, clean = data.decode(encoding, errors="replace"), False
    return text.replace("\r\n", "\n").replace("\r", "\n"), clean
