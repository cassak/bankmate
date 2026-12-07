import io
from pathlib import Path

import pytest
from docx import Document

from bankmate.rag.parsers import UnsupportedFileError, parse

SAMPLES = Path(__file__).resolve().parent.parent / "data" / "samples"


def test_markdown_and_txt():
    [page] = parse("a.md", "# Заголовок\n\nТекст".encode())
    assert page.number is None
    assert "Заголовок" in page.text
    assert parse("b.TXT", b"hello")[0].text == "hello"


def test_docx_paragraphs_and_tables():
    doc = Document()
    doc.add_paragraph("Лимит перевода")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "ИП"
    table.rows[0].cells[1].text = "5 000 000 ₸"
    buf = io.BytesIO()
    doc.save(buf)

    [page] = parse("policy.docx", buf.getvalue())
    assert "Лимит перевода" in page.text
    assert "ИП | 5 000 000 ₸" in page.text


def test_unsupported_extension():
    with pytest.raises(UnsupportedFileError):
        parse("image.png", b"\x89PNG")


def test_blank_pages_are_dropped():
    assert parse("empty.txt", b"   \n ") == []


def test_sample_policy_is_parseable():
    for f in SAMPLES.glob("*.md"):
        assert parse(f.name, f.read_bytes())
