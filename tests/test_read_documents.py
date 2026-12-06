"""Reading PDF and Word files (SPEC.md 6.1), against the samples in tests/fixtures/."""

import sys
import zipfile
from io import BytesIO
from pathlib import Path

import pypdf
import pytest

from ai_taskyard.intake import read
from ai_taskyard.intake.read import missing_add_ons, read_file
from ai_taskyard.intake.read import word as word_module
from fixtures.make_fixtures import FIRST, SECOND, TITLE, make_docx, make_pdf, samples

FIXTURES = Path(__file__).parent / "fixtures"


def test_the_samples_are_up_to_date():
    for name, data in samples().items():
        assert _content(name, (FIXTURES / name).read_bytes()) == _content(name, data), (
            f"run tests/fixtures/make_fixtures.py ({name})"
        )


def _content(name: str, data: bytes) -> object:
    """A file's content. For a .docx, what is inside the zip: Python versions compress the
    same content to different bytes (3.14 on Windows uses zlib-ng)."""
    if not name.endswith(".docx"):
        return data
    with zipfile.ZipFile(BytesIO(data)) as package:
        return [(info.filename, package.read(info)) for info in package.infolist()]


# --- PDF ---------------------------------------------------------------------------------------


def test_pdf_text_page_by_page():
    result = read_file(FIXTURES / "two-changes.pdf")
    assert result.readable, result.note
    assert result.text == (f"{TITLE}\nTwo changes, please:\n1. {FIRST}\n\n2. {SECOND}\n")


def test_scanned_pdf_is_flagged():
    result = read_file(FIXTURES / "scanned.pdf")
    assert not result.readable
    assert result.note == (
        "the PDF has no text in it (a scanned image?); reading scanned pages isn't supported"
    )


