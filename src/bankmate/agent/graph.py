"""LangGraph-агент BankMate.

    START → route ─┬─ rag         → retrieve → generate → END
                   ├─ sql         → sql_generate → sql_execute ─┬─ ok     → sql_answer → END
                   │                     ↑ исправление по ошибке ┘─ ошибка → sql_failed → END
                   ├─ chat        → chitchat ───────────→ END
                   └─ unsupported → unsupported ────────→ END   (язык не kk/ru/en, без вызова LLM)

На этапе 4 сюда добавится ветка "tools" (MCP).

Ответ генерируется через guarded_generate: токены стримятся пользователю, но при появлении
чужой письменности (дрейф модели на китайский) генерация прерывается, клиенту уходит
событие reset, и ответ генерируется заново со строгой инструкцией о языке.
"""

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol, TypedDict

from langchain_core.language_models import BaseChatModel
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from bankmate import language, llm
from bankmate.agent import router
from bankmate.genbi import prompts as bi
from bankmate.genbi.executor import QueryResult
from bankmate.genbi.service import GenBI, QueryError
from bankmate.genbi.sql_guard import extract_sql
from bankmate.language import Lang
from bankmate.rag import answer as rag
from bankmate.rag.store import Hit

log = logging.getLogger("bankmate.agent")

CHITCHAT_PROMPT = """Ты — BankMate, внутренний AI Copilot для сотрудников банка.
Ты отвечаешь на вопросы по загруженным документам (регламенты, тарифы, регуляторика —
Basel III, LCR, KYC/AML, кредитование) со ссылками на источники, а также считаешь аналитику
по данным банка (клиенты, счета, транзакции, кредиты, карты, районы) — с таблицей и графиком.
Документы загружаются в левой панели (PDF, DOCX, MD, TXT). Ты общаешься на казахском,
русском и английском.

Сейчас пользователь не спрашивает новый факт: поддержи разговор коротко и дружелюбно.
Если он спрашивает о прошлых ответах (почему так ответил, перевести, сократить, объяснить
проще) — опирайся на историю диалога. Не сообщай новых банковских фактов, цифр и условий,
которых нет в истории: их нужно брать только из документов."""

MAX_ATTEMPTS = 3
MAX_SQL_ATTEMPTS = 3
ANSWER_NODES = {"generate", "chitchat", "unsupported", "sql_answer", "sql_failed"}

SQL_FAILED: dict[Lang, str] = {
    "ru": "Не удалось построить запрос к данным: {error}",
    "kk": "Деректерге сұраныс құру мүмкін болмады: {error}",
    "en": "Could not build a query over the data: {error}",
}
SQL_FORBIDDEN: dict[Lang, str] = {
    "ru": "Я могу только читать данные для аналитики — изменять или удалять их нельзя.",
    "kk": "Мен деректерді тек талдау үшін оқи аламын — оларды өзгертуге немесе жоюға болмайды.",
    "en": "I can only read data for analytics — changing or deleting it is not allowed.",
}


class AgentState(TypedDict, total=False):
    question: str
    history: list[dict]
    lang: Lang | None
    route: str
    query: str
    hits: list[Hit]
    answer: str
    sql: str
    sql_error: str | None
    sql_retryable: bool
    sql_attempts: int
    sql_result: dict | None


Retriever = Callable[[str], list[Hit]]


class DataService(Protocol):
    def schema(self, question: str = "") -> str: ...
    def summary(self) -> str: ...
    def context(self, sql: str) -> str: ...
    def run(self, sql: str) -> QueryResult: ...


def _with_strict_language(messages: list[dict], lang: Lang) -> list[dict]:
    return [*messages, {"role": "system", "content": language.STRICT_INSTRUCTIONS[lang]}]


