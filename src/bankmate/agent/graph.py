"""LangGraph-агент BankMate.

    START → route ─┬─ rag         → retrieve → generate → END
                   ├─ sql         → sql_generate → sql_execute ─┬─ ok     → sql_answer → END
                   │                     ↑ исправление по ошибке ┘─ ошибка → sql_failed → END
                   ├─ tools       → tools_agent ⇄ tools_exec ⇄ approval → tools_answer → END
                   ├─ chat        → chitchat ───────────→ END
                   └─ unsupported → unsupported ────────→ END   (язык не kk/ru/en, без вызова LLM)

Ветка tools — инструменты банковских систем по MCP. Чтение выполняется сразу, изменение
данных останавливает граф (interrupt) до решения сотрудника; состояние на время паузы
хранит checkpointer (PostgreSQL), продолжение — Command(resume=...).

Ответ генерируется через guarded_generate: токены стримятся пользователю, но при появлении
чужой письменности (дрейф модели на китайский) генерация прерывается, клиенту уходит
событие reset, и ответ генерируется заново со строгой инструкцией о языке.
"""

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol, TypedDict
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.config import get_config, get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from bankmate import language, llm, telemetry
from bankmate.agent import router
from bankmate.agent import tools as tl
from bankmate.genbi import prompts as bi
from bankmate.genbi.executor import QueryResult
from bankmate.genbi.service import GenBI, QueryError
from bankmate.genbi.sql_guard import extract_sql
from bankmate.guardrails import injection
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
ANSWER_NODES = {"generate", "chitchat", "unsupported", "sql_answer", "sql_failed", "tools_answer"}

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
    tool_messages: list  # переписка модели с инструментами (AIMessage/ToolMessage)
    tool_queue: list[dict]  # вызовы, которые модель запросила, но они ещё не выполнены
    tool_log: list[dict]  # для UI и истории: {id, name, args, status, result|error}
    tool_steps: int
    tool_draft: str  # финальный текст модели-агента (если она закончила сама)


Retriever = Callable[[str], list[Hit]]


class DataService(Protocol):
    def schema(self, question: str = "") -> str: ...
    def summary(self) -> str: ...
    def context(self, sql: str) -> str: ...
    def run(self, sql: str) -> QueryResult: ...


def _with_strict_language(messages: list[dict], lang: Lang) -> list[dict]:
    return [*messages, {"role": "system", "content": language.STRICT_INSTRUCTIONS[lang]}]


RETRY_TEMPERATURE = 0.7


def _with_temperature(chat_model: BaseChatModel, temperature: float):
    try:
        return chat_model.bind(temperature=temperature)
    except (NotImplementedError, AttributeError):  # тестовые модели без параметров
        return chat_model


