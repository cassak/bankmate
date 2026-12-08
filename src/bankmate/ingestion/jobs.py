"""Задачи загрузки: событие Kafka, хранилище файлов (claim check) и статусы в Redis.

Поток: шлюз кладёт файл в PostgreSQL (ingestion_blobs), публикует в Kafka событие со
ссылкой на файл и сразу отвечает 202 + job_id. Обработчик (ingestion-worker) читает событие,
парсит/индексирует файл и обновляет статус задачи, который веб-чат опрашивает по
GET /jobs/{id}. В сообщении — только ссылка: файлы до 50 МБ не помещаются в лимит
сообщения Kafka (1 МБ по умолчанию) и не должны храниться в логе топика.
"""

import json
import time
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Literal
from uuid import UUID, uuid4

import psycopg
import redis

from bankmate.config import get_settings

Kind = Literal["document", "dataset"]
Status = Literal["queued", "processing", "done", "failed"]

TOPICS: dict[str, str] = {
    "document": "bankmate.documents.uploaded",
    "dataset": "bankmate.datasets.uploaded",
}
DLQ_TOPIC = "bankmate.ingestion.dlq"
JOB_TTL = 24 * 3600


@dataclass
class UploadEvent:
    """Сообщение в Kafka (JSON). Ключ сообщения — job_id."""

    job_id: str
    kind: Kind
    blob_id: str
    filename: str
    size: int
    version: int = 1  # версия схемы события: потребители могут обрабатывать старые и новые

    def to_bytes(self) -> bytes:
        return json.dumps(asdict(self), ensure_ascii=False).encode()

    @classmethod
    def from_bytes(cls, raw: bytes) -> "UploadEvent":
        data = json.loads(raw)
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


@dataclass
class Job:
    job_id: str
    kind: Kind
    filename: str
    status: Status = "queued"
    result: dict | None = None
    error: str | None = None
    attempts: int = 0
    owner: str = ""  # кто загрузил: статус задачи виден только ему
    updated_at: float = field(default_factory=time.time)


class JobStore:
    def __init__(self, client: redis.Redis):
        self.r = client

    @staticmethod
    def _key(job_id: str) -> str:
        return f"bankmate:job:{job_id}"

    def save(self, job: Job) -> Job:
        job.updated_at = time.time()
        self.r.set(self._key(job.job_id), json.dumps(asdict(job), ensure_ascii=False), ex=JOB_TTL)
        return job

    def get(self, job_id: str) -> Job | None:
        raw = self.r.get(self._key(job_id))
        return Job(**json.loads(raw)) if raw else None

    def update(self, job_id: str, **changes) -> Job | None:
        job = self.get(job_id)
        if job is None:
            return None
        for k, v in changes.items():
            setattr(job, k, v)
        return self.save(job)


@lru_cache
def get_jobs() -> JobStore:
    return JobStore(redis.Redis.from_url(get_settings().redis_url, decode_responses=True))


# ---------- файлы (claim check) ----------


def put_blob(conn: psycopg.Connection, filename: str, data: bytes) -> str:
    blob_id = str(uuid4())
    conn.execute(
        "INSERT INTO ingestion_blobs (id, filename, data) VALUES (%s, %s, %s)",
        (blob_id, filename, data),
    )
    return blob_id


def get_blob(conn: psycopg.Connection, blob_id: str) -> bytes | None:
    row = conn.execute("SELECT data FROM ingestion_blobs WHERE id = %s", (UUID(blob_id),)).fetchone()
    return bytes(row[0]) if row else None


def delete_blob(conn: psycopg.Connection, blob_id: str) -> None:
    conn.execute("DELETE FROM ingestion_blobs WHERE id = %s", (UUID(blob_id),))


def done_result(conn: psycopg.Connection, job_id: str) -> dict | None:
    row = conn.execute("SELECT result FROM ingestion_done WHERE job_id = %s", (job_id,)).fetchone()
    return row[0] if row else None