def guarded_generate(chat_model: BaseChatModel, messages: list[dict], lang: Lang) -> str:
    """Стримит ответ через custom-writer LangGraph, проверяя письменность и язык."""
    write = get_stream_writer()
    answer = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        msgs = messages if attempt == 1 else _with_strict_language(messages, lang)
        answer, drifted = "", False
        for chunk in chat_model.stream(msgs):
            token = str(chunk.content)
            if not token:
                continue
            if language.has_foreign_script(token):
                answer += token
                drifted = True
                break
            answer += token
            write({"type": "token", "data": token})
        if not drifted and language.matches_language(answer, lang):
            return answer
        log.warning("language drift (attempt %d, lang=%s): %r", attempt, lang, answer[-80:])
        write({"type": "reset", "data": None})

    # Последний рубеж: отдаём ответ до места, где началась чужая письменность
    answer = language.cut_at_foreign_script(answer)
    write({"type": "token", "data": answer})
    return answer


Models = BaseChatModel | dict[str, BaseChatModel]


def build_graph(
    router_llm: Models,
    answer_llm: Models,
    retriever: Retriever,
    data: DataService | None = None,
):
    """Модели — одна на все языки или словарь {"kk": ..., "ru": ..., "en": ...}.
    data — доступ к данным для GenBI; без него вопросы-аналитика уходят в поиск по документам.

    Роутер и ответ для одного языка лучше держать на одной модели: на 16 ГБ Mac две
    крупные модели не помещаются в GPU, и Ollama перегружает их на каждом запросе.
    """

    def pick(models: Models, lang: Lang) -> BaseChatModel:
        return models[lang] if isinstance(models, dict) else models

    def route_node(state: AgentState) -> AgentState:
        lang = language.detect(state["question"])
        if lang is None:
            return {"lang": None, "route": "unsupported", "query": state["question"]}
        history = rag.history_messages(state.get("history"))
        catalog = (data.summary() if data else "") or router.DEFAULT_CATALOG
        d = router.decide(pick(router_llm, lang), state["question"], history, catalog)
        route = "rag" if d.route == "sql" and data is None else d.route
        # Смену языка ответа принимаем, только если пользователь явно об этом попросил:
        # модель иногда выставляет answer_lang из-за английских терминов (LCR, Basel III)
        answer_lang = d.answer_lang if language.asks_for_language(state["question"]) else None
        return {"lang": answer_lang or lang, "route": route, "query": d.query}

    def retrieve_node(state: AgentState) -> AgentState:
        return {"hits": retriever(state["query"])}

    def generate_node(state: AgentState) -> AgentState:
        messages = rag.build_messages(
            state["query"], state.get("hits", []), state.get("history"), lang=state["lang"]
        )
        return {"answer": guarded_generate(pick(answer_llm, state["lang"]), messages, state["lang"])}

    def chitchat_node(state: AgentState) -> AgentState:
        lang = state["lang"]
        # Инструкция о языке — в system: в реплике пользователя модель её «цитирует» в ответе
        messages = [
            {"role": "system", "content": f"{CHITCHAT_PROMPT}\n\n{language.INSTRUCTIONS[lang]}"},
            *rag.history_messages(state.get("history")),
            {"role": "user", "content": state["question"]},
        ]
        return {"answer": guarded_generate(pick(answer_llm, lang), messages, lang), "hits": []}

    # ---------- GenBI ----------

    def sql_generate_node(state: AgentState) -> AgentState:
        attempt = state.get("sql_attempts", 0) + 1
        messages = bi.sql_messages(
            data.schema(state["query"]),
            state["query"],
            failed_sql=state.get("sql") if attempt > 1 else None,
            error=state.get("sql_error") if attempt > 1 else None,
        )
        # SQL — детерминированно (temperature=0): одинаковый вопрос → одинаковый запрос
        sql_llm = pick(answer_llm, state["lang"]).bind(temperature=0)
        raw = sql_llm.invoke(messages).content
        return {"sql": extract_sql(str(raw)), "sql_attempts": attempt}

    def sql_execute_node(state: AgentState) -> AgentState:
        try:
            result = data.run(state["sql"])
        except QueryError as e:
            log.info("sql attempt %d failed: %s", state["sql_attempts"], e)
            return {"sql_error": str(e), "sql_retryable": e.retryable, "sql_result": None}
        return {"sql": result.sql, "sql_error": None, "sql_result": result.to_dict()}

    def after_execute(state: AgentState) -> str:
        if not state.get("sql_error"):
            return "sql_answer"
        if state.get("sql_retryable") and state["sql_attempts"] < MAX_SQL_ATTEMPTS:
            return "sql_generate"
        return "sql_failed"

    def sql_answer_node(state: AgentState) -> AgentState:
        r = state["sql_result"]
        result_text = bi.format_result(r["columns"], r["rows"], r["row_count"], r["truncated"])
        messages = bi.answer_messages(
            state["query"], result_text, state["lang"], data.context(r["sql"])
        )
        return {"answer": guarded_generate(pick(answer_llm, state["lang"]), messages, state["lang"])}

    def sql_failed_node(state: AgentState) -> AgentState:
        lang = state["lang"]
        if state.get("sql_retryable"):
            text = SQL_FAILED[lang].format(error=state["sql_error"])
        else:
            text = SQL_FORBIDDEN[lang]
        get_stream_writer()({"type": "token", "data": text})
        return {"answer": text}

    def unsupported_node(state: AgentState) -> AgentState:
        get_stream_writer()({"type": "token", "data": language.UNSUPPORTED_MESSAGE})
        return {"answer": language.UNSUPPORTED_MESSAGE, "hits": []}

    g = StateGraph(AgentState)
    g.add_node("route", route_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("generate", generate_node)
    g.add_node("chitchat", chitchat_node)
    g.add_node("unsupported", unsupported_node)
    g.add_node("sql_generate", sql_generate_node)
    g.add_node("sql_execute", sql_execute_node)
    g.add_node("sql_answer", sql_answer_node)
    g.add_node("sql_failed", sql_failed_node)
    g.add_edge(START, "route")
    g.add_conditional_edges(
        "route",
        lambda s: s["route"],
        {
            "rag": "retrieve",
            "sql": "sql_generate",
            "chat": "chitchat",
            "unsupported": "unsupported",
        },
    )
    g.add_edge("retrieve", "generate")
    g.add_edge("sql_generate", "sql_execute")
    g.add_conditional_edges("sql_execute", after_execute)
    for node in ANSWER_NODES:
        g.add_edge(node, END)
    return g.compile()


@lru_cache
def get_graph():
    answer_models = llm.get_answer_models()
    # JSON-режим для роутера: Ollama/OpenAI гарантируют синтаксически валидный JSON
    router_models = {
        lang: m.bind(response_format={"type": "json_object"}) for lang, m in answer_models.items()
    }
    return build_graph(router_models, answer_models, rag.retrieve, GenBI())


# ---------- выполнение со стримингом событий ----------

@dataclass
class AgentEvent:
    type: str  # route | sources | sql_query | sql_error | sql | token | reset | done
    data: Any


def run_stream(graph, question: str, history: list[dict]) -> Iterator[AgentEvent]:
    """Стрим шагов графа: решение роутера, источники, токены ответа (и reset при перегенерации)."""
    answer = ""
    hits: list[Hit] = []
    sql_result: dict | None = None
    for mode, chunk in graph.stream(
        {"question": question, "history": history}, stream_mode=["updates", "custom"]
    ):
        if mode == "custom":
            yield AgentEvent(chunk["type"], chunk["data"])
            continue
        for node, update in chunk.items():
            if node == "route":
                yield AgentEvent("route", update)
            elif node == "retrieve":
                hits = update["hits"]
                yield AgentEvent("sources", hits)
            elif node == "sql_generate":
                yield AgentEvent("sql_query", {"sql": update["sql"], "attempt": update["sql_attempts"]})
            elif node == "sql_execute":
                if update.get("sql_error"):
                    yield AgentEvent("sql_error", {"error": update["sql_error"]})
                else:
                    sql_result = update["sql_result"]
                    yield AgentEvent("sql", sql_result)
            elif node in ANSWER_NODES:
                answer = update["answer"]
    yield AgentEvent("done", {"answer": answer, "hits": hits, "sql_result": sql_result})


def run(graph, question: str, history: list[dict]) -> AgentState:
    return graph.invoke({"question": question, "history": history})
