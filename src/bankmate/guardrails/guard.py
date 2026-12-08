"""Обёртка над чат-моделью: маскирование PII на входе и восстановление на выходе.

Граф вызывает модели через invoke / stream / bind / bind_tools — обёртка поддерживает их
все, поэтому включается одной строкой в get_graph() и не меняет узлы графа.
"""

import logging
from functools import lru_cache

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage

from bankmate.config import get_settings
from bankmate.guardrails.pii import StreamUnmasker, Vault, redact

log = logging.getLogger("bankmate.guardrails")


def _map_strings(value, fn):
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _map_strings(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_strings(v, fn) for v in value]
    return value


def mask_messages(messages, vault: Vault) -> list:
    out = []
    for m in messages:
        if isinstance(m, dict):
            out.append({**m, "content": _map_strings(m.get("content", ""), vault.mask)})
        elif isinstance(m, BaseMessage):
            update = {"content": _map_strings(m.content, vault.mask)}
            if isinstance(m, AIMessage) and m.tool_calls:
                update["tool_calls"] = [{**c, "args": _map_strings(c["args"], vault.mask)}
                                        for c in m.tool_calls]  # fmt: skip
            out.append(m.model_copy(update=update))
        else:
            out.append(m)
    return out


def unmask_message(msg, vault: Vault):
    if not isinstance(msg, AIMessage):
        return msg
    update = {"content": _map_strings(msg.content, vault.unmask)}
    if msg.tool_calls:  # аргументы действий — реальные значения (номер карты в причине и т.п.)
        update["tool_calls"] = [{**c, "args": _map_strings(c["args"], vault.unmask)}
                                for c in msg.tool_calls]  # fmt: skip
    return msg.model_copy(update=update)


class PiiGuardedModel:
    def __init__(self, model):
        self.model = model

    def bind(self, **kwargs):
        return PiiGuardedModel(self.model.bind(**kwargs))

    def bind_tools(self, tools, **kwargs):
        return PiiGuardedModel(self.model.bind_tools(tools, **kwargs))

    def invoke(self, messages, *args, **kwargs):
        vault = Vault()
        masked = mask_messages(messages, vault)
        if vault.by_label:
            log.info("PII masked before LLM call: %s", sorted(vault.counters.items()))
        return unmask_message(self.model.invoke(masked, *args, **kwargs), vault)

    def stream(self, messages, *args, **kwargs):
        vault = Vault()
        unmasker = StreamUnmasker(vault)
        for chunk in self.model.stream(mask_messages(messages, vault), *args, **kwargs):
            yield chunk.model_copy(update={"content": unmasker.feed(str(chunk.content))})
        if tail := unmasker.flush():
            yield AIMessageChunk(content=tail)


EXTERNAL_PROVIDERS = ("openai", "azure")


def masking_enabled(provider: str | None = None) -> bool:
    """auto: маскируем для внешних провайдеров; локальная модель (Ollama, свой vLLM) —
    данные и так не покидают периметр банка."""
    s = get_settings()
    if s.pii_masking == "auto":
        return (provider or s.llm_provider) in EXTERNAL_PROVIDERS
    return s.pii_masking == "on"


def embed_masking_enabled() -> bool:
    """Эмбеддинги могут идти к другому провайдеру, чем чат (EMBED_PROVIDER)."""
    s = get_settings()
    return masking_enabled(s.embed_provider or s.llm_provider)


@lru_cache
def install_log_redaction() -> None:
    """PII не попадает в логи ни одного сервиса: маскирование при создании записи."""
    factory = logging.getLogRecordFactory()

    def make(*args, **kwargs):
        record = factory(*args, **kwargs)
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            return record
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, ()
        return record

    logging.setLogRecordFactory(make)