def guarded_generate(
    chat_model: BaseChatModel,
    messages: list[dict],
    lang: Lang,
    fallback: BaseChatModel | None = None,
) -> str:
    """Стримит ответ через custom-writer LangGraph, проверяя письменность и язык.

    Попытка 1 — как есть; 2 — строгая инструкция о языке и выше температура;
    3 — резервная модель (другое семейство не повторяет дрейф основной)."""
    write = get_stream_writer()
    answer = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        msgs = messages if attempt == 1 else _with_strict_language(messages, lang)
        # При почти нулевой температуре повтор даёт тот же дрейф токен в токен —
        # на повторных попытках разрешаем модели выбрать другое продолжение
        if attempt == MAX_ATTEMPTS and fallback is not None and fallback is not chat_model:
            model = fallback
        elif attempt > 1:
            model = _with_temperature(chat_model, RETRY_TEMPERATURE)
        else:
            model = chat_model
        answer, drifted = "", False
        for chunk in model.stream(msgs):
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
    bank: tl.ToolService | None = None,
    tool_llm: BaseChatModel | None = None,
    checkpointer=None,
    fallback_llm: BaseChatModel | None = None,
):
    """Модели — одна на все языки или словарь {"kk": ..., "ru": ..., "en": ...}.
    data — доступ к данным для GenBI; без него вопросы-аналитика уходят в поиск по документам.
    bank — инструменты банковских систем (MCP); tool_llm — модель с поддержкой tool calling
    (gemma3 в Ollama её не поддерживает, поэтому инструменты выбирает основная модель).
    checkpointer нужен для паузы на подтверждение действий.

    Роутер и ответ для одного языка лучше держать на одной модели: на 16 ГБ Mac две
    крупные модели не помещаются в GPU, и Ollama перегружает их на каждом запросе.
    """

    def pick(models: Models, lang: Lang) -> BaseChatModel:
        return models[lang] if isinstance(models, dict) else models

    def answer(lang: Lang, messages: list[dict]) -> str:
        return guarded_generate(pick(answer_llm, lang), messages, lang, fallback_llm)

    def route_node(state: AgentState) -> AgentState:
        lang = language.detect(state["question"])
        if lang is None:
            return {"lang": None, "route": "unsupported", "query": state["question"]}
        history = rag.history_messages(state.get("history"))
        catalog = (data.summary() if data else "") or router.DEFAULT_CATALOG
        d = router.decide(pick(router_llm, lang), state["question"], history, catalog)
        route = d.route
        if route == "tools" and bank is None:
            route = "sql"
        if route == "sql" and data is None:
            route = "rag"
        # Смену языка ответа принимаем, только если пользователь явно об этом попросил:
        # модель иногда выставляет answer_lang из-за английских терминов (LCR, Basel III)
        answer_lang = d.answer_lang if language.asks_for_language(state["question"]) else None
        return {"lang": answer_lang or lang, "route": route, "query": d.query}

    def retrieve_node(state: AgentState) -> AgentState:
        hits, blocked = [], 0
        for h in retriever(state["query"]):
            if found := injection.suspicious(h.content):
                # Фрагмент документа с «инструкцией для ИИ» в контекст не попадает
                log.warning("prompt injection in %s (chunk %s): %r", h.filename, h.chunk_id, found)
                blocked += 1
            else:
                hits.append(h)
        if blocked:
            get_stream_writer()({"type": "guardrail", "data": {"kind": "injection", "blocked": blocked}})
        return {"hits": hits}

    def generate_node(state: AgentState) -> AgentState:
        messages = rag.build_messages(
            state["query"], state.get("hits", []), state.get("history"), lang=state["lang"]
        )
        return {"answer": answer(state["lang"], messages)}

    def chitchat_node(state: AgentState) -> AgentState:
        lang = state["lang"]
        # Инструкция о языке — в system: в реплике пользователя модель её «цитирует» в ответе
        messages = [
            {"role": "system", "content": f"{CHITCHAT_PROMPT}\n\n{language.INSTRUCTIONS[lang]}"},
            *rag.history_messages(state.get("history")),
            {"role": "user", "content": state["question"]},
        ]
        return {"answer": answer(lang, messages), "hits": []}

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
        return {"answer": answer(state["lang"], messages)}

    def sql_failed_node(state: AgentState) -> AgentState:
        lang = state["lang"]
        if state.get("sql_retryable"):
            text = SQL_FAILED[lang].format(error=state["sql_error"])
        else:
            text = SQL_FORBIDDEN[lang]
        get_stream_writer()({"type": "token", "data": text})
        return {"answer": text}

    # ---------- инструменты банковских систем (MCP) ----------

    def tools_agent_node(state: AgentState) -> AgentState:
        lang = state["lang"]
        steps = state.get("tool_steps", 0) + 1
        try:
            specs = bank.tools()
        except Exception as e:  # noqa: BLE001 — MCP-сервер недоступен: сообщаем пользователю
            log.warning("MCP unavailable: %s", e)
            return {"tool_queue": [], "tool_draft": "", "tool_steps": tl.MAX_TOOL_STEPS,
                    "tool_log": [{"id": "-", "name": "connect", "args": {}, "status": "error",
                                  "error": str(e) or type(e).__name__}]}  # fmt: skip
        model = (tool_llm or pick(answer_llm, "en")).bind_tools(
            [t.as_openai_tool() for t in specs], temperature=0
        )
        messages = [
            SystemMessage(tl.agent_system(lang)),
            *[
                HumanMessage(m["content"]) if m["role"] == "user" else AIMessage(m["content"])
                for m in rag.history_messages(state.get("history"))
            ],
            HumanMessage(state["query"]),
            *state.get("tool_messages", []),
        ]
        reply = model.invoke(messages)
        calls = [
            {"id": c["id"] or f"call_{steps}_{i}", "name": c["name"], "args": c["args"]}
            for i, c in enumerate(reply.tool_calls or [])
        ]
        if calls:  # id нужны, чтобы сопоставить ToolMessage с вызовом
            reply = AIMessage(content=reply.content, tool_calls=[{**c, "type": "tool_call"} for c in calls])
        return {
            "tool_messages": [*state.get("tool_messages", []), reply],
            "tool_queue": calls,
            "tool_draft": "" if calls else str(reply.content),
            "tool_steps": steps,
        }

    def after_tools_agent(state: AgentState) -> str:
        if state.get("tool_queue") and state["tool_steps"] <= tl.MAX_TOOL_STEPS:
            return "tools_exec"
        return "tools_answer"

    def _execute(call: dict, idempotency_key: str | None = None) -> tuple[ToolMessage, dict]:
        actor = get_config().get("configurable", {}).get("actor", "")
        try:
            result = bank.call(call["name"], call["args"], idempotency_key, actor=actor)
            entry = {**call, "status": "done", "result": result}
            # Тексты из банковских систем (тикеты, причины) пишут люди — в них может быть
            # инъекция: вырезаем её, сотрудник в карточке вызова видит исходный результат
            content, found = injection.neutralize(tl.to_text(result))
            if found:
                log.warning("prompt injection in result of %s: %d fragment(s)", call["name"], found)
        except Exception as e:  # noqa: BLE001 — ошибку инструмента отдаём модели
            entry = {**call, "status": "error", "error": str(e)}
            content = f"Error: {e}"
        return ToolMessage(content, tool_call_id=call["id"], name=call["name"]), entry

    def tools_exec_node(state: AgentState) -> AgentState:
        """Выполняет чтение; на первом вызове, меняющем данные, останавливается."""
        messages = list(state.get("tool_messages", []))
        log_ = list(state.get("tool_log", []))
        queue = list(state.get("tool_queue", []))
        while queue:
            spec = bank.tool(queue[0]["name"])
            if spec is not None and not spec.read_only:
                known = " ".join(
                    [state["question"], state["query"]]
                    + [m["content"] for m in state.get("history") or []]
                    + [str(m.content) for m in messages if isinstance(m, ToolMessage)]
                )
                missing = tl.ungrounded_ids(queue[0]["args"], known)
                if not missing:
                    break  # → approval
                call = queue.pop(0)
                error = tl.UNGROUNDED.format(ids=", ".join(missing))
                messages.append(ToolMessage(error, tool_call_id=call["id"], name=call["name"]))
                log_.append({**call, "status": "error", "error": error})
                continue
            msg, entry = _execute(queue.pop(0))
            messages.append(msg)
            log_.append(entry)
        return {"tool_messages": messages, "tool_log": log_, "tool_queue": queue}

    def after_tools_exec(state: AgentState) -> str:
        return "approval" if state.get("tool_queue") else "tools_agent"

    def approval_node(state: AgentState) -> AgentState:
        call = state["tool_queue"][0]
        spec = bank.tool(call["name"])
        # Пауза графа: состояние сохраняется в checkpointer, клиент получает карточку действия.
        # При возобновлении узел выполняется заново и interrupt() возвращает решение сотрудника.
        decision = interrupt({
            "tool": call["name"],
            "args": call["args"],
            "destructive": bool(spec and spec.destructive),
            "description": spec.description if spec else "",
        })  # fmt: skip
        approved = isinstance(decision, dict) and decision.get("approved") is True
        if approved:
            # Ключ стабилен для этого диалога и вызова: если узел выполнится повторно
            # (сбой после вызова, до сохранения состояния), сервер не создаст дубль
            thread_id = get_config()["configurable"]["thread_id"]
            msg, entry = _execute(call, idempotency_key=f"{thread_id}:{call['id']}")
        else:
            msg = ToolMessage(tl.REJECTED, tool_call_id=call["id"], name=call["name"])
            entry = {**call, "status": "rejected"}
        return {
            "tool_messages": [*state.get("tool_messages", []), msg],
            "tool_log": [*state.get("tool_log", []), entry],
            "tool_queue": state["tool_queue"][1:],
        }

    def tools_answer_node(state: AgentState) -> AgentState:
        lang = state["lang"]
        log_ = state.get("tool_log", [])
        if log_ and all(c["name"] == "connect" for c in log_):
            text = tl.TOOL_FAILED[lang].format(error=log_[0]["error"])
            get_stream_writer()({"type": "token", "data": text})
            return {"answer": text, "hits": []}
        draft = state.get("tool_draft", "").strip()
        # Ответ модели-агента берём как есть, если он на нужном языке; иначе (казахский,
        # дрейф, лимит шагов) — пишем ответ по результатам вызовов моделью этого языка
        if draft and pick(answer_llm, lang) is (tool_llm or pick(answer_llm, "en")) and (
            language.matches_language(draft, lang)
        ):
            get_stream_writer()({"type": "token", "data": draft})
            return {"answer": draft, "hits": []}
        messages = tl.answer_messages(state["query"], log_, lang)
        return {"answer": answer(lang, messages), "hits": []}

    def unsupported_node(state: AgentState) -> AgentState:
        get_stream_writer()({"type": "token", "data": language.UNSUPPORTED_MESSAGE})
        return {"answer": language.UNSUPPORTED_MESSAGE, "hits": []}

    g = StateGraph(AgentState)
    g.add_node("route", telemetry.traced_node("route", route_node))
    g.add_node("retrieve", telemetry.traced_node("retrieve", retrieve_node))
    g.add_node("generate", telemetry.traced_node("generate", generate_node))
    g.add_node("chitchat", telemetry.traced_node("chitchat", chitchat_node))
    g.add_node("unsupported", telemetry.traced_node("unsupported", unsupported_node))
    g.add_node("sql_generate", telemetry.traced_node("sql_generate", sql_generate_node))
    g.add_node("sql_execute", telemetry.traced_node("sql_execute", sql_execute_node))
    g.add_node("sql_answer", telemetry.traced_node("sql_answer", sql_answer_node))
    g.add_node("sql_failed", telemetry.traced_node("sql_failed", sql_failed_node))
    g.add_node("tools_agent", telemetry.traced_node("tools_agent", tools_agent_node))
    g.add_node("tools_exec", telemetry.traced_node("tools_exec", tools_exec_node))
    g.add_node("approval", telemetry.traced_node("approval", approval_node))
    g.add_node("tools_answer", telemetry.traced_node("tools_answer", tools_answer_node))
    g.add_edge(START, "route")
    g.add_conditional_edges(
        "route",
        lambda s: s["route"],
        {
            "rag": "retrieve",
            "sql": "sql_generate",
            "tools": "tools_agent",
            "chat": "chitchat",
            "unsupported": "unsupported",
        },
    )
    g.add_edge("retrieve", "generate")
    g.add_edge("sql_generate", "sql_execute")
    g.add_conditional_edges("sql_execute", after_execute)
    g.add_conditional_edges("tools_agent", after_tools_agent)
    g.add_conditional_edges("tools_exec", after_tools_exec)
    g.add_edge("approval", "tools_exec")
    for node in ANSWER_NODES:
        g.add_edge(node, END)
    return g.compile(checkpointer=checkpointer)


