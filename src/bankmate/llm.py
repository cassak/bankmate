"""Провайдер-абстракция LLM: Ollama / OpenAI / Azure OpenAI.

- Чат-модель — LangChain (ChatOpenAI / AzureChatOpenAI), чтобы работать внутри LangGraph
  и стримить токены через graph.stream(stream_mode="messages").
- Эмбеддинги — напрямую OpenAI SDK (Ollama отдаёт OpenAI-совместимый /v1/embeddings).
"""

from functools import lru_cache

from langchain_core.language_models import BaseChatModel
from langchain_openai import AzureChatOpenAI, ChatOpenAI
from openai import AzureOpenAI, OpenAI

from bankmate.config import get_settings


@lru_cache
def get_client() -> OpenAI:
    s = get_settings()
    if s.llm_provider == "azure":
        return AzureOpenAI(
            azure_endpoint=s.llm_base_url,
            api_key=s.llm_api_key,
            api_version=s.azure_api_version,
        )
    return OpenAI(base_url=s.llm_base_url, api_key=s.llm_api_key, timeout=300)


@lru_cache
def get_chat_model(model: str | None = None) -> BaseChatModel:
    s = get_settings()
    model = model or s.llm_model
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
    s = get_settings()
    out: list[list[float]] = []
    for i in range(0, len(texts), s.embed_batch_size):
        batch = texts[i : i + s.embed_batch_size]
        resp = get_client().embeddings.create(model=s.embed_model, input=batch)
        out.extend(d.embedding for d in sorted(resp.data, key=lambda d: d.index))
    return out
