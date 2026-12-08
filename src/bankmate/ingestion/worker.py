"""ingestion-worker: обработчик загрузок из Kafka.

    python -m bankmate.ingestion.worker

- consumer group: несколько реплик делят партиции топиков между собой;
- offset коммитится вручную ПОСЛЕ обработки (at-least-once): если воркер упадёт посреди
  файла, сообщение обработает следующая реплика; дублей не будет — обработка идемпотентна;
- временные ошибки (БД, сервер эмбеддингов) — до 3 попыток с паузой; ошибки в самом файле —
  сразу «failed»; не обработанное за все попытки уходит в DLQ (bankmate.ingestion.dlq)
  вместе с причиной, файл сохраняется для повторной обработки.
"""

import json
import logging
import signal
import time

from confluent_kafka import Consumer, KafkaError
from opentelemetry.trace import SpanKind

from bankmate import db, telemetry
from bankmate.config import get_settings
from bankmate.guardrails.guard import install_log_redaction
from bankmate.ingestion import jobs
from bankmate.ingestion.jobs import DLQ_TOPIC, TOPICS, Job, UploadEvent
from bankmate.ingestion.kafka import Publisher, ensure_topics
from bankmate.ingestion.processor import PERMANENT_ERRORS, process

log = logging.getLogger("bankmate.ingestion.worker")

GROUP_ID = "bankmate-ingestion"
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (2, 5)
DONE_RETENTION = "7 days"


class Worker:
    def __init__(self, store: jobs.JobStore, dlq: Publisher, processor=process, sleep=time.sleep):
        self.jobs = store
        self.dlq = dlq
        self.process = processor
        self.sleep = sleep

    def handle(self, raw: bytes) -> str:
        """Обрабатывает одно сообщение; возвращает итоговый статус задачи."""
        try:
            event = UploadEvent.from_bytes(raw)
        except (ValueError, TypeError, KeyError) as e:
            self._to_dlq(raw, f"malformed event: {e}", attempts=0)
            return "failed"

        job = self.jobs.get(event.job_id) or Job(event.job_id, event.kind, event.filename)
        with db.get_pool().connection() as conn:
            data = jobs.get_blob(conn, event.blob_id)
        if data is None:  # файл уже удалён — значит, задача выполнена раньше (повтор)
            if job.status != "done":
                self._fail(job, "Файл задачи не найден")
            return job.status

        error = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            job.status, job.attempts = "processing", attempt
            self.jobs.save(job)
            try:
                result = self.process(event, data)
            except PERMANENT_ERRORS as e:
                self._fail(job, str(e))
                self._drop_blob(event.blob_id)
                return "failed"
            except Exception as e:  # noqa: BLE001 — временная ошибка: повторяем
                error = f"{type(e).__name__}: {e}"
                log.warning("job %s attempt %d failed: %s", event.job_id, attempt, error)
                if attempt < MAX_ATTEMPTS:
                    self.sleep(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS)) - 1])
                continue
            job.status, job.result, job.error = "done", result, None
            self.jobs.save(job)
            self._drop_blob(event.blob_id)
            log.info("job %s done: %s", event.job_id, result)
            return "done"

        self._to_dlq(raw, error, attempts=MAX_ATTEMPTS)
        self._fail(job, f"Не удалось обработать после {MAX_ATTEMPTS} попыток: {error}")
        return "failed"

    def _fail(self, job: Job, error: str) -> None:
        job.status, job.error = "failed", error
        self.jobs.save(job)
        log.warning("job %s failed: %s", job.job_id, error)

    def _drop_blob(self, blob_id: str) -> None:
        with db.get_pool().connection() as conn:
            jobs.delete_blob(conn, blob_id)

    def _to_dlq(self, raw: bytes, error: str, attempts: int) -> None:
        payload = {"error": error, "attempts": attempts, "event": raw.decode(errors="replace")}
        self.dlq.publish(DLQ_TOPIC, key="dlq", value=json.dumps(payload, ensure_ascii=False).encode())


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    install_log_redaction()  # PII в логи не попадает
    telemetry.setup("ingestion-worker")
    bootstrap = get_settings().kafka_bootstrap
    if not bootstrap:
        raise SystemExit("KAFKA_BOOTSTRAP is not set")
    ensure_topics(bootstrap)
    db.init_schema()
    with db.get_pool().connection() as conn:
        # отметки нужны, пока сообщение может прийти повторно: неделя — с большим запасом
        conn.execute(f"DELETE FROM ingestion_done WHERE done_at < now() - interval '{DONE_RETENTION}'")
    worker = Worker(jobs.get_jobs(), Publisher(bootstrap, "bankmate-ingestion-dlq"))
    consumer = Consumer({
        "bootstrap.servers": bootstrap,
        "group.id": GROUP_ID,
        "enable.auto.commit": False,
        "auto.offset.reset": "earliest",
        # большой PDF индексируется минуты: не считать воркер «зависшим» раньше времени
        "max.poll.interval.ms": 15 * 60 * 1000,
    })  # fmt: skip
    consumer.subscribe(list(TOPICS.values()))
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("ingestion-worker consuming %s", list(TOPICS.values()))
    try:
        while running:
            msg = consumer.poll(1.0)
            if msg is None:
                continue
            if msg.error():
                if msg.error().code() != KafkaError._PARTITION_EOF:
                    log.error("kafka error: %s", msg.error())
                continue
            parent = telemetry.context_from_kafka(msg.headers())
            with telemetry.tracer.start_as_current_span(
                f"process {msg.topic()}", context=parent, kind=SpanKind.CONSUMER,
                attributes={"messaging.system": "kafka", "messaging.destination.name": msg.topic(),
                            "messaging.kafka.partition": msg.partition(),
                            "messaging.kafka.offset": msg.offset()},
            ) as span:  # fmt: skip
                span.set_attribute("bankmate.job_status", worker.handle(msg.value()))
            consumer.commit(message=msg, asynchronous=False)
    finally:
        consumer.close()  # отдаём партиции группе сразу, а не по таймауту сессии
        telemetry.shutdown()
        log.info("ingestion-worker stopped")


if __name__ == "__main__":
    run()


def replay_dlq(bootstrap: str, idle_seconds: float = 5.0) -> int:
    """Повторная обработка: события из DLQ возвращаются в исходные топики.

    Запускать после устранения причины (например, поднят сервер эмбеддингов). Файлы задач,
    упавших на временных ошибках, сохранены в ingestion_blobs, поэтому повтор возможен.
    """
    consumer = Consumer({
        "bootstrap.servers": bootstrap,
        "group.id": "bankmate-dlq-replay",
        "enable.auto.commit": False,
        "auto.offset.reset": "earliest",
    })  # fmt: skip
    consumer.subscribe([DLQ_TOPIC])
    publisher = Publisher(bootstrap, "bankmate-dlq-replay")
    store = jobs.get_jobs()
    replayed, idle_since = 0, time.monotonic()
    try:
        while time.monotonic() - idle_since < idle_seconds:
            msg = consumer.poll(1.0)
            if msg is None or msg.error():
                continue
            idle_since = time.monotonic()
            try:
                raw = json.loads(msg.value())["event"].encode()
                event = UploadEvent.from_bytes(raw)
            except (ValueError, KeyError, TypeError):
                log.warning("skipping unreadable DLQ message")  # битое событие не повторить
            else:
                publisher.publish(TOPICS[event.kind], key=event.job_id, value=raw)
                store.update(event.job_id, status="queued", error=None, attempts=0)
                replayed += 1
            consumer.commit(message=msg, asynchronous=False)
    finally:
        consumer.close()
    return replayed
