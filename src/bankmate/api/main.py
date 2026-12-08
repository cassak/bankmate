import json
import logging
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path, PurePath
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from bankmate import db
from bankmate.agent.client import AgentUnavailableError, get_agent
from bankmate.agent.graph import AgentEvent
from bankmate.agent.memory import get_memory
from bankmate.config import get_settings
from bankmate.genbi import catalog, uploads
from bankmate.ingestion.jobs import TOPICS, Job, UploadEvent, delete_blob, get_jobs, put_blob
from bankmate.ingestion.kafka import PublishError, get_publisher
from bankmate.ingestion.processor import PERMANENT_ERRORS, process
from bankmate.rag import store
from bankmate.rag.parsers import SUPPORTED_EXTENSIONS

log = logging.getLogger("bankmate")
WEB_DIR = Path(__file__).resolve().parents[3] / "web"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_schema()
    db.get_pool()
    get_agent()  # gRPC-канал к agent-service или граф в процессе (AGENT_GRPC_URL пуст)
    yield
    db.get_pool().close()


app = FastAPI(title="BankMate API", version="0.4.0", lifespan=lifespan)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    session_id: UUID | None = None  # нет — создаётся новая сессия


class ResumeRequest(BaseModel):
    session_id: UUID
    approved: bool


class Source(BaseModel):
    n: int
    document_id: int
    filename: str
    page: int | None
    snippet: str
    score: float


class ChatResponse(BaseModel):
    session_id: UUID
    route: str
    query: str
    answer: str
    sources: list[Source]
    sql: dict | None = None  # GenBI: {sql, columns, rows, row_count, truncated, chart}
    tools: list[dict] = []  # вызовы инструментов банковских систем (MCP)
    pending: dict | None = None  # действие ждёт подтверждения: POST /chat/resume


MEMORY_SQL_ROWS = 50  # в истории храним усечённый результат — для перерисовки после перезагрузки


def _sources(hits: list[dict]) -> list[Source]:
    return [
        Source(
            n=i,
            document_id=h["document_id"],
            filename=h["filename"],
            page=h["page"],
            snippet=h["content"][:400],
            score=round(h["score"], 4),
        )
        for i, h in enumerate(hits, 1)
    ]


def _save_turn(
    sid: str,
    question: str,
    answer: str,
    route: str,
    sources: list[Source],
    sql_result: dict | None = None,
    tools: list[dict] | None = None,
) -> None:
    assistant = {
        "role": "assistant",
        "content": answer,
        "route": route,
        "sources": [s.model_dump() for s in sources],
    }
    if sql_result:
        assistant["sql"] = {**sql_result, "rows": sql_result["rows"][:MEMORY_SQL_ROWS]}
    if tools:  # без полных результатов: в истории нужны только сами вызовы и их статус
        assistant["tools"] = [
            {k: c.get(k) for k in ("name", "args", "status", "error")} for c in tools
        ]
    get_memory().append(sid, {"role": "user", "content": question}, assistant)


@app.get("/health")
def health() -> dict:
    with db.get_pool().connection() as conn:
        conn.execute("SELECT 1")
    get_memory().ping()
    s = get_settings()
    return {
        "status": "ok",
        "llm": {"provider": s.llm_provider, "model": s.llm_model, "model_kk": s.llm_model_kk},
        "embeddings": {"provider": s.embed_provider or s.llm_provider, "model": s.embed_model},
        "agent": "grpc" if s.agent_grpc_url else "in-process",
        "ingestion": "kafka" if s.kafka_bootstrap else "inline",
    }


# ---------- документы ----------


