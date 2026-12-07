"""LangGraph-агент BankMate.

    START → route ─┬─ rag         → retrieve → generate → END
                   ├─ chat        → chitchat ───────────→ END
                   └─ unsupported → unsupported ────────→ END   (язык не kk/ru/en, без вызова LLM)

На этапах 3–4 сюда добавятся ветки "sql" (GenBI) и "tools" (MCP).

Ответ генерируется через guarded_generate: токены стримятся пользователю, но при появлении
чужой письменности (дрейф модели на китайский) генерация прерывается, клиенту уходит
событие reset, и ответ генерируется заново со строгой инструкцией о языке.
"""

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from bankmate import language, llm
from bankmate.agent import router
from bankmate.language import Lang
from bankmate.rag import answer as rag
from bankmate.rag.store import Hit

log = logging.getLogger("bankmate.agent")

CHITCHAT_PROMPT = """Ты — BankMate, внутренний AI Copilot для сотрудников банка.
Ты отвечаешь на вопросы по загруженным документам (регламенты, тарифы, регуляторика —
Basel III, LCR, KYC/AML, кредитование) со ссылками на источники. Документы загружаются
в левой панели (PDF, DOCX, MD, TXT). Ты общаешься на казахском, русском и английском.

Сейчас пользователь не спрашивает новый факт: поддержи разговор коротко и дружелюбно.
Если он спрашивает о прошлых ответах (почему так ответил, перевести, сократить, объяснить
проще) — опирайся на историю диалога. Не сообщай новых банковских фактов, цифр и условий,
которых нет в истории: их нужно брать только из документов."""

MAX_ATTEMPTS = 3


class AgentState(TypedDict, total=False):
    question: str
    history: list[dict]
    lang: Lang | None
    route: str
    query: str
    hits: list[Hit]
    answer: str


Retriever = Callable[[str], list[Hit]]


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


def build_graph(router_llm: Models, answer_llm: Models, retriever: Retriever):
    """Модели — одна на все языки или словарь {"kk": ..., "ru": ..., "en": ...}.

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
        d = router.decide(pick(router_llm, lang), state["question"], history)
        return {"lang": d.answer_lang or lang, "route": d.route, "query": d.query}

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

    def unsupported_node(state: AgentState) -> AgentState:
        get_stream_writer()({"type": "token", "data": language.UNSUPPORTED_MESSAGE})
        return {"answer": language.UNSUPPORTED_MESSAGE, "hits": []}

    g = StateGraph(AgentState)
    g.add_node("route", route_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("generate", generate_node)
    g.add_node("chitchat", chitchat_node)
    g.add_node("unsupported", unsupported_node)
    g.add_edge(START, "route")
    g.add_conditional_edges(
        "route",
        lambda s: s["route"],
        {"rag": "retrieve", "chat": "chitchat", "unsupported": "unsupported"},
    )
    g.add_edge("retrieve", "generate")
    for node in ("generate", "chitchat", "unsupported"):
        g.add_edge(node, END)
    return g.compile()


@lru_cache
def get_graph():
    answer_models = llm.get_answer_models()
    # JSON-режим для роутера: Ollama/OpenAI гарантируют синтаксически валидный JSON
    router_models = {
        lang: m.bind(response_format={"type": "json_object"}) for lang, m in answer_models.items()
    }
    return build_graph(router_models, answer_models, rag.retrieve)


# ---------- выполнение со стримингом событий ----------

ANSWER_NODES = {"generate", "chitchat", "unsupported"}


@dataclass
class AgentEvent:
    type: str  # route | sources | token | reset | done
    data: Any


def run_stream(graph, question: str, history: list[dict]) -> Iterator[AgentEvent]:
    """Стрим шагов графа: решение роутера, источники, токены ответа (и reset при перегенерации)."""
    answer = ""
    hits: list[Hit] = []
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
            elif node in ANSWER_NODES:
                answer = update["answer"]
    yield AgentEvent("done", {"answer": answer, "hits": hits})


def run(graph, question: str, history: list[dict]) -> AgentState:
    return graph.invoke({"question": question, "history": history})
