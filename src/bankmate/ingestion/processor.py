"""Обработка одного загруженного файла — общая для воркера Kafka и синхронного режима."""

import logging

from psycopg.types.json import Jsonb

from bankmate import db
from bankmate.genbi import uploads
from bankmate.ingestion.jobs import UploadEvent, done_result
from bankmate.rag.ingest import EmptyDocumentError, ingest_file
from bankmate.rag.parsers import UnsupportedFileError

log = logging.getLogger("bankmate.ingestion")

# Ошибки в самом файле: повтор не поможет, сразу «failed» с понятным текстом
PERMANENT_ERRORS = (UnsupportedFileError, EmptyDocumentError, uploads.DatasetError)


def process(event: UploadEvent, data: bytes) -> dict:
    """Идемпотентно: повторная доставка того же события вернёт уже готовый результат."""
    with db.get_pool().connection() as conn:
        if (done := done_result(conn, event.job_id)) is not None:
            log.info("job %s already processed, skipping", event.job_id)
            return done
        if event.kind == "dataset":
            # отметка о выполнении — в одной транзакции с таблицей (см. load_dataset)
            return uploads.load_dataset(conn, event.filename, data, job_id=event.job_id).__dict__

    # Документ: повтор и так безопасен (дедупликация по SHA-256), отметка — для
    # одинакового ответа при повторной доставке
    result = ingest_file(event.filename, data).__dict__
    with db.get_pool().connection() as conn:
        conn.execute(
            "INSERT INTO ingestion_done (job_id, result) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (event.job_id, Jsonb(result)),
        )
    return result
