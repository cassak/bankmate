import json
from contextlib import contextmanager

import fakeredis
import pytest

from bankmate.ingestion import jobs, worker
from bankmate.ingestion.jobs import DLQ_TOPIC, Job, JobStore, UploadEvent
from bankmate.rag.parsers import UnsupportedFileError


class FakeDlq:
    def __init__(self):
        self.messages = []

    def publish(self, topic, key, value):
        self.messages.append((topic, json.loads(value)))


@pytest.fixture
def blobs(monkeypatch):
    stored = {"b1": b"file-bytes"}

    @contextmanager
    def connection():
        yield None

    monkeypatch.setattr(worker.db, "get_pool", lambda: type("P", (), {"connection": staticmethod(connection)}))
    monkeypatch.setattr(jobs, "get_blob", lambda conn, blob_id: stored.get(blob_id))
    monkeypatch.setattr(jobs, "delete_blob", lambda conn, blob_id: stored.pop(blob_id, None))
    return stored


def _setup(processor):
    store = JobStore(fakeredis.FakeRedis(decode_responses=True))
    store.save(Job("j1", "document", "a.pdf"))
    dlq = FakeDlq()
    sleeps = []
    w = worker.Worker(store, dlq, processor=processor, sleep=sleeps.append)
    return w, store, dlq, sleeps


EVENT = UploadEvent("j1", "document", "b1", "a.pdf", 10).to_bytes()


def test_success_marks_done_and_drops_blob(blobs):
    w, store, dlq, _ = _setup(lambda event, data: {"chunks": 3, "data": data.decode()})
    assert w.handle(EVENT) == "done"
    job = store.get("j1")
    assert job.status == "done" and job.result == {"chunks": 3, "data": "file-bytes"}
    assert "b1" not in blobs and dlq.messages == []


def test_bad_file_fails_without_retry(blobs):
    calls = []

    def processor(event, data):
        calls.append(1)
        raise UnsupportedFileError("Формат .exe не поддерживается")

    w, store, dlq, sleeps = _setup(processor)
    assert w.handle(EVENT) == "failed"
    assert len(calls) == 1 and sleeps == [] and dlq.messages == []
    assert "exe" in store.get("j1").error


def test_transient_error_is_retried(blobs):
    attempts = []

    def processor(event, data):
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("embeddings server is down")
        return {"chunks": 1}

    w, store, _, sleeps = _setup(processor)
    assert w.handle(EVENT) == "done"
    assert store.get("j1").attempts == 3 and len(sleeps) == 2


def test_exhausted_retries_go_to_dlq_and_keep_file(blobs):
    def processor(event, data):
        raise ConnectionError("db is down")

    w, _, dlq, _ = _setup(processor)
    assert w.handle(EVENT) == "failed"
    topic, payload = dlq.messages[0]
    assert topic == DLQ_TOPIC and "db is down" in payload["error"] and payload["attempts"] == 3
    assert json.loads(payload["event"])["job_id"] == "j1"
    assert "b1" in blobs  # файл сохранён для повторной обработки


def test_malformed_message_goes_to_dlq(blobs):
    w, _, dlq, _ = _setup(lambda e, d: {})
    assert w.handle(b"not json") == "failed"
    assert "malformed" in dlq.messages[0][1]["error"]


def test_redelivery_after_success_does_nothing(blobs):
    calls = []
    w, _, _, _ = _setup(lambda e, d: calls.append(1) or {"chunks": 1})
    w.handle(EVENT)
    assert w.handle(EVENT) == "done"  # файла уже нет, задача выполнена — не обрабатываем снова
    assert len(calls) == 1


def test_event_schema_ignores_unknown_fields():
    raw = json.dumps({"job_id": "j", "kind": "dataset", "blob_id": "b", "filename": "x.csv",
                      "size": 1, "version": 2, "new_field": True}).encode()  # fmt: skip
    assert UploadEvent.from_bytes(raw).kind == "dataset"
