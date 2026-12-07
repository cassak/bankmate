import hashlib
from dataclasses import dataclass

from bankmate import llm
from bankmate.config import get_settings
from bankmate.rag import store
from bankmate.rag.chunker import chunk_pages
from bankmate.rag.parsers import parse


class EmptyDocumentError(ValueError):
    pass


@dataclass
class IngestResult:
    document_id: int
    filename: str
    chunks: int
    duplicate: bool


def ingest_file(filename: str, data: bytes) -> IngestResult:
    sha = hashlib.sha256(data).hexdigest()
    if (existing := store.find_by_sha(sha)) is not None:
        return IngestResult(existing, filename, 0, duplicate=True)

    s = get_settings()
    pages = parse(filename, data)
    chunks = chunk_pages(pages, s.chunk_size, s.chunk_overlap)
    if not chunks:
        raise EmptyDocumentError(
            f"В {filename} не найден текст (возможно, это скан без OCR)."
        )

    embeddings = llm.embed([c.content for c in chunks])
    page_count = max((p.number for p in pages if p.number), default=None)
    doc_id = store.add_document(filename, sha, page_count, chunks, embeddings)
    return IngestResult(doc_id, filename, len(chunks), duplicate=False)
