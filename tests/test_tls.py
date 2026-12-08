"""mTLS: настоящий gRPC-сервер агента и TLS-сокет с сертификатами из bankmate.certs."""

import socket
import ssl
import threading
from concurrent import futures

import grpc
import pytest
from cryptography import x509
from test_grpc_agent import fake_resume_stream, fake_run_stream

from bankmate import tls
from bankmate.agent.client import GrpcAgent
from bankmate.agent_service import server as srv
from bankmate.certs import generate
from bankmate.rpc import agent_pb2_grpc


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    out = tmp_path_factory.mktemp("certs")
    generate(out)
    other = tmp_path_factory.mktemp("other-ca")
    generate(other)  # такой же набор, но от другого (чужого) CA
    return out, other


def files(d, service, ca_dir=None) -> tls.TlsFiles:
    ca = (ca_dir or d) / service / "ca.crt"
    crt, key = d / service / "tls.crt", d / service / "tls.key"
    return tls.TlsFiles(ca.read_bytes(), crt.read_bytes(), key.read_bytes(),
                        str(ca), str(crt), str(key))  # fmt: skip


def test_certificates_have_expected_identity_and_usage(certs):
    out, _ = certs
    agent = x509.load_pem_x509_certificate((out / "agent" / "tls.crt").read_bytes())
    cn = agent.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
    sans = agent.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    usage = agent.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert cn == "agent"
    assert {"agent", "bankmate-agent", "bankmate-agent.bankmate.svc", "localhost"} <= set(
        sans.get_values_for_type(x509.DNSName))
    assert set(usage) == {x509.ExtendedKeyUsageOID.SERVER_AUTH, x509.ExtendedKeyUsageOID.CLIENT_AUTH}
    assert (out / "agent" / "tls.key").stat().st_mode & 0o077 == 0  # ключ не читают другие
    assert (out / "api" / "ca.crt").read_bytes() == (out / "agent" / "ca.crt").read_bytes()


@pytest.fixture
def mtls_agent(certs, monkeypatch):
    out, _ = certs
    monkeypatch.setattr(srv, "run_stream", fake_run_stream)
    monkeypatch.setattr(srv, "resume_stream", fake_resume_stream)
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    service = srv.AgentService(graph=None, allowed_clients={"api"})
    agent_pb2_grpc.add_AgentServiceServicer_to_server(service, server)
    port = server.add_secure_port("localhost:0", tls.grpc_server_credentials(files(out, "agent")))
    server.start()
    yield f"localhost:{port}"
    server.stop(0)


def _client(target, monkeypatch, f: tls.TlsFiles | None) -> GrpcAgent:
    monkeypatch.setattr(tls, "tls_files", lambda: f)
    return GrpcAgent(target, timeout=5)


def test_gateway_certificate_is_accepted(mtls_agent, certs, monkeypatch):
    out, _ = certs
    events = list(_client(mtls_agent, monkeypatch, files(out, "api")).chat("q", []))
    assert events[-1].type == "done"


def test_client_without_certificate_is_rejected(mtls_agent, monkeypatch):
    with pytest.raises(Exception, match="UNAVAILABLE"):
        list(_client(mtls_agent, monkeypatch, None).chat("q", []))


def test_valid_client_certificate_of_another_service_is_forbidden(mtls_agent, certs, monkeypatch):
    out, _ = certs  # сертификат агента — наш CA и clientAuth, но CN не «api»
    with pytest.raises(RuntimeError, match="PERMISSION_DENIED"):
        list(_client(mtls_agent, monkeypatch, files(out, "agent")).chat("q", []))


def test_server_only_certificate_cannot_act_as_client(mtls_agent, certs, monkeypatch):
    out, _ = certs  # у mcp-bank только serverAuth: рукопожатие не пройдёт
    with pytest.raises(Exception, match="UNAVAILABLE"):
        list(_client(mtls_agent, monkeypatch, files(out, "mcp-bank")).chat("q", []))


def test_certificate_from_foreign_ca_is_rejected(mtls_agent, certs, monkeypatch):
    out, other = certs  # клиент доверяет нашему CA, но его сертификат выпущен чужим
    with pytest.raises(Exception, match="UNAVAILABLE"):
        list(_client(mtls_agent, monkeypatch, files(other, "api", ca_dir=out)).chat("q", []))


def _https_server(f: tls.TlsFiles):
    """TLS-сервер с теми же параметрами, что uvicorn у MCP-сервера."""
    kw = tls.uvicorn_ssl_kwargs(f)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(kw["ssl_certfile"], kw["ssl_keyfile"])
    ctx.load_verify_locations(kw["ssl_ca_certs"])
    ctx.verify_mode = kw["ssl_cert_reqs"]
    sock = socket.create_server(("127.0.0.1", 0))

    def serve():
        for _ in range(2):
            conn, _ = sock.accept()
            try:
                with ctx.wrap_socket(conn, server_side=True) as s:
                    s.sendall(b"ok")
            except (ssl.SSLError, OSError):
                pass

    threading.Thread(target=serve, daemon=True).start()
    return sock.getsockname()[1]


def test_https_requires_client_certificate(certs):
    out, _ = certs
    port = _https_server(files(out, "mcp-bank"))
    good = tls.client_ssl_context(files(out, "agent"))
    with good.wrap_socket(socket.create_connection(("127.0.0.1", port)),
                          server_hostname="bankmate-mcp-bank") as s:  # fmt: skip
        assert s.recv(2) == b"ok"
    no_cert = ssl.create_default_context(cafile=str(out / "agent" / "ca.crt"))
    # TLS 1.3: сервер отвергает клиента без сертификата уже после рукопожатия — на чтении
    try:
        raw = socket.create_connection(("127.0.0.1", port))
        with no_cert.wrap_socket(raw, server_hostname="bankmate-mcp-bank") as s:
            data = s.recv(2)
    except (ssl.SSLError, OSError):
        data = b""
    assert data != b"ok"