@lru_cache
def get_checkpointer():
    """Состояние графа на время ожидания подтверждения — в PostgreSQL (переживает рестарт API)."""
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    from bankmate.config import get_settings

    pool = ConnectionPool(
        get_settings().database_url,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    saver = PostgresSaver(pool)
    saver.setup()
    return saver


@lru_cache
def get_graph():
    from bankmate.config import get_settings
    from bankmate.guardrails.guard import PiiGuardedModel, masking_enabled
    from bankmate.mcp_bank.client import McpBank

    answer_models = llm.get_answer_models()
    tool_model = llm.get_chat_model()
    fallback = answer_models["kk"] if answer_models["kk"] is not answer_models["ru"] else None
    if masking_enabled():
        # Внешний провайдер: номера карт, ИИН, телефоны заменяются метками до отправки
        answer_models = {lang: PiiGuardedModel(m) for lang, m in answer_models.items()}
        tool_model = PiiGuardedModel(tool_model)
        fallback = fallback and PiiGuardedModel(fallback)
    # JSON-режим для роутера: Ollama/OpenAI гарантируют синтаксически валидный JSON
    router_models = {
        lang: m.bind(response_format={"type": "json_object"}) for lang, m in answer_models.items()
    }
    url = get_settings().mcp_bank_url
    return build_graph(
        router_models,
        answer_models,
        rag.retrieve,
        GenBI(),
        bank=McpBank(url, get_settings().mcp_bank_token) if url else None,
        tool_llm=tool_model,
        checkpointer=get_checkpointer(),
        # резерв при дрейфе языка: модель другого семейства (gemma3 для qwen)
        fallback_llm=fallback,
    )


# ---------- выполнение со стримингом событий ----------

@dataclass
class AgentEvent:
    # route | sources | sql_query | sql_error | sql | tool | approval | token | reset | done
    type: str
    data: Any


def _config(thread_id: str | None, actor: str = "") -> dict:
    # actor — сотрудник из JWT шлюза; узлы читают его через get_config() для журналов MCP
    return {
        "configurable": {"thread_id": thread_id or str(uuid4()), "actor": actor},
        "callbacks": telemetry.llm_callbacks(),  # спаны вызовов LLM (если трассировка включена)
    }


def _events(graph, payload, config: dict) -> Iterator[AgentEvent]:
    answer = ""
    hits: list[Hit] = []
    sql_result: dict | None = None
    # после resume журнал вызовов уже есть в сохранённом состоянии: новые — только дописанные
    tool_log: list[dict] = (
        graph.get_state(config).values.get("tool_log", []) if graph.checkpointer else []
    )
    approval: dict | None = None
    for mode, chunk in graph.stream(payload, config, stream_mode=["updates", "custom"]):
        if mode == "custom":
            yield AgentEvent(chunk["type"], chunk["data"])
            continue
        for node, update in chunk.items():
            if node == "__interrupt__":  # граф ждёт решения сотрудника
                approval = {**update[0].value, "thread_id": config["configurable"]["thread_id"]}
                yield AgentEvent("approval", approval)
            elif node == "route":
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
            elif node in ("tools_exec", "approval", "tools_agent") and "tool_log" in update:
                new = update["tool_log"][len(tool_log):]
                tool_log = update["tool_log"]
                for entry in new:
                    yield AgentEvent("tool", entry)
            elif node in ANSWER_NODES:
                answer = update["answer"]
    yield AgentEvent(
        "done",
        {
            "answer": answer,
            "hits": hits,
            "sql_result": sql_result,
            "tools": tool_log,
            "pending": approval,
        },
    )


def run_stream(
    graph, question: str, history: list[dict], thread_id: str | None = None, actor: str = ""
) -> Iterator[AgentEvent]:
    """Стрим шагов графа: решение роутера, источники/SQL/вызовы инструментов, токены ответа.
    Если нужно подтверждение действия — событие approval и done с pending."""
    payload = {"question": question, "history": history}
    yield from _events(graph, payload, _config(thread_id, actor))


def resume_stream(
    graph, thread_id: str, approved: bool, actor: str = ""
) -> Iterator[AgentEvent]:
    """Продолжение графа после решения сотрудника по действию."""
    yield from _events(graph, Command(resume={"approved": approved}), _config(thread_id, actor))


def run(graph, question: str, history: list[dict], thread_id: str | None = None) -> AgentState:
    return graph.invoke({"question": question, "history": history}, _config(thread_id))
