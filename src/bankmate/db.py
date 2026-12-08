from functools import lru_cache

import psycopg
from pgvector.psycopg import register_vector
from psycopg_pool import ConnectionPool

from bankmate.config import get_settings

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    id          BIGSERIAL PRIMARY KEY,
    filename    TEXT NOT NULL,
    sha256      TEXT NOT NULL UNIQUE,
    pages       INT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chunks (
    id           BIGSERIAL PRIMARY KEY,
    document_id  BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index  INT NOT NULL,
    page         INT,
    content      TEXT NOT NULL,
    embedding    vector({dim}) NOT NULL,
    tsv          tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED
);

-- Очередь загрузки (Kafka): файл лежит здесь, в сообщении — только ссылка (claim check)
CREATE TABLE IF NOT EXISTS ingestion_blobs (
    id          UUID PRIMARY KEY,
    filename    TEXT NOT NULL,
    data        BYTEA NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Выполненные задачи: идемпотентный обработчик при повторной доставке сообщения
CREATE TABLE IF NOT EXISTS ingestion_done (
    job_id      TEXT PRIMARY KEY,
    result      JSONB NOT NULL,
    done_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS chunks_tsv_idx ON chunks USING gin (tsv);
CREATE INDEX IF NOT EXISTS chunks_document_idx ON chunks (document_id);
"""


def init_schema() -> None:
    from bankmate.auth import store as auth_store
    from bankmate.genbi.catalog import ensure_reader_role
    from bankmate.mcp_bank.core import ensure_core_role

    s = get_settings()
    with psycopg.connect(s.database_url, autocommit=True) as conn:
        conn.execute(SCHEMA.format(dim=s.embed_dim))
        ensure_reader_role(conn)  # роль для SQL, сгенерированного GenBI
        ensure_core_role(conn, s.mcp_core_password)  # роль MCP-сервера
        auth_store.init(conn)  # пользователи и журнал аудита
        if s.demo_password:
            auth_store.seed_demo_users(conn, s.demo_password)


@lru_cache
def get_pool() -> ConnectionPool:
    pool = ConnectionPool(
        get_settings().database_url,
        min_size=1,
        max_size=10,
        configure=register_vector,
        open=False,
    )
    pool.open(wait=True)
    return pool
