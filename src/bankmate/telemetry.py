"""Распределённая трассировка (OpenTelemetry → OTLP → Jaeger).

Один вопрос сотрудника — одна трасса через все сервисы:
  api (HTTP) → gRPC → agent (узлы LangGraph, вызовы LLM, SQL) → MCP (HTTP) → mcp-bank (SQL)
  api (загрузка) → Kafka (контекст в заголовках сообщения) → ingestion-worker → эмбеддинги, SQL

Включается переменной OTEL_EXPORTER_OTLP_ENDPOINT (например http://jaeger:4317); без неё
трассировка выключена и ничего не стоит.

Персональные данные в трассы не пишем: у LLM-вызовов — модель, токены и длительность, но не
текст промпта; у SQL — запрос без параметров.
"""

import functools
import logging
import os
from collections.abc import Callable
from typing import Any
from uuid import UUID

from opentelemetry import context, propagate, trace
from opentelemetry.trace import Status, StatusCode

log = logging.getLogger("bankmate.telemetry")
tracer = trace.get_tracer("bankmate")

_enabled = False


def enabled() -> bool:
    return _enabled


def setup(service: str) -> None:
    """Вызывается один раз при старте сервиса, до создания пулов БД, gRPC-каналов и т.п."""
    global _enabled
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    if _enabled or not endpoint:
        return
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.grpc import GrpcInstrumentorServer
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({
        "service.name": service,
        "service.namespace": "bankmate",
        "deployment.environment": os.environ.get("BANKMATE_ENV", "local"),
    })  # fmt: skip
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)

    PsycopgInstrumentor().instrument(enable_commenter=False)
    RedisInstrumentor().instrument()
    HTTPXClientInstrumentor().instrument()  # MCP-клиент и OpenAI-клиент ходят через httpx
    # gRPC-клиент — без автоинструментирования (см. agent/client.py::_trace)
    GrpcInstrumentorServer().instrument()
    _enabled = True
    log.info("tracing enabled: %s → %s", service, endpoint)


def instrument_fastapi(app) -> None:
    if _enabled:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, excluded_urls="health,static")


def instrument_asgi(app):
    """Для «голых» ASGI-приложений (MCP-сервер с Bearer-middleware)."""
    if not _enabled:
        return app
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

    return OpenTelemetryMiddleware(app)


def shutdown() -> None:
    provider = trace.get_tracer_provider()
    if hasattr(provider, "shutdown"):
        provider.shutdown()  # дослать накопленные спаны


# ---------- узлы графа ----------


def traced_node(name: str, fn: Callable) -> Callable:
    """Спан на каждый узел LangGraph: в Jaeger видно route → retrieve → generate и время каждого."""

    @functools.wraps(fn)
    def wrapper(state, *args, **kwargs):
        # interrupt() бросает GraphInterrupt — это остановка на подтверждение, не ошибка
        with tracer.start_as_current_span(f"node {name}", record_exception=False,
                                          set_status_on_exception=False) as span:  # fmt: skip
            span.set_attribute("langgraph.node", name)
            result = fn(state, *args, **kwargs)
            if isinstance(result, dict):
                for key in ("route", "lang"):
                    if isinstance(result.get(key), str):
                        span.set_attribute(f"bankmate.{key}", result[key])
                if isinstance(result.get("hits"), list):
                    span.set_attribute("bankmate.hits", len(result["hits"]))
            return result

    return wrapper


# ---------- вызовы LLM ----------


def llm_callbacks() -> list:
    return [LlmSpans()] if _enabled else []


def _handler_base():
    from langchain_core.callbacks import BaseCallbackHandler

    return BaseCallbackHandler


class LlmSpans(_handler_base()):
    """Спан на каждый вызов модели (семантика OpenTelemetry GenAI): модель, токены, время."""

    def __init__(self):
        self.spans: dict[UUID, Any] = {}

    def on_chat_model_start(self, serialized, messages, *, run_id, invocation_params=None,
                            **kwargs):  # fmt: skip
        params = invocation_params or {}
        model = params.get("model") or params.get("model_name") or "unknown"
        span = tracer.start_span(f"chat {model}", context=context.get_current())
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.request.model", str(model))
        span.set_attribute("gen_ai.system", str(params.get("_type", "openai")))
        if params.get("temperature") is not None:
            span.set_attribute("gen_ai.request.temperature", float(params["temperature"]))
        span.set_attribute("bankmate.messages", sum(len(m) for m in messages))
        self.spans[run_id] = span

    def on_llm_end(self, response, *, run_id, **kwargs):
        span = self.spans.pop(run_id, None)
        if span is None:
            return
        try:
            msg = response.generations[0][0].message
            usage = getattr(msg, "usage_metadata", None) or {}
            if usage:
                span.set_attribute("gen_ai.usage.input_tokens", usage.get("input_tokens", 0))
                span.set_attribute("gen_ai.usage.output_tokens", usage.get("output_tokens", 0))
            if getattr(msg, "tool_calls", None):
                span.set_attribute("bankmate.tool_calls", [c["name"] for c in msg.tool_calls])
        except (IndexError, AttributeError):
            pass
        span.end()

    def on_llm_error(self, error, *, run_id, **kwargs):
        span = self.spans.pop(run_id, None)
        if span is not None:
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            span.end()


# ---------- Kafka: контекст трассы в заголовках сообщения ----------


def kafka_headers() -> list[tuple[str, bytes]]:
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return [(k, v.encode()) for k, v in carrier.items()]


def context_from_kafka(headers) -> context.Context:
    carrier = {k: v.decode() for k, v in (headers or []) if v is not None}
    return propagate.extract(carrier)
