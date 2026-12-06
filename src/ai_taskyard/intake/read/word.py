"""Read Word files (`.docx`) with the standard library.

A `.docx` file is a zip of XML files; the text is in its main document part. Paragraphs come
out in order, with headings as `#` lines, list items as `- ` lines and each table row as one
line of cells separated by ` | `, so the text keeps the shape the splitter and the agents need.
Old `.doc` files aren't supported.
"""

from __future__ import annotations

import posixpath
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from pathlib import Path

from ai_taskyard.intake.read.common import ReadResult, unreadable

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_MAIN_PART = "/officeDocument"  # how the package names its main document part
MAX_PART_BYTES = 20 * 1024 * 1024  # XML read from one part, however well it compresses
MAX_RELS_BYTES = 1024 * 1024  # the package's list of parts is small in a real file


def read_docx(path: Path) -> ReadResult:
    try:
        with zipfile.ZipFile(path) as package:
            data = _read_part(package, _main_part(package))
    except (zipfile.BadZipFile, KeyError, OSError, ValueError, MemoryError) as exc:
        return unreadable(f"the Word file can't be read ({_why(exc)})")
    if data is None:
        return unreadable("the Word file is too big to read")
    if b"<!DOCTYPE" in data[:4096]:  # never in a real Word file; refused, so no entity tricks
        return unreadable("the Word file can't be read (it declares a DOCTYPE)")
    try:
        root = ET.fromstring(data)
        body = root.find(f"{W}body")
        lines = _blocks(body) if body is not None else []
    except ET.ParseError as exc:
        return unreadable(f"the Word file can't be read (its XML is damaged: {exc})")
    except (MemoryError, RecursionError):
        return unreadable("the Word file can't be read (it's built too deep or too big)")
    text = _tidy(lines)
    if not text:
        return unreadable("the Word file has no text in it")
    return ReadResult(text=text + "\n", readable=True)


def _main_part(package: zipfile.ZipFile) -> str:
    """The main document's name in the zip, from the package's relationships."""
    try:
        data = _read_part(package, "_rels/.rels", MAX_RELS_BYTES)
        if data is None or b"<!DOCTYPE" in data[:4096]:
            return "word/document.xml"
        rels = ET.fromstring(data)
    except (KeyError, ET.ParseError):
        return "word/document.xml"
    for rel in rels.iter(f"{_RELS}Relationship"):
        if rel.get("Type", "").endswith(_MAIN_PART) and rel.get("TargetMode") != "External":
            target = posixpath.normpath(rel.get("Target", "").lstrip("/"))
            if target and not target.startswith(".."):
                return target
    return "word/document.xml"


def _read_part(package: zipfile.ZipFile, name: str, limit: int | None = None) -> bytes | None:
    """A part of the package, or None if it's bigger than `limit` (MAX_PART_BYTES if not
    given) once unpacked."""
    limit = MAX_PART_BYTES if limit is None else limit
    with package.open(name) as part:
        data = part.read(limit + 1)
    return None if len(data) > limit else data


def _blocks(parent: ET.Element) -> list[str]:
    lines: list[str] = []
    for element in parent:
        if element.tag == f"{W}p":
            lines.append(_paragraph(element))
        elif element.tag == f"{W}tbl":
            lines += _table(element)
            lines.append("")
        elif element.tag == f"{W}sdt":  # a content control: its content is ordinary blocks
            content = element.find(f"{W}sdtContent")
            if content is not None:
                lines += _blocks(content)
    return lines


def _paragraph(paragraph: ET.Element) -> str:
    text = _runs_text(paragraph).strip()
    if not text:
        return ""
    style = paragraph.find(f"{W}pPr/{W}pStyle")
    name = (style.get(f"{W}val") or "") if style is not None else ""
    level = _heading_level(name)
    if level:
        return "#" * level + " " + text
    if paragraph.find(f"{W}pPr/{W}numPr") is not None:
        return "- " + text
    return text


def _runs_text(element: ET.Element) -> str:
    """The visible text: typed text, tabs and line breaks. Deleted text and field codes
    are left out (they live in other elements)."""
    parts = []
    for node in element.iter():
        if node.tag == f"{W}t":
            parts.append(node.text or "")
        elif node.tag == f"{W}tab":
            parts.append("\t")
        elif node.tag in (f"{W}br", f"{W}cr"):
            parts.append("\n")
    return "".join(parts)


def _heading_level(style: str) -> int:
    name = style.lower()
    if name == "title":
        return 1
    if name.startswith("heading") and name[7:].isdigit():
        return min(int(name[7:]), 6)
    return 0


def _table(table: ET.Element) -> list[str]:
    rows = []
    for row in table.findall(f"{W}tr"):  # its own rows; a table inside a cell is in that cell
        cells = []
        for cell in row.findall(f"{W}tc"):
            cells.append(_cell_text(cell))
        if any(cells):
            rows.append(" | ".join(cells))
    return rows


def _cell_text(cell: ET.Element) -> str:
    """A table cell's text: each paragraph in it (a table inside the cell included) once, in
    order. One pass over the cell, so paragraphs inside paragraphs cost no more than their size:
    text goes to the innermost paragraph it's in."""
    paragraphs: list[list[str]] = []
    stack: list[tuple[Iterator[ET.Element], int]] = [(iter(cell), -1)]
    while stack:
        children, current = stack[-1]
        node = next(children, None)
        if node is None:
            stack.pop()
            continue
        if node.tag == f"{W}p":
            paragraphs.append([])
            current = len(paragraphs) - 1
        elif current >= 0 and node.tag == f"{W}t":
            paragraphs[current].append(node.text or "")
        elif current >= 0 and node.tag == f"{W}tab":
            paragraphs[current].append("\t")
        elif current >= 0 and node.tag in (f"{W}br", f"{W}cr"):
            paragraphs[current].append("\n")
        stack.append((iter(node), current))
    texts = ("".join(parts).strip() for parts in paragraphs)
    return " ".join(" ".join(text.split()) for text in texts if text)


def _tidy(lines: list[str]) -> str:
    """Lines joined, with at most one blank line between blocks."""
    out: list[str] = []
    for line in lines:
        line = line.rstrip()
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def _why(exc: BaseException) -> str:
    if isinstance(exc, zipfile.BadZipFile):
        return "it isn't a .docx file; old .doc files aren't supported"
    if isinstance(exc, KeyError):
        return "its main document part is missing"
    return f"{type(exc).__name__}: {exc}"
