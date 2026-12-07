"""Извлечение текста из PDF / DOCX / MD / TXT с сохранением номеров страниц (для цитат)."""

import io
from dataclasses import dataclass
from pathlib import PurePath

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".md", ".txt"}


class UnsupportedFileError(ValueError):
    pass


@dataclass
class Page:
    number: int | None  # None — у формата нет страниц (docx/md/txt)
    text: str


def parse(filename: str, data: bytes) -> list[Page]:
    ext = PurePath(filename).suffix.lower()
    if ext == ".pdf":
        pages = _parse_pdf(data)
    elif ext == ".docx":
        pages = _parse_docx(data)
    elif ext in {".md", ".txt"}:
        pages = [Page(None, data.decode("utf-8", errors="replace"))]
    else:
        raise UnsupportedFileError(
            f"Формат {ext or '(без расширения)'} не поддерживается. "
            f"Поддерживаются: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )
    return [p for p in pages if p.text.strip()]


def _parse_pdf(data: bytes) -> list[Page]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return [Page(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]


def _parse_docx(data: bytes) -> list[Page]:
    from docx import Document

    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return [Page(None, "\n".join(parts))]
