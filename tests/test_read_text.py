import codecs

import pytest

from ai_taskyard.intake.read import is_supported, read_file
from ai_taskyard.intake.read.text import read_text


def write(tmp_path, data: bytes, name: str = "a.txt"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_utf8(tmp_path):
    assert read_text(write(tmp_path, "Café\n".encode())) == ("Café\n", True)


def test_utf8_with_bom(tmp_path):
    assert read_text(write(tmp_path, codecs.BOM_UTF8 + b"hi\n")) == ("hi\n", True)


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_utf16_with_bom(tmp_path, encoding):
    bom = codecs.BOM_UTF16_LE if encoding == "utf-16-le" else codecs.BOM_UTF16_BE
    path = write(tmp_path, bom + "Speed up search\r\n".encode(encoding))
    assert read_text(path) == ("Speed up search\n", True)


def test_line_endings_normalised(tmp_path):
    assert read_text(write(tmp_path, b"a\r\nb\rc\n")) == ("a\nb\nc\n", True)


def test_invalid_bytes_replaced(tmp_path):
    text, clean = read_text(write(tmp_path, b"Caf\xe9\n"))
    assert not clean
    assert text.startswith("Caf")


def test_supported_types(tmp_path):
    for name in ("a.TXT", "a.md", "a.pdf", "a.Docx"):
        assert is_supported(tmp_path / name)
    assert not is_supported(tmp_path / "a.doc")
    assert not is_supported(tmp_path / "README")


def test_read_file_unsupported(tmp_path):
    result = read_file(write(tmp_path, b"\x00", "photo.png"))
    assert not result.readable
    assert result.note == ".png files can't be read"
    no_extension = read_file(write(tmp_path, b"x", "README"))
    assert no_extension.note == "files without an extension can't be read"
