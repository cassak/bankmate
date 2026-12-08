"""mTLS между сервисами: шлюз → агент (gRPC) и агент → MCP-сервер (HTTPS).

Каждый сервис предъявляет свой сертификат, подписанный внутренним CA, и проверяет
сертификат собеседника. Шифрование + взаимная аутентификация: чужой под в той же сети не
может ни подслушать трафик, ни притвориться шлюзом. Агент дополнительно проверяет, КТО
пришёл: принимает вызовы только от сертификата шлюза (CN=api).

Включается тремя переменными: TLS_CA_FILE, TLS_CERT_FILE, TLS_KEY_FILE. Без них — обычные
соединения (тесты, локальная отладка). В Kubernetes сертификаты выпускает cert-manager или
`python -m bankmate.certs` (make certs) — см. README.
"""

import ssl
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from bankmate.config import get_settings


@dataclass(frozen=True)
class TlsFiles:
    ca: bytes
    cert: bytes
    key: bytes
    ca_path: str
    cert_path: str
    key_path: str


@lru_cache
def tls_files() -> TlsFiles | None:
    s = get_settings()
    paths = (s.tls_ca_file, s.tls_cert_file, s.tls_key_file)
    if not any(paths):
        return None
    if not all(paths):
        raise RuntimeError("mTLS: нужны все три переменные TLS_CA_FILE, TLS_CERT_FILE, TLS_KEY_FILE")
    ca, cert, key = (Path(p).read_bytes() for p in paths)
    return TlsFiles(ca, cert, key, *paths)


# ---------- gRPC ----------


def grpc_server_credentials(files: TlsFiles):
    import grpc

    # require_client_auth: без сертификата, подписанного нашим CA, рукопожатие не пройдёт
    return grpc.ssl_server_credentials(
        [(files.key, files.cert)], root_certificates=files.ca, require_client_auth=True
    )


def grpc_channel_credentials(files: TlsFiles):
    import grpc

    return grpc.ssl_channel_credentials(
        root_certificates=files.ca, private_key=files.key, certificate_chain=files.cert
    )


def grpc_peer_name(context) -> str | None:
    """CN сертификата клиента (после успешного mTLS-рукопожатия)."""
    names = context.auth_context().get("x509_common_name") or []
    return names[0].decode() if names else None


# ---------- HTTPS ----------


def client_ssl_context(files: TlsFiles) -> ssl.SSLContext:
    """Клиент: проверяет сервер по нашему CA и предъявляет свой сертификат."""
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=files.ca_path)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(files.cert_path, files.key_path)
    return ctx


def uvicorn_ssl_kwargs(files: TlsFiles | None) -> dict:
    """Сервер (uvicorn): свой сертификат + обязательный сертификат клиента."""
    if files is None:
        return {}
    return {
        "ssl_certfile": files.cert_path,
        "ssl_keyfile": files.key_path,
        "ssl_ca_certs": files.ca_path,
        "ssl_cert_reqs": ssl.CERT_REQUIRED,
    }
