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

from bankmate import db, telemetry
from bankmate.agent.client import AgentUnavailableError, get_agent
from bankmate.agent.graph import AgentEvent
from bankmate.agent.memory import get_memory
from bankmate.auth import store as users
from bankmate.auth.deps import (
    ROLE_NAMES,
    CurrentSession,
    CurrentUser,
    Operator,
    Supervisor,
    check_login_rate,
    own_session,
    record_login_failure,
    reset_login_failures,
    revoke,
    role_requirement,
)
from bankmate.auth.security import User, issue_token
from bankmate.config import get_settings
from bankmate.genbi import catalog, uploads
from bankmate.guardrails.guard import install_log_redaction
from bankmate.ingestion.jobs import TOPICS, Job, UploadEvent, delete_blob, get_jobs, put_blob
from bankmate.ingestion.kafka import PublishError, get_publisher
from bankmate.ingestion.processor import PERMANENT_ERRORS, process
from bankmate.rag import store
from bankmate.rag.parsers import SUPPORTED_EXTENSIONS

log = logging.getLogger("bankmate")
WEB_DIR = Path(__file__).resolve().parents[3] / "web"


@asynccontextmanager
async def lifespan(_: FastAPI):
    install_log_redaction()  # PII в логи не попадает
    db.init_schema()
    db.get_pool()
    get_agent()  # gRPC-канал к agent-service или граф в процессе (AGENT_GRPC_URL пуст)
    yield
    db.get_pool().close()
    telemetry.shutdown()


telemetry.setup("api")  # до создания пулов БД, Redis и gRPC-канала
app = FastAPI(title="BankMate API", version="0.6.0", lifespan=lifespan)
telemetry.instrument_fastapi(app)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


def required_role(pending: dict) -> str:
    """Кто может подтвердить действие: необратимое — супервайзер, остальные — операционист."""
    return "supervisor" if pending.get("destructive") else "operator"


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


# ---------- вход ----------


@app.post("/auth/login")
def login(req: LoginRequest) -> dict:
    check_login_rate(req.username)
    user = users.authenticate(req.username, req.password)
    if user is None:
        record_login_failure(req.username)
        users.audit(None, "login_failed", {"username": req.username})
        raise HTTPException(401, "Неверный логин или пароль")
    reset_login_failures(req.username)
    users.audit(user, "login")
    return {"access_token": issue_token(user), "token_type": "bearer", "user": _user_info(user)}


def _user_info(user: User) -> dict:
    return {"username": user.username, "name": user.full_name, "role": user.role,
            "role_name": ROLE_NAMES[user.role]}  # fmt: skip


@app.post("/auth/logout", status_code=204)
def logout(session: CurrentSession) -> None:
    user, claims = session
    revoke(claims)
    users.audit(user, "logout")


@app.get("/auth/me")
def me(user: CurrentUser) -> dict:
    return _user_info(user)


@app.get("/audit")
def audit_log(_: Supervisor, limit: int = 100, actor: str | None = None) -> list[dict]:
    """Журнал аудита (только супервайзер)."""
    return users.read_audit(min(max(limit, 1), 500), actor)


# ---------- документы ----------


def _enqueue(kind: str, file: UploadFile, user: User) -> JSONResponse:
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
    job = Job(str(uuid4()), kind, filename, owner=user.username)
    users.audit(user, f"{kind}_upload", {"job_id": job.job_id, "filename": filename,
                                         "size": len(data)})  # fmt: skip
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
def upload_document(file: UploadFile, user: Operator) -> JSONResponse:
    """Документ для базы знаний → задача; статус — GET /jobs/{job_id}."""
    return _enqueue("document", file, user)


@app.get("/jobs/{job_id}")
def get_job(job_id: UUID, user: CurrentUser) -> dict:
    job = get_jobs().get(str(job_id))
    if job is None or (job.owner and job.owner != user.username):
        raise HTTPException(404, "Задача не найдена")
    return asdict(job)


@app.get("/documents")
def get_documents(_: CurrentUser) -> list[dict]:
    return [d.__dict__ for d in store.list_documents()]


@app.delete("/documents/{doc_id}", status_code=204)
def remove_document(doc_id: int, user: Operator) -> None:
    if not store.delete_document(doc_id):
        raise HTTPException(404, "Документ не найден")
    users.audit(user, "document_delete", {"document_id": doc_id})


# ---------- таблицы для аналитики (GenBI) ----------


@app.post("/datasets", status_code=202)
def upload_dataset(file: UploadFile, user: Operator) -> JSONResponse:
    """Таблица CSV/XLSX для аналитики → задача; статус — GET /jobs/{job_id}."""
    return _enqueue("dataset", file, user)


@app.get("/datasets")
def list_datasets(_: CurrentUser) -> list[dict]:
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
def delete_dataset(table: str, user: Operator) -> None:
    with db.get_pool().connection() as conn:
        if not uploads.drop_dataset(conn, table):
            raise HTTPException(404, "Таблица не найдена (удалять можно только загруженные)")
    users.audit(user, "dataset_delete", {"table": table})


# ---------- сессии ----------


@app.get("/sessions/{session_id}/messages")
def get_session_messages(session_id: UUID, user: CurrentUser) -> list[dict]:
    own_session(str(session_id), user)
    return get_memory().load(str(session_id))


