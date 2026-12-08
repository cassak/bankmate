"""gRPC gateway ↔ agent-service: настоящий сервер и клиент, граф подменён."""

from concurrent import futures

import grpc
import pytest

from bankmate.agent.client import AgentUnavailableError, GrpcAgent, to_json
from bankmate.agent.graph import AgentEvent
from bankmate.agent_service import server as srv
from bankmate.rag.store import Hit
from bankmate.rpc import agent_pb2_grpc

HIT = Hit(1, 10, "policy.md", 3, "Gold: 1 000 000 ₸", 0.9)


def fake_run_stream(graph, question, history, thread_id, actor=""):
    yield AgentEvent("route", {"route": "rag", "lang": "ru", "query": question})
    yield AgentEvent("sources", [HIT])
    if question == "boom":
        raise ValueError("graph exploded")
    yield AgentEvent("token", "Лимит ")
    yield AgentEvent("token", "1 000 000 ₸")
    yield AgentEvent("done", {"answer": "Лимит 1 000 000 ₸", "hits": [HIT],
                              "history": history, "thread_id": thread_id})  # fmt: skip


def fake_resume_stream(graph, thread_id, approved, actor=""):
    yield AgentEvent("done", {"thread_id": thread_id, "approved": approved, "actor": actor})


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(srv, "run_stream", fake_run_stream)
    monkeypatch.setattr(srv, "resume_stream", fake_resume_stream)
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    agent_pb2_grpc.add_AgentServiceServicer_to_server(srv.AgentService(graph=None), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    yield GrpcAgent(f"127.0.0.1:{port}", timeout=10)
    server.stop(0)


def test_chat_streams_events_in_order(agent):
    events = list(agent.chat("Лимит Gold?", []))
    assert [e.type for e in events] == ["route", "sources", "token", "token", "done"]
    assert "".join(e.data for e in events if e.type == "token") == "Лимит 1 000 000 ₸"


def test_dataclasses_arrive_as_dicts(agent):
    sources = next(e.data for e in agent.chat("q", []) if e.type == "sources")
    assert sources == [{"chunk_id": 1, "document_id": 10, "filename": "policy.md", "page": 3,
                        "content": "Gold: 1 000 000 ₸", "score": 0.9}]  # fmt: skip


def test_only_role_and_content_of_history_are_sent(agent):
    history = [{"role": "user", "content": "Привет"},
               {"role": "assistant", "content": "Здравствуйте", "sources": [1], "sql": {}}]  # fmt: skip
    done = list(agent.chat("q", history, thread_id="t-1"))[-1].data
    assert done["history"] == [{"role": "user", "content": "Привет"},
                               {"role": "assistant", "content": "Здравствуйте"}]  # fmt: skip
    assert done["thread_id"] == "t-1"


def test_resume_passes_decision(agent):
    done = list(agent.resume("t-9", approved=True, actor="supervisor"))[-1].data
    assert done == {"thread_id": "t-9", "approved": True, "actor": "supervisor"}


def test_agent_error_is_reported_after_streamed_events(agent):
    got = []
    with pytest.raises(RuntimeError, match="INTERNAL: graph exploded"):
        for ev in agent.chat("boom", []):
            got.append(ev.type)
    assert got == ["route", "sources"]


def test_unreachable_agent_raises_unavailable():
    with pytest.raises(AgentUnavailableError):
        list(GrpcAgent("127.0.0.1:1", timeout=3).chat("q", []))


def test_to_json_handles_bank_types():
    from datetime import date
    from decimal import Decimal

    assert to_json({"a": Decimal("1.5"), "d": date(1998, 1, 1)}) == '{"a": 1.5, "d": "1998-01-01"}'
