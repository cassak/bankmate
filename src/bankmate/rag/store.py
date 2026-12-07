"""Хранилище документов и чанков в PostgreSQL + pgvector. Гибридный поиск: вектор + full-text, RRF."""

from dataclasses import dataclass
from datetime import datetime

import numpy as np

from bankmate.db import get_pool
from bankmate.rag.chunker import Chunk

RRF_K = 60
CANDIDATES = 30


@dataclass
class DocumentInfo:
    id: int
    filename: str
    pages: int | None
    chunks: int
    created_at: datetime


@dataclass
class Hit:
    chunk_id: int
    document_id: int
    filename: str
    page: int | None
    content: str
    score: float


def find_by_sha(sha256: str) -> int | None:
    with get_pool().connection() as conn:
        row = conn.execute("SELECT id FROM documents WHERE sha256 = %s", (sha256,)).fetchone()
    return row[0] if row else None


def add_document(
    filename: str,
    sha256: str,
    pages: int | None,
    chunks: list[Chunk],
    embeddings: list[list[float]],
) -> int:
    with get_pool().connection() as conn, conn.transaction():
        doc_id = conn.execute(
            "INSERT INTO documents (filename, sha256, pages) VALUES (%s, %s, %s) RETURNING id",
            (filename, sha256, pages),
        ).fetchone()[0]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO chunks (document_id, chunk_index, page, content, embedding) "
                "VALUES (%s, %s, %s, %s, %s)",
                [
                    (doc_id, c.index, c.page, c.content, np.asarray(e, dtype=np.float32))
                    for c, e in zip(chunks, embeddings, strict=True)
                ],
            )
    return doc_id


def list_documents() -> list[DocumentInfo]:
    with get_pool().connection() as conn:
        rows = conn.execute(
            """
            SELECT d.id, d.filename, d.pages, count(c.id), d.created_at
            FROM documents d LEFT JOIN chunks c ON c.document_id = d.id
            GROUP BY d.id ORDER BY d.created_at DESC
            """
        ).fetchall()
    return [DocumentInfo(*r) for r in rows]


def delete_document(doc_id: int) -> bool:
    with get_pool().connection() as conn:
        return conn.execute("DELETE FROM documents WHERE id = %s", (doc_id,)).rowcount > 0


def hybrid_search(query: str, query_embedding: list[float], k: int) -> list[Hit]:
    """Reciprocal Rank Fusion двух ранжирований: косинусная близость и ts_rank по ключевым словам.

    Ключевые слова помогают на номерах статей, кодах и терминах ("LCR", "п. 4.2"),
    где эмбеддинги часто промахиваются.
    """
    sql = """
    WITH vec AS (
        SELECT id, row_number() OVER (ORDER BY embedding <=> %(emb)s) AS r
        FROM chunks ORDER BY embedding <=> %(emb)s LIMIT %(n)s
    ),
    kw AS (
        SELECT c.id, row_number() OVER (ORDER BY ts_rank_cd(c.tsv, q) DESC) AS r
        FROM chunks c, websearch_to_tsquery('simple', %(q)s) q
        WHERE c.tsv @@ q
        ORDER BY ts_rank_cd(c.tsv, q) DESC LIMIT %(n)s
    ),
    fused AS (
        SELECT id, sum(1.0 / (%(rrf)s + r)) AS score
        FROM (SELECT * FROM vec UNION ALL SELECT * FROM kw) u
        GROUP BY id
    )
    SELECT c.id, c.document_id, d.filename, c.page, c.content, f.score
    FROM fused f
    JOIN chunks c ON c.id = f.id
    JOIN documents d ON d.id = c.document_id
    ORDER BY f.score DESC
    LIMIT %(k)s
    """
    params = {
        "emb": np.asarray(query_embedding, dtype=np.float32),
        "q": query,
        "n": CANDIDATES,
        "rrf": RRF_K,
        "k": k,
    }
    with get_pool().connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [Hit(*r) for r in rows]
