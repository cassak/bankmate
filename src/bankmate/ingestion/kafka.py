"""Kafka (Redpanda локально): продюсер шлюза и создание топиков."""

import logging
import threading
from functools import lru_cache

from confluent_kafka import KafkaException, Producer
from confluent_kafka.admin import AdminClient, NewTopic

from bankmate import telemetry
from bankmate.config import get_settings
from bankmate.ingestion.jobs import DLQ_TOPIC, TOPICS

log = logging.getLogger("bankmate.kafka")

PARTITIONS = 3  # до трёх реплик воркера обрабатывают загрузки параллельно
PUBLISH_TIMEOUT = 15


class PublishError(RuntimeError):
    pass


def ensure_topics(bootstrap: str) -> None:
    admin = AdminClient({"bootstrap.servers": bootstrap})
    existing = set(admin.list_topics(timeout=10).topics)
    wanted = [NewTopic(t, num_partitions=PARTITIONS, replication_factor=1)
              for t in TOPICS.values() if t not in existing]  # fmt: skip
    if DLQ_TOPIC not in existing:
        wanted.append(NewTopic(DLQ_TOPIC, num_partitions=1, replication_factor=1))
    for topic, future in admin.create_topics(wanted).items() if wanted else []:
        try:
            future.result()
            log.info("created topic %s", topic)
        except KafkaException as e:
            if "TOPIC_ALREADY_EXISTS" not in str(e):
                raise


class Publisher:
    """Синхронная публикация: шлюз отвечает 202, только когда брокер подтвердил запись."""

    def __init__(self, bootstrap: str, client_id: str):
        self.producer = Producer({
            "bootstrap.servers": bootstrap,
            "client.id": client_id,
            "acks": "all",
            "enable.idempotence": True,  # ретраи продюсера не создают дублей в топике
            "message.timeout.ms": PUBLISH_TIMEOUT * 1000,
        })  # fmt: skip
        self._lock = threading.Lock()

    def publish(self, topic: str, key: str, value: bytes) -> None:
        errors: list[str] = []

        def on_delivery(err, _msg):
            if err is not None:
                errors.append(str(err))

        with self._lock:  # flush ждёт все сообщения продюсера — сериализуем публикации
            # контекст трассы едет в заголовках: обработка в воркере — продолжение той же трассы
            self.producer.produce(topic, key=key.encode(), value=value, on_delivery=on_delivery,
                                  headers=telemetry.kafka_headers())  # fmt: skip
            remaining = self.producer.flush(PUBLISH_TIMEOUT)
        if remaining or errors:
            raise PublishError(errors[0] if errors else "Kafka did not acknowledge the message")


@lru_cache
def get_publisher() -> Publisher | None:
    bootstrap = get_settings().kafka_bootstrap
    if not bootstrap:
        return None
    ensure_topics(bootstrap)
    return Publisher(bootstrap, "bankmate-gateway")
