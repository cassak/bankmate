"""Как шлюз (FastAPI) обращается к агенту.

- GrpcAgent — агент в отдельном сервисе (agent-service), вызов по gRPC со стримингом событий;
- LocalAgent — тот же граф в процессе шлюза (тесты, запуск без микросервисов).

Оба отдают одинаковые события: данные проходят через JSON, поэтому шлюз не зависит от того,
где выполняется граф (Hit и прочие dataclass становятся словарями в обоих режимах).
"""

import dataclasses
import json
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Protocol

from opentelemetry import propagate

from bankmate import tls
from bankmate.agent.graph import AgentEvent

CHAT_TIMEOUT = 600  # с: ответ на казахском со сменой модели в Ollama — до минуты и больше


def _default(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def to_json(data) -> str:
    return json.dumps(data, default=_default, ensure_ascii=False)


class AgentUnavailableError(RuntimeError):
    pass


class Agent(Protocol):
    def chat(
        self, question: str, history: list[dict], thread_id: str | None = None, actor: str = ""
    ) -> Iterator[AgentEvent]: ...

    def resume(self, thread_id: str, approved: bool, actor: str = "") -> Iterator[AgentEvent]: ...


def _plain(history: list[dict]) -> list[dict]:
    """Агенту нужны только роль и текст; источники, таблицы и вызовы остаются в шлюзе."""
    return [{"role": m["role"], "content": m["content"]} for m in history]


class LocalAgent:
    def __init__(self, graph=None):
        self._graph = graph

    @property
    def graph(self):
        if self._graph is None:
            from bankmate.agent.graph import get_graph

            self._graph = get_graph()
        return self._graph

    def _roundtrip(self, events: Iterator[AgentEvent]) -> Iterator[AgentEvent]:
        for ev in events:
            yield AgentEvent(ev.type, json.loads(to_json(ev.data)))

    def chat(self, question, history, thread_id=None, actor=""):
        from bankmate.agent.graph import run_stream

        events = run_stream(self.graph, question, _plain(history), thread_id, actor=actor)
        return self._roundtrip(events)

    def resume(self, thread_id, approved, actor=""):
        from bankmate.agent.graph import resume_stream

        return self._roundtrip(resume_stream(self.graph, thread_id, approved, actor=actor))


def _trace() -> list[tuple[str, str]]:
    """Контекст трассы в метаданных gRPC (traceparent): agent продолжает трассу шлюза.

    Вручную, а не через GrpcInstrumentorClient: тот оборачивает стрим в генератор без
    .cancel(), и обрыв соединения клиентом перестал бы останавливать граф на агенте.
    """
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return list(carrier.items())


class GrpcAgent:
    def __init__(self, target: str, timeout: float = CHAT_TIMEOUT):
        import grpc

        from bankmate.rpc import agent_pb2_grpc

        self.target = target
        self.timeout = timeout
        # keepalive: долгие ответы LLM не должны рвать соединение на прокси/балансировщике
        options = [("grpc.keepalive_time_ms", 30_000)]
        files = tls.tls_files()
        self.channel = (
            grpc.secure_channel(target, tls.grpc_channel_credentials(files), options=options)
            if files
            else grpc.insecure_channel(target, options=options)
        )
        self.stub = agent_pb2_grpc.AgentServiceStub(self.channel)

    def _events(self, call) -> Iterator[AgentEvent]:
        import grpc

        try:
            for msg in call:
                yield AgentEvent(msg.type, json.loads(msg.data_json) if msg.data_json else None)
        except grpc.RpcError as e:
            code = e.code()
            if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                raise AgentUnavailableError(f"agent-service: {code.name}") from e
            raise RuntimeError(f"agent-service: {code.name}: {e.details()}") from e
        finally:
            call.cancel()  # клиент ушёл раньше конца стрима — останавливаем граф на сервере

    def chat(self, question, history, thread_id=None, actor=""):
        from bankmate.rpc import agent_pb2

        request = agent_pb2.ChatRequest(
            question=question,
            history=[agent_pb2.HistoryMessage(**m) for m in _plain(history)],
            thread_id=thread_id or "",
            actor=actor,
        )
        return self._events(self.stub.Chat(request, timeout=self.timeout, metadata=_trace()))

    def resume(self, thread_id, approved, actor=""):
        from bankmate.rpc import agent_pb2

        request = agent_pb2.ResumeRequest(thread_id=thread_id, approved=approved, actor=actor)
        return self._events(self.stub.Resume(request, timeout=self.timeout, metadata=_trace()))


@lru_cache
def get_agent() -> Agent:
    from bankmate.config import get_settings

    target = get_settings().agent_grpc_url
    return GrpcAgent(target) if target else LocalAgent()