@app.get("/sessions/{session_id}/pending")
def get_session_pending(session_id: UUID, user: CurrentUser) -> dict | None:
    """Действие, ожидающее подтверждения (чтобы показать карточку после перезагрузки)."""
    own_session(str(session_id), user)
    pending = get_memory().get_pending(str(session_id))
    return pending and _public_pending(pending)


@app.delete("/sessions/{session_id}", status_code=204)
def clear_session(session_id: UUID, user: CurrentUser) -> None:
    own_session(str(session_id), user)
    get_memory().clear(str(session_id))


def _public_pending(pending: dict) -> dict:
    """Карточка для клиента: без thread_id, с ролью, нужной для подтверждения."""
    role = required_role(pending)
    return {**{k: v for k, v in pending.items() if k != "thread_id"},
            "required_role": role, "required_role_name": role_requirement(role)}  # fmt: skip


# ---------- чат ----------


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, user: CurrentUser) -> ChatResponse:
    sid = str(req.session_id or uuid4())
    own_session(sid, user)
    history = get_memory().load(sid)
    route, query = "rag", req.question
    done: dict = {}
    try:
        events = list(get_agent().chat(req.question, history, actor=user.username))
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
    stored = {**pending, "question": question, "route": route}
    get_memory().set_pending(sid, stored)
    return _public_pending(stored)


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stream_events(
    sid: str,
    question: str,
    events: Iterator[AgentEvent],
    route: str,
    restore_pending: dict | None = None,
    user: User | None = None,
):
    """AgentEvent → SSE; по done сохраняет ход в историю или ожидающее действие."""
    try:
        for ev in events:
            if ev.type == "route":
                route = ev.data["route"]
                yield _sse("route", ev.data)
            elif ev.type == "sources":
                yield _sse("sources", [s.model_dump() for s in _sources(ev.data)])
            elif ev.type in ("sql_query", "sql_error", "sql", "tool", "token", "guardrail"):
                yield _sse(ev.type, ev.data)
            elif ev.type == "reset":  # перегенерация из-за смены языка — клиент стирает текст
                yield _sse("reset", None)
            elif ev.type == "done":
                d = ev.data
                pending = _store_pending(sid, question, route, d["pending"])
                if pending:
                    yield _sse("approval", pending)
                else:
                    if restore_pending:  # итог подтверждённого/отклонённого действия — в аудит
                        users.audit(user, "action_result", {
                            "tool": restore_pending["tool"],
                            "calls": [{k: c.get(k) for k in ("name", "status", "error")}
                                      for c in d["tools"][-1:]],
                        }, session_id=sid)  # fmt: skip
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
def chat_stream(req: ChatRequest, user: CurrentUser) -> StreamingResponse:
    """SSE: session → route → [sources | sql_query → (sql_error → sql_query)… → sql | tool…]
    → [approval (ждём POST /chat/resume/stream) | token… [reset → token…]] → done (или error)."""
    sid = str(req.session_id or uuid4())
    own_session(sid, user)
    history = get_memory().load(sid)
    if get_memory().pop_pending(sid):  # новый вопрос вместо ответа на карточку = отказ
        log.info("pending action in session %s dropped by a new question", sid)

    def events() -> Iterator[str]:
        yield _sse("session", {"session_id": sid})
        stream = get_agent().chat(req.question, history, actor=user.username)
        yield from _stream_events(sid, req.question, stream, "rag", user=user)

    return StreamingResponse(events(), media_type="text/event-stream")


@app.post("/chat/resume/stream")
def chat_resume_stream(
    req: ResumeRequest, user: CurrentUser
) -> StreamingResponse:
    """Решение сотрудника по действию → граф продолжается с места остановки (SSE как у /chat/stream).

    Отклонить может владелец диалога с любой ролью; подтвердить — только с нужной ролью
    (необратимое действие — супервайзер). Решение пишется в журнал аудита до выполнения.
    """
    sid = str(req.session_id)
    own_session(sid, user)
    pending = get_memory().get_pending(sid)
    if not pending:
        raise HTTPException(404, "Нет действия, ожидающего подтверждения")
    role = required_role(pending)
    if req.approved and not user.can(role):
        users.audit(user, "action_denied", {"tool": pending["tool"], "args": pending["args"],
                                            "required_role": role}, session_id=sid)  # fmt: skip
        raise HTTPException(403, f"Подтвердить может только {role_requirement(role)}")
    pending = get_memory().pop_pending(sid)  # одноразово: GETDEL
    if not pending:
        raise HTTPException(404, "Нет действия, ожидающего подтверждения")
    users.audit(user, "action_approved" if req.approved else "action_rejected",
                {"tool": pending["tool"], "args": pending["args"],
                 "destructive": pending.get("destructive", False)}, session_id=sid)  # fmt: skip

    def events() -> Iterator[str]:
        yield _sse("session", {"session_id": sid})
        stream = get_agent().resume(pending["thread_id"], req.approved, actor=user.username)
        yield from _stream_events(sid, pending["question"], stream, pending["route"], pending, user)

    return StreamingResponse(events(), media_type="text/event-stream")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    # Для клиентов, которые не читают <link rel="icon"> и запрашивают /favicon.ico напрямую
    return FileResponse(WEB_DIR / "favicon-32.png", media_type="image/png")


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
