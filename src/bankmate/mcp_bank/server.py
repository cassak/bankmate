"""MCP-сервер «банковские системы» (Model Context Protocol, streamable HTTP).

Отдельный сервис: агент BankMate подключается к нему как MCP-клиент, но подключить его можно
и к любому другому MCP-клиенту (Claude Code, Claude Desktop, MCP Inspector):

    MCP_BANK_TOKEN=... python -m bankmate.mcp_bank.server     # http://0.0.0.0:8100/mcp

Безопасность:
- каждый запрос — с заголовком `Authorization: Bearer <MCP_BANK_TOKEN>`, без токена сервер
  не запускается (fail closed): подтверждение действий делает агент, поэтому прямой доступ
  к серверу в обход агента должен быть закрыт;
- в БД сервер ходит под ролью bankmate_core (чтение bank, только INSERT в ops);
- create_ticket идемпотентен по ключу из `_meta` запроса (повтор не создаёт дубль).

Аннотации инструментов (readOnlyHint / destructiveHint) — часть протокола: по ним агент решает,
какие вызовы выполнять сразу, а какие — только после подтверждения человеком.
"""

import hmac
import json
import logging
import os
import sys
import time
from functools import lru_cache

import psycopg
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from psycopg_pool import ConnectionPool

from bankmate.config import get_settings
from bankmate.mcp_bank import core

log = logging.getLogger("bankmate.mcp_bank")

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

mcp = MCPServer(
    name="bankmate-bank",
    title="BankMate core banking (mock)",
    instructions=(
        "Mock core-banking, CRM and service desk over the anonymized Berka bank dataset "
        "(1993-1998, CZK). Read tools are safe; create_ticket and block_card change data."
    ),
)


IDEMPOTENCY_META_KEY = "io.bankmate/idempotency-key"
MIN_TOKEN_LENGTH = 16


@lru_cache
def pool() -> ConnectionPool:
    return ConnectionPool(get_settings().database_url, min_size=1, max_size=5, open=True)


def wait_for_db(timeout: float = 90) -> None:
    """Роль bankmate_core создаёт API при старте — ждём, пока она появится."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with psycopg.connect(get_settings().database_url, connect_timeout=3) as conn:
                conn.execute("SELECT 1 FROM ops.tickets LIMIT 1")
            return
        except psycopg.Error as e:
            if time.monotonic() > deadline:
                raise
            log.info("waiting for database role and ops schema: %s", str(e).strip()[:120])
            time.sleep(2)


def _run(fn, *args, **kwargs):
    # Ожидаемые ошибки (нет клиента, неверный приоритет) отдаём модели текстом, чтобы она
    # могла исправиться или объяснить пользователю; остальные MCP SDK скрывает
    try:
        with pool().connection() as conn:
            return fn(conn, *args, **kwargs)
    except (core.NotFoundError, ValueError) as e:
        raise ToolError(str(e)) from e


@mcp.tool(annotations=READ)
def get_client_profile(client_id: int) -> dict:
    """Client profile: gender, age, district, accounts (with last balance), cards, loans and
    open tickets. Use when the user asks about a specific client by id."""
    return _run(core.get_client_profile, client_id)


@mcp.tool(annotations=READ)
def get_account_transactions(
    account_id: int | None = None,
    client_id: int | None = None,
    limit: int = 10,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """Latest transactions (newest first, max 50) of one account (account_id) or of all
    accounts of a client (client_id) — pass exactly one of them. Dates are YYYY-MM-DD.
    direction: credit (incoming) / debit (outgoing)."""
    return _run(core.get_account_transactions, account_id, client_id, limit, date_from, date_to)


@mcp.tool(annotations=READ)
def get_loan_status(account_id: int) -> dict:
    """Loan of an account: amount, term, monthly payment, maturity date and repayment status."""
    return _run(core.get_loan_status, account_id)


@mcp.tool(annotations=READ)
def list_tickets(client_id: int | None = None) -> dict:
    """Service-desk tickets (latest 20), optionally only for one client."""
    return _run(core.list_tickets, client_id)


def _meta_value(ctx: Context, key: str) -> str | None:
    meta = ctx.request_context.meta
    if meta is None:
        return None
    data = meta if isinstance(meta, dict) else (meta.model_extra or {})
    value = data.get(key)
    return str(value)[:200] if value else None


@mcp.tool(annotations=WRITE)
def create_ticket(
    ctx: Context,
    subject: str,
    description: str = "",
    client_id: int | None = None,
    priority: str = "normal",
) -> dict:
    """Create a service-desk ticket (e.g. a request to check suspicious transactions).
    priority: low | normal | high | critical. Requires confirmation by the employee."""
    # Ключ — в _meta запроса, а не в аргументах: модель его не видит и не может испортить
    key = _meta_value(ctx, IDEMPOTENCY_META_KEY)
    return _run(core.create_ticket, subject, description, client_id, priority, key)


@mcp.tool(annotations=DESTRUCTIVE)
def block_card(reason: str, card_id: int | None = None, client_id: int | None = None) -> dict:
    """Block a payment card. Pass card_id if it is known from get_client_profile, otherwise
    client_id (works when the client has exactly one card). Never guess ids.
    Irreversible in this demo. Requires confirmation by the employee."""
    return _run(core.block_card, reason, card_id, client_id)


class BearerAuth:
    """ASGI-middleware: пропускает только запросы с верным Bearer-токеном.

    Чистый ASGI (а не BaseHTTPMiddleware), чтобы не ломать SSE-стриминг MCP.
    Сравнение — за постоянное время (hmac.compare_digest), чтобы токен нельзя было
    подобрать по времени ответа.
    """

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                body = json.dumps({"error": "unauthorized"}).encode()
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                ]})  # fmt: skip
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def build_app(token: str):
    # Защита от DNS rebinding: принимаем только известные имена хоста (localhost и имя сервиса)
    hosts = os.environ.get("MCP_ALLOWED_HOSTS", "localhost:*,127.0.0.1:*,mcp-bank:*").split(",")
    app = mcp.streamable_http_app(
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[]),
    )
    return BearerAuth(app, token)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    token = os.environ.get("MCP_BANK_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        sys.exit(f"MCP_BANK_TOKEN is not set (min {MIN_TOKEN_LENGTH} chars): run `make env`")
    wait_for_db()
    uvicorn.run(build_app(token), host="0.0.0.0", port=int(os.environ.get("MCP_PORT", "8100")))


if __name__ == "__main__":
    main()
