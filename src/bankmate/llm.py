"""Провайдер-абстракция LLM: Ollama / OpenAI / Azure OpenAI.

- Чат-модель — LangChain (ChatOpenAI / AzureChatOpenAI), чтобы работать внутри LangGraph
  и стримить токены через graph.stream(stream_mode="messages").
- Эмбеддинги — напрямую OpenAI SDK (Ollama, vLLM, Hugging Face TEI и OpenAI отдают
  OpenAI-совместимый /v1/embeddings); провайдер эмбеддингов настраивается отдельно от чата.
"""

from dataclasses import dataclass
from functools import lru_cache

from langchain_core.language_models import BaseChatModel
from langchain_openai import AzureChatOpenAI, ChatOpenAI
from openai import AzureOpenAI, OpenAI

from bankmate.config import get_settings


@dataclass(frozen=True)
class Endpoint:
    provider: str
    base_url: str
    api_key: str


def chat_endpoint() -> Endpoint:
    s = get_settings()
    return Endpoint(s.llm_provider, s.llm_base_url, s.llm_api_key)


def embed_endpoint() -> Endpoint:
    """Эмбеддинги — свой провайдер, если задан; иначе тот же, что у чата."""
    s = get_settings()
    return Endpoint(
        s.embed_provider or s.llm_provider,
        s.embed_base_url or s.llm_base_url,
        s.embed_api_key or s.llm_api_key,
    )


def make_client(ep: Endpoint) -> OpenAI:
    """OpenAI SDK для любого провайдера: Ollama, vLLM, TEI и OpenAI говорят на одном API,
    Azure отличается только аутентификацией и версией API."""
    if ep.provider == "azure":
        return AzureOpenAI(
            azure_endpoint=ep.base_url,
            api_key=ep.api_key,
            api_version=get_settings().azure_api_version,
        )
    return OpenAI(base_url=ep.base_url, api_key=ep.api_key, timeout=300)


@lru_cache
def get_embed_client() -> OpenAI:
    return make_client(embed_endpoint())


def get_chat_model(model: str | None = None) -> BaseChatModel:
    """Одна модель — один объект: get_chat_model() и get_chat_model("<LLM_MODEL>") совпадают
    (граф сравнивает модели по identity, например, чтобы не брать резервом ту же модель)."""
    return _chat_model(model or get_settings().llm_model)


@lru_cache
def _chat_model(model: str) -> BaseChatModel:
    s = get_settings()
    if s.llm_provider == "azure":
        return AzureChatOpenAI(
            azure_endpoint=s.llm_base_url,
            api_key=s.llm_api_key,
            api_version=s.azure_api_version,
            azure_deployment=model,
            temperature=s.llm_temperature,
        )
    return ChatOpenAI(
        base_url=s.llm_base_url,
        api_key=s.llm_api_key,
        model=model,
        temperature=s.llm_temperature,
        timeout=300,
    )


def get_answer_models() -> dict[str, BaseChatModel]:
    """Модель ответа для каждого языка (ru/en — основная, kk — llm_model_kk, если задана)."""
    s = get_settings()
    default = get_chat_model()
    return {"ru": default, "en": default, "kk": get_chat_model(s.llm_model_kk or s.llm_model)}


def embed(texts: list[str]) -> list[list[float]]:
    from bankmate.guardrails.guard import embed_masking_enabled
    from bankmate.guardrails.pii import redact

    s = get_settings()
    if embed_masking_enabled():
        # Внешнему провайдеру эмбеддингов — текст без PII (запросы и фрагменты документов).
        # Необратимо: вектор нужен только для поиска, исходный текст хранится в БД как есть
        texts = [redact(t) for t in texts]
    out: list[list[float]] = []
    for i in range(0, len(texts), s.embed_batch_size):
        batch = texts[i : i + s.embed_batch_size]
        resp = get_embed_client().embeddings.create(model=s.embed_model, input=batch)
        out.extend(d.embedding for d in sorted(resp.data, key=lambda d: d.index))
    return out
