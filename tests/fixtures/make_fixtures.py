"""Write the sample input files in this folder (SPEC.md 10): PDF, Word and text.

They are written by hand, with no library, so the tests don't depend on how any PDF or Word
program lays files out. Run it again only to change them:

    python tests/fixtures/make_fixtures.py
"""

from __future__ import annotations

import zipfile
from io import BytesIO
from pathlib import Path

HERE = Path(__file__).resolve().parent

TITLE = "Changes for the example app"
FIRST = "Add a dark mode switch to the settings page."
SECOND = 'Fix the spelling of "recieve" on the sign-up page.'


# --- PDF --------------------------------------------------------------------------------------


def _pdf_string(text: str) -> str:
    return "(" + text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


def _text_page(lines: list[tuple[int, str]]) -> str:
    """A page's content: each line at its own height, in Helvetica."""
    out = []
    for y, text in lines:
        out.append(f"BT /F1 12 Tf 72 {y} Td {_pdf_string(text)} Tj ET")
    return "\n".join(out)


def make_pdf(pages: list[str], font: bool = True) -> bytes:
    """A small, valid PDF with one content stream per page."""
    objects: list[str] = []
    page_ids = [3 + 2 * i for i in range(len(pages))]
    font_id = 3 + 2 * len(pages)
    objects.append("<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{n} 0 R" for n in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>")
    resources = f"/Resources << /Font << /F1 {font_id} 0 R >> >>" if font else ""
    for page_id, content in zip(page_ids, pages, strict=True):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] {resources} "
            f"/Contents {page_id + 1} 0 R >>"
        )
        data = content.encode("latin-1")
        objects.append(f"<< /Length {len(data)} >>\nstream\n{content}\nendstream")
    if font:
        objects.append(
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode()
    out += f"startxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


# --- Word -------------------------------------------------------------------------------------

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_OPC = "http://schemas.openxmlformats.org"
_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<Types xmlns="{_OPC}/package/2006/content-types">\n'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
    '<Default Extension="xml" ContentType="application/xml"/>\n'
    '<Override PartName="/word/document.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>\n'
    "</Types>\n"
)

_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<Relationships xmlns="{_OPC}/package/2006/relationships">\n'
    f'<Relationship Id="rId1" Type="{_OPC}/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>\n'
    "</Relationships>\n"
)


def _run(text: str, bold: bool = False) -> str:
    props = "<w:rPr><w:b/></w:rPr>" if bold else ""
    return f'<w:r>{props}<w:t xml:space="preserve">{_xml(text)}</w:t></w:r>'


def _para(*runs: str, style: str = "", listed: bool = False) -> str:
    props = ""
    if style or listed:
        style_xml = f'<w:pStyle w:val="{style}"/>' if style else ""
        num = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>' if listed else ""
        props = f"<w:pPr>{style_xml}{num}</w:pPr>"
    return f"<w:p>{props}{''.join(runs)}</w:p>"


def _cell(text: str) -> str:
    return f"<w:tc>{_para(_run(text))}</w:tc>"


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def make_docx(body: str) -> bytes:
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:document xmlns:w="{_W}"><w:body>{body}<w:sectPr/></w:body></w:document>\n'
    )
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package:
        for name, text in (
            ("[Content_Types].xml", _CONTENT_TYPES),
            ("_rels/.rels", _RELS),
            ("word/document.xml", document),
        ):
            info = zipfile.ZipInfo(name, date_time=(2026, 12, 1, 0, 0, 0))  # same bytes each run
            package.writestr(info, text, zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


# --- the samples ------------------------------------------------------------------------------


def samples() -> dict[str, bytes]:
    two_pages = [
        _text_page([(720, TITLE), (690, "Two changes, please:"), (660, "1. " + FIRST)]),
        _text_page([(720, "2. " + SECOND)]),
    ]
    scanned = ["0.6 g 72 500 468 220 re f"]  # a grey box where a picture of a page would be
    word = "".join(
        [
            _para(_run(TITLE), style="Heading1"),
            _para(_run("Two changes, please:")),
            _para(_run(FIRST), listed=True),
            _para(
                _run('Fix the spelling of "'),
                _run("recieve", bold=True),
                _run('" on the sign-up page.'),
                listed=True,
            ),
            f"<w:tbl><w:tr>{_cell('Page')}{_cell('Owner')}</w:tr>"
            f"<w:tr>{_cell('Settings')}{_cell('Web team')}</w:tr></w:tbl>",
            _para(_run("Thanks!")),
        ]
    )
    text = f"# {TITLE}\n\nTwo changes, please:\n\n1. {FIRST}\n2. {SECOND}\n"
    return {
        "two-changes.pdf": make_pdf(two_pages),
        "scanned.pdf": make_pdf(scanned, font=False),
        "two-changes.docx": make_docx(word),
        "two-changes.md": text.encode("utf-8"),
    }


if __name__ == "__main__":
    for name, data in samples().items():
        (HERE / name).write_bytes(data)
        print(f"wrote {name} ({len(data)} bytes)")