def _enqueue(kind: str, file: UploadFile) -> JSONResponse:
    """Загрузка через очередь: файл → PostgreSQL (claim check), событие → Kafka, ответ 202.

    Без Kafka (KAFKA_BOOTSTRAP пуст) файл обрабатывается сразу и ответ — 201 с результатом.
    """
    data = file.file.read()
    if len(data) > get_settings().max_upload_mb * 1024 * 1024:
        raise HTTPException(413, "Файл слишком большой")
    filename = file.filename or ("dataset.csv" if kind == "dataset" else "upload")
    # Формат проверяем до очереди: ошибку, которую видно по имени файла, отдаём сразу
    allowed = uploads.SUPPORTED if kind == "dataset" else SUPPORTED_EXTENSIONS
    if PurePath(filename).suffix.lower() not in allowed:
        raise HTTPException(422, f"Формат не поддерживается. Поддерживаются: {', '.join(sorted(allowed))}")
    job = Job(str(uuid4()), kind, filename)
    publisher = get_publisher()

    if publisher is None:
        event = UploadEvent(job.job_id, kind, "", filename, len(data))
        try:
            job.result, job.status = process(event, data), "done"
        except PERMANENT_ERRORS as e:
            raise HTTPException(422, str(e)) from e
        return JSONResponse(asdict(job), status_code=201)

    with db.get_pool().connection() as conn:
        blob_id = put_blob(conn, filename, data)
    get_jobs().save(job)
    event = UploadEvent(job.job_id, kind, blob_id, filename, len(data))
    try:
        get_publisher().publish(TOPICS[kind], key=job.job_id, value=event.to_bytes())
    except PublishError as e:
        log.error("publish failed: %s", e)
        with db.get_pool().connection() as conn:
            delete_blob(conn, blob_id)
        get_jobs().update(job.job_id, status="failed", error="Очередь загрузки недоступна")
        raise HTTPException(503, "Очередь загрузки недоступна, повторите позже") from e
    return JSONResponse(asdict(job), status_code=202)


@app.post("/documents", status_code=202)
def upload_document(file: UploadFile) -> JSONResponse:
    """Документ для базы знаний → задача; статус — GET /jobs/{job_id}."""
    return _enqueue("document", file)


@app.get("/jobs/{job_id}")
def get_job(job_id: UUID) -> dict:
    job = get_jobs().get(str(job_id))
    if job is None:
        raise HTTPException(404, "Задача не найдена")
    return asdict(job)


@app.get("/documents")
def get_documents() -> list[dict]:
    return [d.__dict__ for d in store.list_documents()]


@app.delete("/documents/{doc_id}", status_code=204)
def remove_document(doc_id: int) -> None:
    if not store.delete_document(doc_id):
        raise HTTPException(404, "Документ не найден")


# ---------- таблицы для аналитики (GenBI) ----------


@app.post("/datasets", status_code=202)
def upload_dataset(file: UploadFile) -> JSONResponse:
    """Таблица CSV/XLSX для аналитики → задача; статус — GET /jobs/{job_id}."""
    return _enqueue("dataset", file)


@app.get("/datasets")
def list_datasets() -> list[dict]:
    return [
        {
            "table": t.qualified,
            "comment": t.comment,
            "rows": t.rows,
            "columns": len(t.columns),
            "deletable": t.schema == uploads.SCHEMA,
        }
        for t in catalog.load_tables()
    ]


@app.delete("/datasets/{table}", status_code=204)
def delete_dataset(table: str) -> None:
    with db.get_pool().connection() as conn:
        if not uploads.drop_dataset(conn, table):
            raise HTTPException(404, "Таблица не найдена (удалять можно только загруженные)")


# ---------- сессии ----------


@app.get("/sessions/{session_id}/messages")
def get_session_messages(session_id: UUID) -> list[dict]:
    return get_memory().load(str(session_id))


@app.get("/sessions/{session_id}/pending")
def get_session_pending(session_id: UUID) -> dict | None:
    """Действие, ожидающее подтверждения (чтобы показать карточку после перезагрузки)."""
    pending = get_memory().get_pending(str(session_id))
    return pending and {k: v for k, v in pending.items() if k != "thread_id"}


@app.delete("/sessions/{session_id}", status_code=204)
def clear_session(session_id: UUID) -> None:
    get_memory().clear(str(session_id))


