from langchain_core.language_models.fake_chat_models import (
    FakeListChatModel,
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage

from bankmate.agent.graph import build_graph, run, run_stream
from bankmate.genbi.executor import QueryResult
from bankmate.genbi.service import QueryError
from bankmate.rag.store import Hit

HIT = Hit(1, 10, "policy.md", None, "Gold: 1 000 000 ₸ в сутки", 0.9)


def _graph(route_json: str, answer: str | list[str], seen_queries: list[str] | None = None):
    def retriever(query: str) -> list[Hit]:
        if seen_queries is not None:
            seen_queries.append(query)
        return [HIT]

    router_llm = FakeListChatModel(responses=[route_json])
    answers = [answer] if isinstance(answer, str) else answer
    answer_llm = GenericFakeChatModel(messages=iter([AIMessage(content=a) for a in answers]))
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


def test_language_drift_triggers_reset_and_regeneration():
    g = _graph(
        '{"route": "chat", "query": "Привет! как дела?"}',
        ["Привет! Хорошо, 谢谢！你好", "Привет! Всё хорошо, спасибо."],
    )
    events = list(run_stream(g, "Привет! как дела?", []))
    types = [e.type for e in events]
    assert "reset" in types
    after_reset = types[types.index("reset") + 1 :]
    final = "".join(e.data for e in events[types.index("reset") + 1 :] if e.type == "token")
    assert final == "Привет! Всё хорошо, спасибо."
    assert events[-1].data["answer"] == final
    assert after_reset[-1] == "done"


def test_persistent_drift_is_cut_after_max_attempts():
    drift = "Привет! Хорошо, 谢谢！"
    g = _graph('{"route": "chat", "query": "x"}', [drift, drift, drift])
    state = run(g, "Привет! как дела?", [])
    assert state["answer"] == "Привет! Хорошо,"


def test_unsupported_language_skips_llm():
    queries: list[str] = []
    g = _graph('{"route": "rag", "query": "x"}', "не должно вызываться", queries)
    state = run(g, "Hallo, wie geht es dir heute?", [])
    assert state["route"] == "unsupported"
    assert queries == []
    assert "Kazakh, Russian and English" in state["answer"]


def test_route_event_contains_detected_language():
    g = _graph('{"route": "chat", "query": "Сәлем"}', "Сәлем! Жақсы, рахмет.")
    route = next(e for e in run_stream(g, "Сәлем! Қалайсың?", []) if e.type == "route")
    assert route.data["lang"] == "kk"


def test_explicit_answer_language_overrides_question_language():
    g = _graph(
        '{"route": "chat", "query": "переведи на английский", "answer_lang": "en"}',
        "KYC means Know Your Customer: identifying and verifying clients.",
    )
    route = next(e for e in run_stream(g, "переведи на английский", []) if e.type == "route")
    assert route.data["lang"] == "en"


def test_answer_model_is_chosen_by_language():
    router_llm = FakeListChatModel(responses=['{"route": "chat", "query": "x"}'] * 2)
    kk_llm = GenericFakeChatModel(messages=iter([AIMessage(content="Сәлем! Жақсы, рахмет.")]))
    ru_llm = GenericFakeChatModel(messages=iter([AIMessage(content="Привет! Всё хорошо.")]))
    g = build_graph(router_llm, {"kk": kk_llm, "ru": ru_llm, "en": ru_llm}, lambda q: [])
    assert run(g, "Сәлем! Қалайсың?", [])["answer"] == "Сәлем! Жақсы, рахмет."
    assert run(g, "Привет! Как дела?", [])["answer"] == "Привет! Всё хорошо."


# ---------- GenBI ----------


class FakeData:
    """Подмена GenBI: первая попытка SQL падает (если задано), дальше — успешный результат."""

    def __init__(self, fail_first: QueryError | None = None):
        self.fail_first = fail_first
        self.executed: list[str] = []

    def schema(self, question: str = "") -> str:
        return "TABLE bank.loans (status text)"

    def context(self, sql: str) -> str:
        return "тестовые данные"

    def summary(self) -> str:
        return "bank.loans (Loans)"

    def run(self, sql: str) -> QueryResult:
        self.executed.append(sql)
        if self.fail_first and len(self.executed) == 1:
            raise self.fail_first
        return QueryResult(sql, ["bad_loans"], [[76]], 1, False, None)


def _sql_graph(sql_answers: list[str], final: str, data: FakeData):
    router_llm = FakeListChatModel(responses=['{"route": "sql", "query": "Сколько плохих кредитов?"}'])
    msgs = [AIMessage(content=f"```sql\n{s}\n```") for s in sql_answers] + [AIMessage(content=final)]
    answer_llm = GenericFakeChatModel(messages=iter(msgs))
    return build_graph(router_llm, answer_llm, lambda q: [], data)


def test_sql_route_generates_executes_and_answers():
    data = FakeData()
    g = _sql_graph(["SELECT count(*) AS bad_loans FROM bank.loans"], "Плохих кредитов: 76.", data)
    events = list(run_stream(g, "Сколько плохих кредитов?", []))
    types = [e.type for e in events]
    assert types[:3] == ["route", "sql_query", "sql"]
    assert data.executed == ["SELECT count(*) AS bad_loans FROM bank.loans"]
    assert events[-1].data["answer"] == "Плохих кредитов: 76."
    assert events[-1].data["sql_result"]["rows"] == [[76]]


def test_sql_error_triggers_self_correction():
    data = FakeData(fail_first=QueryError('column "stat" does not exist', retryable=True))
    g = _sql_graph(
        ["SELECT count(*) FROM bank.loans WHERE stat = 'x'", "SELECT count(*) AS bad_loans FROM bank.loans"],
        "Плохих кредитов: 76.",
        data,
    )
    events = list(run_stream(g, "Сколько плохих кредитов?", []))
    types = [e.type for e in events]
    assert types.count("sql_query") == 2
    assert "sql_error" in types
    assert len(data.executed) == 2
    assert events[-1].data["sql_result"] is not None


def test_forbidden_sql_is_not_retried():
    data = FakeData(fail_first=QueryError("Forbidden operation: DELETE", retryable=False))
    g = _sql_graph(["DELETE FROM bank.loans"], "не должно вызываться", data)
    state = run(g, "Удали все кредиты", [])
    assert len(data.executed) == 1
    assert "только читать" in state["answer"]


def test_sql_gives_up_after_max_attempts():
    class AlwaysFails(FakeData):
        def run(self, sql):
            self.executed.append(sql)
            raise QueryError("syntax error", retryable=True)

    data = AlwaysFails()
    g = _sql_graph(["SELEC 1", "SELEC 2", "SELEC 3"], "не должно вызываться", data)
    state = run(g, "Сколько плохих кредитов?", [])
    assert len(data.executed) == 3
    assert "Не удалось построить запрос" in state["answer"]


def test_sql_route_without_data_service_falls_back_to_rag():
    g = _graph('{"route": "sql", "query": "x"}', "ответ [1]")
    assert run(g, "Сколько кредитов?", [])["route"] == "rag"


def test_answer_lang_ignored_without_explicit_request():
    g = _graph('{"route": "chat", "query": "Что такое LCR?", "answer_lang": "en"}', "LCR — это норматив.")
    route = next(e for e in run_stream(g, "Что такое LCR по Basel III?", []) if e.type == "route")
    assert route.data["lang"] == "ru"
