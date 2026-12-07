"""LangGraph-агент BankMate.

    START → route ─┬─ rag  → retrieve → generate → END
                   └─ chat → chitchat ───────────→ END

На этапах 3–4 сюда добавятся ветки "sql" (GenBI) и "tools" (MCP).
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langgraph.graph import END, START, StateGraph

from bankmate import llm
from bankmate.agent import router
from bankmate.rag import answer as rag
from bankmate.rag.store import Hit

CHITCHAT_PROMPT = """Ты — BankMate, внутренний AI Copilot для сотрудников банка.
Ты умеешь отвечать на вопросы по загруженным документам (регламенты, тарифы, регуляторика —
Basel III, LCR, KYC/AML, кредитование) со ссылками на источники. Документы загружаются
в левой панели (PDF, DOCX, MD, TXT).

Сейчас пользователь не задаёт вопрос по документам: поддержи диалог коротко и дружелюбно.
Не сообщай банковских фактов, цифр и условий — их нужно брать только из документов."""


class AgentState(TypedDict, total=False):
    question: str
    history: list[dict]
    route: str
    query: str
    hits: list[Hit]
    answer: str


Retriever = Callable[[str], list[Hit]]


def build_graph(router_llm: BaseChatModel, answer_llm: BaseChatModel, retriever: Retriever):
    def route_node(state: AgentState) -> AgentState:
        d = router.decide(router_llm, state["question"], state.get("history", []))
        return {"route": d.route, "query": d.query}

    def retrieve_node(state: AgentState) -> AgentState:
        return {"hits": retriever(state["query"])}

    def generate_node(state: AgentState) -> AgentState:
        messages = rag.build_messages(
            state["query"],
            state.get("hits", []),
            state.get("history"),
            language_of=state["question"],
        )
        return {"answer": str(answer_llm.invoke(messages).content)}

    def chitchat_node(state: AgentState) -> AgentState:
        # Инструкция о языке — в system: в реплике пользователя модель её «цитирует» в ответе
        system = f"{CHITCHAT_PROMPT}\n\n{rag.language_instruction(state['question'])}"
        messages = [
            {"role": "system", "content": system},
            *rag.history_messages(state.get("history")),
            {"role": "user", "content": state["question"]},
        ]
        return {"answer": str(answer_llm.invoke(messages).content), "hits": []}

    g = StateGraph(AgentState)
    g.add_node("route", route_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("generate", generate_node)
    g.add_node("chitchat", chitchat_node)
    g.add_edge(START, "route")
    g.add_conditional_edges("route", lambda s: s["route"], {"rag": "retrieve", "chat": "chitchat"})
    g.add_edge("retrieve", "generate")
    g.add_edge("generate", END)
    g.add_edge("chitchat", END)
    return g.compile()


@lru_cache
def get_graph():
    chat_model = llm.get_chat_model()
    # JSON-режим для роутера: Ollama/OpenAI гарантируют синтаксически валидный JSON
    router_llm = chat_model.bind(response_format={"type": "json_object"})
    return build_graph(router_llm, chat_model, rag.retrieve)


# ---------- выполнение со стримингом событий ----------

ANSWER_NODES = {"generate", "chitchat"}


@dataclass
class AgentEvent:
    type: str  # route | sources | token | done
    data: Any


def run_stream(graph, question: str, history: list[dict]) -> Iterator[AgentEvent]:
    """Стрим шагов графа: решение роутера, найденные источники, токены ответа, итог."""
    answer = ""
    hits: list[Hit] = []
    for mode, chunk in graph.stream(
        {"question": question, "history": history}, stream_mode=["updates", "messages"]
    ):
        if mode == "messages":
            msg, meta = chunk
            if meta.get("langgraph_node") in ANSWER_NODES and msg.content:
                yield AgentEvent("token", msg.content)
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
