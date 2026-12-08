"""agent-service: LangGraph-агент как отдельный gRPC-сервис.

    python -m bankmate.agent_service.server        # :50051

Шлюз передаёт вопрос и историю, сервис стримит события графа. Состояния между вызовами
сервис не хранит (кроме checkpointer в PostgreSQL для паузы на подтверждение), поэтому его
можно масштабировать репликами независимо от шлюза.
"""

import logging
import os
import signal
import threading
from concurrent import futures

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

from bankmate import telemetry, tls
from bankmate.agent.client import to_json
from bankmate.agent.graph import get_graph, resume_stream, run_stream
from bankmate.config import get_settings
from bankmate.guardrails.guard import install_log_redaction
from bankmate.rpc import agent_pb2, agent_pb2_grpc

log = logging.getLogger("bankmate.agent_service")
SERVICE_NAME = "bankmate.rpc.v1.AgentService"


class AgentService(agent_pb2_grpc.AgentServiceServicer):
    def __init__(self, graph, allowed_clients: set[str] | None = None):
        self.graph = graph
        # None — без mTLS (локальный запуск, тесты); иначе — CN разрешённых клиентов
        self.allowed_clients = allowed_clients

    def _authorize(self, context) -> None:
        """mTLS подтвердил, что сертификат выпущен нашим CA; здесь — что это именно шлюз."""
        if self.allowed_clients is None:
            return
        peer = tls.grpc_peer_name(context)
        if peer not in self.allowed_clients:
            log.warning("rejected gRPC call from %r", peer)
            context.abort(grpc.StatusCode.PERMISSION_DENIED, f"client {peer!r} is not allowed")

    def _stream(self, events, context):
        try:
            for ev in events:
                if not context.is_active():  # шлюз отменил вызов (пользователь ушёл)
                    log.info("client cancelled, stopping graph")
                    return
                yield agent_pb2.AgentEvent(type=ev.type, data_json=to_json(ev.data))
        except Exception as e:
            log.exception("agent failed")
            context.abort(grpc.StatusCode.INTERNAL, str(e) or type(e).__name__)

    def Chat(self, request, context):
        self._authorize(context)
        history = [{"role": m.role, "content": m.content} for m in request.history]
        events = run_stream(self.graph, request.question, history, request.thread_id or None,
                            actor=request.actor)  # fmt: skip
        yield from self._stream(events, context)

    def Resume(self, request, context):
        self._authorize(context)
        if not request.thread_id:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "thread_id is required")
        events = resume_stream(self.graph, request.thread_id, request.approved,
                               actor=request.actor)  # fmt: skip
        yield from self._stream(events, context)


def serve(port: int = 50051, workers: int = 8) -> grpc.Server:
    graph = get_graph()  # модели, GenBI, MCP-клиент, checkpointer — до приёма запросов
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=workers))
    files = tls.tls_files()
    allowed = {c.strip() for c in get_settings().agent_allowed_clients.split(",") if c.strip()}
    service = AgentService(graph, allowed if files else None)
    agent_pb2_grpc.add_AgentServiceServicer_to_server(service, server)

    # Стандартный gRPC health-check: по нему Docker/Kubernetes понимают, что сервис готов
    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    for name in ("", SERVICE_NAME):
        health_servicer.set(name, health_pb2.HealthCheckResponse.SERVING)

    if files:
        server.add_secure_port(f"[::]:{port}", tls.grpc_server_credentials(files))
    else:
        server.add_insecure_port(f"[::]:{port}")
    server.start()
    log.info("agent-service listening on :%d (%s)", port, "mTLS" if files else "plaintext")
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    install_log_redaction()  # PII в логи не попадает
    telemetry.setup("agent")  # до создания gRPC-сервера и пулов БД
    server = serve(int(os.environ.get("AGENT_PORT", "50051")))
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    log.info("shutting down: finishing active streams (up to 30 s)")
    server.stop(grace=30).wait()
    telemetry.shutdown()


if __name__ == "__main__":
    main()
