from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://bankmate:bankmate@localhost:5432/bankmate"
    redis_url: str = "redis://localhost:6379/0"

    # GenBI: сгенерированный SQL выполняется от роли только для чтения
    genbi_reader_password: str = "reader"
    genbi_database_url: str = "postgresql://bankmate_reader:reader@localhost:5432/bankmate"

    # Память диалога
    memory_ttl_hours: int = 24
    memory_max_messages: int = 20

    # LLM: любой OpenAI-совместимый провайдер. Ollama отдаёт OpenAI API на /v1.
    # ollama | openai | azure | openai_compatible (vLLM, TGI, LM Studio — любой OpenAI-совместимый)
    llm_provider: Literal["ollama", "openai", "azure", "openai_compatible"] = "ollama"
    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: str = "ollama"
    llm_model: str = "qwen2.5:7b"
    # Отдельная модель для ответов на казахском (Qwen 7B пишет на нём слабо). Пусто — llm_model.
    llm_model_kk: str | None = None
    llm_temperature: float = 0.1
    azure_api_version: str = "2024-10-21"

    # Эмбеддинги можно брать у другого провайдера, чем чат (например, чат — Azure OpenAI,
    # эмбеддинги — локальный Hugging Face TEI). Пусто — те же, что у LLM.
    embed_provider: Literal["ollama", "openai", "azure", "openai_compatible"] | None = None
    embed_base_url: str | None = None
    embed_api_key: str | None = None
    embed_model: str = "bge-m3"
    embed_dim: int = 1024
    embed_batch_size: int = 32

    chunk_size: int = 1000
    chunk_overlap: int = 150
    top_k: int = 6
    max_upload_mb: int = 50
    # MCP-сервер банковских систем; пусто — ветка инструментов отключена
    # Маскирование персональных данных перед отправкой в LLM:
    # auto — только для внешних провайдеров (openai, azure); on — всегда; off — никогда
    pii_masking: Literal["auto", "on", "off"] = "auto"

    # Аутентификация: секрет подписи JWT и пароль демо-пользователей генерирует `make env`
    jwt_secret: str = ""
    jwt_ttl_hours: int = 8
    demo_password: str = ""  # пусто — демо-пользователи не создаются

    # Kafka/Redpanda для очереди загрузок; пусто — файлы обрабатываются сразу в шлюзе
    kafka_bootstrap: str = ""
    # agent-service (gRPC); пусто — граф выполняется в процессе шлюза
    agent_grpc_url: str = ""
    # mTLS между сервисами (пусто — без TLS): CA, сертификат и ключ этого сервиса
    tls_ca_file: str = ""
    tls_cert_file: str = ""
    tls_key_file: str = ""
    # CN клиентских сертификатов, которым агент разрешает вызовы (через запятую)
    agent_allowed_clients: str = "api"
    mcp_bank_url: str = ""
    mcp_bank_token: str = ""  # Bearer-токен MCP-сервера (make env генерирует его в .env)
    mcp_core_password: str = "core"  # пароль роли bankmate_core, под которой работает MCP-сервер


@lru_cache
def get_settings() -> Settings:
    return Settings()
