from langchain_core.language_models.fake_chat_models import (
    FakeListChatModel,
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage

from bankmate.agent.graph import build_graph, run, run_stream
from bankmate.rag.store import Hit

HIT = Hit(1, 10, "policy.md", None, "Gold: 1 000 000 ₸ в сутки", 0.9)


def _graph(route_json: str, answer: str, seen_queries: list[str] | None = None):
    def retriever(query: str) -> list[Hit]:
        if seen_queries is not None:
            seen_queries.append(query)
        return [HIT]

    router_llm = FakeListChatModel(responses=[route_json])
    answer_llm = GenericFakeChatModel(messages=iter([AIMessage(content=answer)]))
    return build_graph(router_llm, answer_llm, retriever)


def test_rag_route_retrieves_with_rewritten_query():
    queries: list[str] = []
    g = _graph('{"route": "rag", "query": "Лимит по карте Gold"}', "1 000 000 ₸ [1]", queries)
    state = run(g, "а по Gold?", [{"role": "user", "content": "Лимиты по картам?"}])
    assert queries == ["Лимит по карте Gold"]
    assert state["route"] == "rag"
    assert state["hits"] == [HIT]
    assert state["answer"] == "1 000 000 ₸ [1]"


def test_chat_route_skips_retrieval():
    queries: list[str] = []
    g = _graph('{"route": "chat", "query": "Привет"}', "Здравствуйте!", queries)
    state = run(g, "Привет", [])
    assert queries == []
    assert state["route"] == "chat"
    assert state["hits"] == []


def test_stream_emits_route_sources_tokens_done_in_order():
    g = _graph('{"route": "rag", "query": "Лимит Gold"}', "Лимит 1 000 000 ₸ [1]")
    events = list(run_stream(g, "Лимит Gold?", []))
    types = [e.type for e in events]

    assert types[0] == "route"
    assert types[1] == "sources"
    assert types[-1] == "done"
    assert set(types[2:-1]) == {"token"}

    streamed = "".join(e.data for e in events if e.type == "token")
    assert streamed == "Лимит 1 000 000 ₸ [1]"
    assert events[-1].data["answer"] == streamed
    assert events[-1].data["hits"] == [HIT]


def test_router_tokens_are_not_streamed_to_user():
    g = _graph('{"route": "chat", "query": "Привет"}', "Здравствуйте!")
    tokens = "".join(e.data for e in run_stream(g, "Привет", []) if e.type == "token")
    assert "route" not in tokens
    assert tokens == "Здравствуйте!"
