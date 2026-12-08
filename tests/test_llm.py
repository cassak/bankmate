"""Провайдер-абстракция LLM: какой клиент строится для каждого провайдера (без сети)."""

import pytest
from langchain_openai import AzureChatOpenAI, ChatOpenAI
from openai import AzureOpenAI, OpenAI
from pydantic import ValidationError

from bankmate import llm
from bankmate.config import Settings


@pytest.fixture
def settings(monkeypatch):
    def use(**kwargs):
        s = Settings(_env_file=None, **kwargs)
        monkeypatch.setattr(llm, "get_settings", lambda: s)
        llm._chat_model.cache_clear()
        llm.get_embed_client.cache_clear()
        return s

    yield use
    llm._chat_model.cache_clear()
    llm.get_embed_client.cache_clear()


def test_ollama_uses_openai_compatible_api(settings):
    settings(llm_provider="ollama", llm_base_url="http://host:11434/v1", llm_model="qwen2.5:7b")
    model = llm.get_chat_model()
    assert type(model) is ChatOpenAI
    assert model.model_name == "qwen2.5:7b"
    assert str(model.openai_api_base) == "http://host:11434/v1"
    assert llm.embed_endpoint() == llm.chat_endpoint()  # эмбеддинги — там же


def test_vllm_or_tgi_via_openai_compatible(settings):
    settings(llm_provider="openai_compatible", llm_base_url="http://vllm:8000/v1",
             llm_api_key="token", llm_model="Qwen/Qwen2.5-7B-Instruct")  # fmt: skip
    model = llm.get_chat_model()
    assert type(model) is ChatOpenAI and model.model_name == "Qwen/Qwen2.5-7B-Instruct"


def test_azure_uses_deployment_and_api_version(settings):
    settings(llm_provider="azure", llm_base_url="https://bank.openai.azure.com",
             llm_api_key="key", llm_model="gpt-4o-mini", azure_api_version="2024-10-21")  # fmt: skip
    model = llm.get_chat_model()
    assert isinstance(model, AzureChatOpenAI)
    assert model.deployment_name == "gpt-4o-mini"
    assert isinstance(llm.make_client(llm.chat_endpoint()), AzureOpenAI)


def test_embeddings_can_use_another_provider(settings):
    settings(llm_provider="azure", llm_base_url="https://bank.openai.azure.com", llm_api_key="k",
             embed_provider="openai_compatible", embed_base_url="http://tei:80/v1")  # fmt: skip
    ep = llm.embed_endpoint()
    assert ep.provider == "openai_compatible" and ep.base_url == "http://tei:80/v1"
    assert ep.api_key == "k"  # ключ не задан отдельно — берётся ключ LLM
    client = llm.get_embed_client()
    assert type(client) is OpenAI and client.base_url.host == "tei"


def test_kazakh_model_is_separate_only_when_configured(settings):
    settings(llm_model="qwen2.5:7b", llm_model_kk="gemma3:12b")
    models = llm.get_answer_models()
    assert models["ru"] is models["en"]
    assert models["kk"].model_name == "gemma3:12b"
    settings(llm_model="gpt-4o-mini", llm_model_kk=None)
    models = llm.get_answer_models()
    assert models["kk"] is models["ru"]


def test_unknown_provider_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_provider="anthropic-direct")