# ---------- чат ----------


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest) -> ChatResponse:
    sid = str(req.session_id or uuid4())
    history = get_memory().load(sid)
    route, query = "rag", req.question
    done: dict = {}
    try:
        events = list(get_agent().chat(req.question, history))
    except AgentUnavailableError as e:
        raise HTTPException(503, f"Агент недоступен: {e}") from e
    for ev in events:
        if ev.type == "route":
            route, query = ev.data["route"], ev.data["query"]
        elif ev.type == "done":
            done = ev.data
    sources = _sources(done.get("hits", []))
    pending = _store_pending(sid, req.question, route, done.get("pending"))
    if not pending:
        _save_turn(sid, req.question, done["answer"], route, sources, done["sql_result"],
                   done["tools"])  # fmt: skip
    return ChatResponse(
        session_id=sid,
        route=route,
        query=query,
        answer=done.get("answer", ""),
        sources=sources,
        sql=done.get("sql_result"),
        tools=done.get("tools", []),
        pending=pending,
    )


def _store_pending(sid: str, question: str, route: str, pending: dict | None) -> dict | None:
    """Граф остановился на подтверждении: запоминаем thread_id в Redis (клиенту его не отдаём —
    продолжить можно только своё ожидающее действие и только один раз)."""
    if not pending:
        return None
    get_memory().set_pending(sid, {**pending, "question": question, "route": route})
    return {k: v for k, v in pending.items() if k != "thread_id"}


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stream_events(
    sid: str,
    question: str,
    events: Iterator[AgentEvent],
    route: str,
    restore_pending: dict | None = None,
):
    """AgentEvent → SSE; по done сохраняет ход в историю или ожидающее действие."""
    try:
        for ev in events:
            if ev.type == "route":
                route = ev.data["route"]
                yield _sse("route", ev.data)
            elif ev.type == "sources":
                yield _sse("sources", [s.model_dump() for s in _sources(ev.data)])
            elif ev.type in ("sql_query", "sql_error", "sql", "tool", "token"):
                yield _sse(ev.type, ev.data)
            elif ev.type == "reset":  # перегенерация из-за смены языка — клиент стирает текст
                yield _sse("reset", None)
            elif ev.type == "done":
                d = ev.data
                pending = _store_pending(sid, question, route, d["pending"])
                if pending:
                    yield _sse("approval", pending)
                else:
                    _save_turn(sid, question, d["answer"], route, _sources(d["hits"]),
                               d["sql_result"], d["tools"])  # fmt: skip
    except AgentUnavailableError as e:
        log.warning("agent unavailable: %s", e)
        if restore_pending:  # действие не выполнено — карточка подтверждения остаётся в силе
            get_memory().set_pending(sid, restore_pending)
        yield _sse("error", "Агент временно недоступен, повторите позже")
    except Exception as e:  # ошибка посреди стрима — отдаём клиенту, а не рвём соединение
        log.exception("agent stream failed")
        yield _sse("error", str(e))
    yield _sse("done", None)


@app.post("/chat/stream")
def chat_stream(req: ChatRequest) -> StreamingResponse:
    """SSE: session → route → [sources | sql_query → (sql_error → sql_query)… → sql | tool…]
    → [approval (ждём POST /chat/resume/stream) | token… [reset → token…]] → done (или error)."""
    sid = str(req.session_id or uuid4())
    history = get_memory().load(sid)
    if get_memory().pop_pending(sid):  # новый вопрос вместо ответа на карточку = отказ
        log.info("pending action in session %s dropped by a new question", sid)

    def events() -> Iterator[str]:
        yield _sse("session", {"session_id": sid})
        stream = get_agent().chat(req.question, history)
        yield from _stream_events(sid, req.question, stream, "rag")

    return StreamingResponse(events(), media_type="text/event-stream")


@app.post("/chat/resume/stream")
def chat_resume_stream(req: ResumeRequest) -> StreamingResponse:
    """Решение сотрудника по действию → граф продолжается с места остановки (SSE как у /chat/stream)."""
    sid = str(req.session_id)
    pending = get_memory().pop_pending(sid)
    if not pending:
        raise HTTPException(404, "Нет действия, ожидающего подтверждения")

    def events() -> Iterator[str]:
        yield _sse("session", {"session_id": sid})
        stream = get_agent().resume(pending["thread_id"], req.approved)
        yield from _stream_events(sid, pending["question"], stream, pending["route"], pending)

    return StreamingResponse(events(), media_type="text/event-stream")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
