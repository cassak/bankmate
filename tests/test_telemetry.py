"""Трассировка: спаны узлов графа и вызовов LLM, перенос контекста через Kafka."""

import pytest
from langchain_core.language_models.fake_chat_models import (
    FakeListChatModel,
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from bankmate import telemetry
from bankmate.agent.graph import build_graph, run_stream
from bankmate.rag.store import Hit

_exporter = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(_exporter))
trace.set_tracer_provider(_provider)  # глобальный провайдер ставится один раз на процесс


@pytest.fixture
def spans(monkeypatch):
    monkeypatch.setattr(telemetry, "_enabled", True)
    _exporter.clear()
    return _exporter


def test_graph_nodes_and_llm_calls_become_spans(spans):
    hit = Hit(1, 10, "policy.md", None, "Gold: 1 000 000 ₸", 0.9)
    g = build_graph(FakeListChatModel(responses=['{"route": "rag", "query": "Лимит Gold"}']),
                    GenericFakeChatModel(messages=iter([AIMessage(content="1 000 000 ₸ [1]")])),
                    lambda q: [hit])  # fmt: skip
    with telemetry.tracer.start_as_current_span("request"):
        list(run_stream(g, "Лимит Gold?", []))

    finished = {s.name: s for s in spans.get_finished_spans()}
    assert {"node route", "node retrieve", "node generate"} <= finished.keys()
    assert finished["node route"].attributes["bankmate.route"] == "rag"
    assert finished["node retrieve"].attributes["bankmate.hits"] == 1
    llm = [s for s in finished.values() if s.name.startswith("chat ")]
    assert llm, "нет спанов вызовов LLM"
    # Всё — одна трасса, а вызов модели вложен в узел графа
    root = finished["request"]
    assert {s.context.trace_id for s in finished.values()} == {root.context.trace_id}
    node_ids = {finished[n].context.span_id for n in ("node route", "node generate")}
    assert all(s.parent.span_id in node_ids for s in llm)


def test_prompt_text_is_not_recorded(spans):
    g = build_graph(FakeListChatModel(responses=['{"route": "chat", "query": "x"}']),
                    GenericFakeChatModel(messages=iter([AIMessage(content="Здравствуйте")])),
                    lambda q: [])  # fmt: skip
    list(run_stream(g, "Карта 4400 4301 2345 6789", []))
    dump = str([dict(s.attributes) for s in spans.get_finished_spans()])
    assert "4400" not in dump


def test_kafka_headers_carry_trace_context(spans):
    with telemetry.tracer.start_as_current_span("upload") as span:
        headers = telemetry.kafka_headers()
    assert any(k == "traceparent" for k, _ in headers)
    ctx = telemetry.context_from_kafka(headers)
    with telemetry.tracer.start_as_current_span("process", context=ctx) as child:
        pass
    assert child.context.trace_id == span.context.trace_id


def test_disabled_tracing_adds_no_callbacks():
    assert telemetry.llm_callbacks() == []