def test_damaged_pdf(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.4\nnot really a PDF")
    result = read_file(path)
    assert not result.readable
    assert result.note.startswith("the PDF can't be read (")


def _encrypted(tmp_path, password: str) -> Path:
    writer = pypdf.PdfWriter(clone_from=FIXTURES / "two-changes.pdf")
    writer.encrypt(user_password=password, owner_password="owner", algorithm="RC4-128")
    path = tmp_path / "locked.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def test_pdf_with_a_password(tmp_path):
    result = read_file(_encrypted(tmp_path, "secret"))
    assert not result.readable
    assert result.note == "the PDF is protected with a password"


def test_pdf_locked_only_against_changes_is_read(tmp_path):
    result = read_file(_encrypted(tmp_path, ""))  # no password to open, only to edit
    assert result.readable
    assert FIRST in result.text


def test_pdf_without_the_add_on(monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)  # `import pypdf` now fails
    result = read_file(FIXTURES / "two-changes.pdf")
    assert not result.readable
    assert result.note == (
        'reading PDF files needs the PDF add-on (pip install "ai-taskyard[pdf]")'
    )
    assert missing_add_ons() == {".pdf": 'pip install "ai-taskyard[pdf]"'}


def test_no_add_on_missing_here():
    assert missing_add_ons() == {}


def test_pdf_page_text_is_joined_in_order(tmp_path):
    pages = [f"BT /F1 12 Tf 72 720 Td (Page {n}) Tj ET" for n in range(1, 4)]
    path = tmp_path / "pages.pdf"
    path.write_bytes(make_pdf(pages))
    assert read_file(path).text == "Page 1\n\nPage 2\n\nPage 3\n"


# --- Word --------------------------------------------------------------------------------------


def test_word_text_keeps_its_shape():
    result = read_file(FIXTURES / "two-changes.docx")
    assert result.readable, result.note
    assert result.text == (
        f"# {TITLE}\n"
        "Two changes, please:\n"
        f"- {FIRST}\n"
        f"- {SECOND}\n"
        "Page | Owner\n"
        "Settings | Web team\n"
        "\n"
        "Thanks!\n"
    )


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def docx(tmp_path, body: str, name: str = "a.docx") -> Path:
    path = tmp_path / name
    path.write_bytes(make_docx(body))
    return path


def test_word_tabs_breaks_deleted_text_and_field_codes(tmp_path):
    body = (
        "<w:p><w:r><w:t>Name</w:t><w:tab/><w:t>Value</w:t><w:br/><w:t>next line</w:t></w:r>"
        "<w:del><w:r><w:delText>removed</w:delText></w:r></w:del>"
        "<w:ins><w:r><w:t> added</w:t></w:r></w:ins>"
        "<w:r><w:instrText>PAGE</w:instrText></w:r></w:p>"
    )
    assert read_file(docx(tmp_path, body)).text == "Name\tValue\nnext line added\n"


def test_word_headings_title_and_content_controls(tmp_path):
    body = (
        '<w:p><w:pPr><w:pStyle w:val="Title"/></w:pPr><w:r><w:t>Plan</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Steps</w:t></w:r></w:p>'
        "<w:sdt><w:sdtContent><w:p><w:r><w:t>Inside a control</w:t></w:r></w:p>"
        "</w:sdtContent></w:sdt>"
    )
    assert read_file(docx(tmp_path, body)).text == "# Plan\n## Steps\nInside a control\n"


def test_word_table_inside_a_table(tmp_path):
    inner = "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>inner</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    body = (
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>outer</w:t></w:r></w:p>"
        f"{inner}</w:tc><w:tc><w:p><w:r><w:t>b</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    assert read_file(docx(tmp_path, body)).text == "outer inner | b\n"


def test_word_main_part_found_through_the_package(tmp_path):
    document = (
        f"<w:document {W}><w:body><w:p><w:r><w:t>Moved</w:t></w:r></w:p></w:body></w:document>"
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="r1" Target="/word/main.xml" Type="http://schemas.openxmlformats.org/'
        'officeDocument/2006/relationships/officeDocument"/></Relationships>'
    )
    path = tmp_path / "moved.docx"
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("_rels/.rels", rels)
        package.writestr("word/main.xml", document)
    assert read_file(path).text == "Moved\n"


def _zip(tmp_path, files: dict[str, str]) -> Path:
    path = tmp_path / "odd.docx"
    with zipfile.ZipFile(path, "w") as package:
        for name, text in files.items():
            package.writestr(name, text)
    return path


@pytest.mark.parametrize(
    ("make", "why"),
    [
        (lambda p: p / "old.docx", "it isn't a .docx file; old .doc files aren't supported"),
        (lambda p: _zip(p, {"other.xml": "<x/>"}), "its main document part is missing"),
        (
            lambda p: _zip(p, {"word/document.xml": "<w:document"}),
            "its XML is damaged",
        ),
        (
            lambda p: _zip(p, {"word/document.xml": '<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>'}),
            "it declares a DOCTYPE",
        ),
    ],
)
def test_word_files_that_cant_be_read(tmp_path, make, why):
    (tmp_path / "old.docx").write_bytes(b"\xd0\xcf\x11\xe0 an old binary .doc file")
    result = read_file(make(tmp_path))
    assert not result.readable
    assert result.note.startswith("the Word file can't be read (")
    assert why in result.note


def test_word_file_with_no_text(tmp_path):
    result = read_file(docx(tmp_path, "<w:p/>"))
    assert (result.readable, result.note) == (False, "the Word file has no text in it")


def test_word_part_that_unpacks_too_big(tmp_path, monkeypatch):
    monkeypatch.setattr(word_module, "MAX_PART_BYTES", 100)
    result = read_file(docx(tmp_path, "<w:p><w:r><w:t>" + "x" * 500 + "</w:t></w:r></w:p>"))
    assert (result.readable, result.note) == (False, "the Word file is too big to read")


# --- limits shared by every file type ----------------------------------------------------------


def test_long_text_is_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(read, "MAX_TEXT_CHARS", 10)
    path = tmp_path / "long.txt"
    path.write_text("0123456789abcdef", encoding="utf-8")
    result = read_file(path)
    assert result.readable
    assert result.text == "0123456789"
    assert result.note == "only its first 10 characters are used; the whole file is kept"


def test_too_big_file_isnt_read(tmp_path, monkeypatch):
    monkeypatch.setattr(read, "MAX_FILE_BYTES", 3 * 1024 * 1024)
    path = tmp_path / "huge.md"
    path.write_bytes(b"x" * (4 * 1024 * 1024))
    result = read_file(path)
    assert (result.readable, result.note) == (
        False,
        "it's too big to read (4 MB; the limit is 3 MB)",
    )


# --- reading takes time in proportion to the file (security audit F-11 to F-13) ----------------


def _aliased_pdf(tmp_path, copies: int) -> Path:
    """A PDF whose pages all share the first page's drawing instructions."""
    from pypdf.generic import NameObject

    one = tmp_path / "one.pdf"
    one.write_bytes(make_pdf(["BT /F1 12 Tf 72 720 Td (Fix the header) Tj ET"]))
    writer = pypdf.PdfWriter(clone_from=one)
    first = writer.pages[0]
    for _ in range(copies):
        page = writer.add_blank_page(612, 792)
        page[NameObject("/Contents")] = first.raw_get("/Contents")
        page[NameObject("/Resources")] = first.raw_get("/Resources")
    path = tmp_path / "aliased.pdf"
    writer.write(path)
    return path


def test_pdf_pages_sharing_their_drawing_are_read_once(tmp_path, monkeypatch):
    """Security audit F-11: every page sharing one stream re-read the whole stream."""
    reads = []
    extract = pypdf.PageObject.extract_text
    monkeypatch.setattr(
        pypdf.PageObject, "extract_text", lambda page, *a, **k: reads.append(1) or extract(page)
    )
    result = read_file(_aliased_pdf(tmp_path, 16))
    assert result.text == "Fix the header\n"
    assert len(reads) == 1


def test_pdf_reading_stops_at_its_drawing_limit(tmp_path, monkeypatch):
    from ai_taskyard.intake.read import pdf as pdf_module

    pages = [f"BT /F1 12 Tf 72 720 Td (Page {n}) Tj ET" for n in range(1, 4)]
    path = tmp_path / "pages.pdf"
    path.write_bytes(make_pdf(pages))
    monkeypatch.setattr(pdf_module, "MAX_CONTENT_BYTES", len(pages[0]) * 2 + 4)
    result = read_file(path)
    assert result.text == "Page 1\n\nPage 2\n"
    assert result.note == "only its first 2 pages were read: the rest would take too long to read"


def test_word_nested_paragraphs_in_a_cell_take_linear_time(tmp_path):
    """Security audit F-13: each paragraph in a cell re-read the paragraphs inside it."""
    import time

    depth = 20_000
    cell = "<w:p>" * depth + "<w:r><w:t>deep</w:t></w:r>" + "</w:p>" * depth
    body = f"<w:tbl><w:tr><w:tc>{cell}</w:tc><w:tc><w:p><w:r><w:t>b</w:t></w:r></w:p></w:tc>"
    body += "</w:tr></w:tbl>"
    started = time.process_time()
    result = read_file(docx(tmp_path, body))
    assert time.process_time() - started < 10  # quadratic took about a minute
    assert result.text == "deep | b\n"


def test_word_text_around_a_paragraph_inside_a_paragraph(tmp_path):
    inner = "<w:p><w:r><w:t>inner</w:t></w:r></w:p>"
    cell = f"<w:p><w:r><w:t>before</w:t></w:r>{inner}<w:r><w:t> after</w:t></w:r></w:p>"
    body = f"<w:tbl><w:tr><w:tc>{cell}</w:tc></w:tr></w:tbl>"
    assert read_file(docx(tmp_path, body)).text == "before after inner\n"


def test_word_package_list_is_read_only_up_to_its_limit(tmp_path, monkeypatch):
    """Security audit F-12: _rels/.rels was unpacked whole, however big."""
    monkeypatch.setattr(word_module, "MAX_RELS_BYTES", 100)
    document = (
        f"<w:document {W}><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>"
    )
    path = tmp_path / "big-rels.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("_rels/.rels", "<Relationships>" + " " * 10_000 + "</Relationships>")
        package.writestr("word/document.xml", document)
    assert read_file(path).text == "Hello\n"  # too big to read: the usual part is used


def test_word_file_built_too_deep(tmp_path):
    body = "<w:sdt><w:sdtContent>" * 5_000 + "<w:p><w:r><w:t>x</w:t></w:r></w:p>"
    body += "</w:sdtContent></w:sdt>" * 5_000
    result = read_file(docx(tmp_path, body))
    assert not result.readable
    assert result.note == "the Word file can't be read (it's built too deep or too big)"
