"""Mock core-banking поверх данных Berka: то, что в банке отдавали бы АБС, CRM и сервис-деск.

Чтение — из схемы bank (загружается `make load-bank`), запись — в схему ops (тикеты,
блокировки карт). Функции принимают соединение, поэтому их легко тестировать отдельно от MCP.
"""

from datetime import date
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

OPS_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS ops;
CREATE TABLE IF NOT EXISTS ops.tickets (
    ticket_id   bigserial PRIMARY KEY,
    client_id   integer,
    subject     text NOT NULL,
    description text NOT NULL DEFAULT '',
    priority    text NOT NULL DEFAULT 'normal',
    status      text NOT NULL DEFAULT 'open',
    created_by  text NOT NULL DEFAULT 'bankmate',
    created_at  timestamptz NOT NULL DEFAULT now()
);
-- Журнал доступа: кто из сотрудников какие данные клиентов запрашивал (требование банков)
CREATE TABLE IF NOT EXISTS ops.access_log (
    id      bigserial PRIMARY KEY,
    at      timestamptz NOT NULL DEFAULT now(),
    actor   text NOT NULL,
    tool    text NOT NULL,
    args    jsonb NOT NULL DEFAULT '{}',
    status  text NOT NULL
);
-- Ключ идемпотентности: повтор того же подтверждённого вызова не создаёт второй тикет
ALTER TABLE ops.tickets ADD COLUMN IF NOT EXISTS idempotency_key text;
CREATE UNIQUE INDEX IF NOT EXISTS tickets_idempotency_key ON ops.tickets (idempotency_key);
CREATE TABLE IF NOT EXISTS ops.card_blocks (
    block_id   bigserial PRIMARY KEY,
    card_id    integer NOT NULL UNIQUE,
    reason     text NOT NULL,
    created_by text NOT NULL DEFAULT 'bankmate',
    created_at timestamptz NOT NULL DEFAULT now()
);
"""

PRIORITIES = ("low", "normal", "high", "critical")
LOAN_STATUS_TEXT = {
    "finished_ok": "кредит погашен без проблем",
    "finished_default": "кредит закрыт с невозвратом",
    "running_ok": "кредит выплачивается, просрочек нет",
    "running_debt": "кредит выплачивается, есть задолженность",
}
MAX_TRANSACTIONS = 50


class NotFoundError(LookupError):
    pass


CORE_ROLE = "bankmate_core"


def init_ops(conn: psycopg.Connection) -> None:
    conn.execute(OPS_SCHEMA)


def ensure_core_role(conn: psycopg.Connection, password: str) -> None:
    """Роль MCP-сервера: минимум прав для его инструментов.

    Читать bank, читать и добавлять записи в ops.tickets / ops.card_blocks. Без UPDATE/DELETE,
    без доступа к документам, загруженным таблицам и истории — даже ошибка в коде сервера
    не даст ему изменить данные банка или удалить тикет.
    """
    init_ops(conn)
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (CORE_ROLE,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    conn.execute(f"{verb} ROLE {CORE_ROLE} LOGIN PASSWORD '{password.replace(chr(39), '')}'")
    conn.execute("CREATE SCHEMA IF NOT EXISTS bank")
    conn.execute(f"GRANT USAGE ON SCHEMA bank, ops TO {CORE_ROLE}")
    conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA bank TO {CORE_ROLE}")
    conn.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA bank GRANT SELECT ON TABLES TO {CORE_ROLE}")
    conn.execute(f"GRANT SELECT, INSERT ON ops.tickets, ops.card_blocks TO {CORE_ROLE}")
    conn.execute(f"GRANT INSERT ON ops.access_log TO {CORE_ROLE}")  # только запись, без чтения
    conn.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA ops TO {CORE_ROLE}")
    conn.execute(f"ALTER ROLE {CORE_ROLE} SET statement_timeout = '10s'")


def _clean(value):
    """Decimal/date → JSON-совместимые типы."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _rows(conn: psycopg.Connection, sql: str, params=()) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        return [_clean(r) for r in cur.execute(sql, params).fetchall()]


def log_access(conn: psycopg.Connection, actor: str, tool: str, args: dict, status: str) -> None:
    conn.execute(
        "INSERT INTO ops.access_log (actor, tool, args, status) VALUES (%s, %s, %s, %s)",
        (actor[:100], tool, Jsonb({k: v for k, v in args.items() if v is not None}), status),
    )


def get_client_profile(conn: psycopg.Connection, client_id: int) -> dict:
    clients = _rows(
        conn,
        """SELECT c.client_id, CASE c.gender WHEN 'F' THEN 'female' ELSE 'male' END AS gender,
                  c.birth_date, date_part('year', age(DATE '1999-01-01', c.birth_date))::int
                      AS age_on_1999_01_01,
                  d.name AS district, d.region
           FROM bank.clients c JOIN bank.districts d USING (district_id)
           WHERE c.client_id = %s""",
        (client_id,),
    )
    if not clients:
        raise NotFoundError(f"Client {client_id} not found")
    profile = clients[0]
    profile["accounts"] = _rows(
        conn,
        """SELECT a.account_id, disp.type AS role, a.statement_frequency, a.opened_date,
                  (SELECT t.balance_after FROM bank.transactions t
                   WHERE t.account_id = a.account_id
                   ORDER BY t.trans_date DESC, t.trans_id DESC LIMIT 1) AS last_balance
           FROM bank.dispositions disp JOIN bank.accounts a USING (account_id)
           WHERE disp.client_id = %s ORDER BY a.account_id""",
        (client_id,),
    )
    profile["cards"] = _rows(
        conn,
        """SELECT k.card_id, k.type, k.issued_date, disp.account_id,
                  (b.card_id IS NOT NULL) AS blocked
           FROM bank.cards k JOIN bank.dispositions disp USING (disp_id)
           LEFT JOIN ops.card_blocks b ON b.card_id = k.card_id
           WHERE disp.client_id = %s ORDER BY k.card_id""",
        (client_id,),
    )
    profile["loans"] = _rows(
        conn,
        """SELECT l.loan_id, l.account_id, l.amount, l.status
           FROM bank.loans l JOIN bank.dispositions disp USING (account_id)
           WHERE disp.client_id = %s ORDER BY l.loan_id""",
        (client_id,),
    )
    profile["open_tickets"] = _rows(
        conn,
        "SELECT ticket_id, subject, priority, created_at::date AS created "
        "FROM ops.tickets WHERE client_id = %s AND status = 'open' ORDER BY ticket_id",
        (client_id,),
    )
    profile["currency"] = "CZK"
    return profile


def get_account_transactions(
    conn: psycopg.Connection,
    account_id: int | None = None,
    client_id: int | None = None,
    limit: int = 10,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """Операции по счёту или по всем счетам клиента (маленькие модели путают client_id и
    account_id — проще принять оба, чем заставлять модель делать лишний шаг)."""
    if account_id is None and client_id is None:
        raise ValueError("pass account_id or client_id")
    if account_id is not None:
        accounts = [r["account_id"] for r in _rows(
            conn, "SELECT account_id FROM bank.accounts WHERE account_id = %s", (account_id,))]
        if not accounts:
            raise NotFoundError(f"Account {account_id} not found")
    else:
        accounts = [r["account_id"] for r in _rows(
            conn, "SELECT account_id FROM bank.dispositions WHERE client_id = %s", (client_id,))]
        if not accounts:
            raise NotFoundError(f"Client {client_id} not found")
    limit = max(1, min(int(limit), MAX_TRANSACTIONS))
    rows = _rows(
        conn,
        """SELECT account_id, trans_id, trans_date, direction, operation, amount, balance_after,
                  purpose
           FROM bank.transactions
           WHERE account_id = ANY(%s)
             AND (%s::date IS NULL OR trans_date >= %s::date)
             AND (%s::date IS NULL OR trans_date <= %s::date)
           ORDER BY trans_date DESC, trans_id DESC LIMIT %s""",
        (accounts, date_from, date_from, date_to, date_to, limit),
    )
    return {
        "client_id": client_id,
        "account_ids": accounts,
        "currency": "CZK",
        "count": len(rows),
        "transactions": rows,
        "note": "newest first; data covers 1993-1998",
    }  # fmt: skip


def get_loan_status(conn: psycopg.Connection, account_id: int) -> dict:
    loans = _rows(
        conn,
        """SELECT loan_id, account_id, granted_date, amount, duration_months, monthly_payment,
                  status,
                  (granted_date + make_interval(months => duration_months))::date AS maturity_date
           FROM bank.loans WHERE account_id = %s""",
        (account_id,),
    )
    if not loans:
        raise NotFoundError(f"No loan for account {account_id}")
    loan = loans[0]
    loan["status_description"] = LOAN_STATUS_TEXT.get(loan["status"], loan["status"])
    loan["currency"] = "CZK"
    return loan


def create_ticket(
    conn: psycopg.Connection,
    subject: str,
    description: str = "",
    client_id: int | None = None,
    priority: str = "normal",
    idempotency_key: str | None = None,
    created_by: str = "bankmate",
) -> dict:
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
    if not subject.strip():
        raise ValueError("subject is required")
    if client_id is not None and not _rows(
        conn, "SELECT 1 FROM bank.clients WHERE client_id = %s", (client_id,)
    ):
        raise NotFoundError(f"Client {client_id} not found")
    returning = "ticket_id, client_id, subject, priority, status, created_by, created_at::text"
    row = _rows(
        conn,
        f"""INSERT INTO ops.tickets
                (client_id, subject, description, priority, idempotency_key, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING {returning}""",
        (client_id, subject.strip()[:200], description.strip()[:2000], priority,
         idempotency_key, created_by),
    )
    if row:
        return row[0]
    # Тот же ключ уже был: возвращаем ранее созданный тикет, а не создаём второй
    existing = _rows(
        conn,
        f"SELECT {returning} FROM ops.tickets WHERE idempotency_key = %s",
        (idempotency_key,),
    )[0]
    return {**existing, "duplicate_request": True}


def list_tickets(conn: psycopg.Connection, client_id: int | None = None) -> dict:
    rows = _rows(
        conn,
        """SELECT ticket_id, client_id, subject, priority, status, created_at::text
           FROM ops.tickets WHERE %s::int IS NULL OR client_id = %s
           ORDER BY ticket_id DESC LIMIT 20""",
        (client_id, client_id),
    )
    return {"count": len(rows), "tickets": rows}


def block_card(
    conn: psycopg.Connection,
    reason: str,
    card_id: int | None = None,
    client_id: int | None = None,
    created_by: str = "bankmate",
) -> dict:
    """Блокировка по номеру карты или по клиенту (если у клиента ровно одна карта)."""
    if not reason.strip():
        raise ValueError("reason is required")
    if card_id is None and client_id is None:
        raise ValueError("pass card_id or client_id")
    if card_id is None:
        cards = [r["card_id"] for r in _rows(
            conn,
            """SELECT k.card_id FROM bank.cards k JOIN bank.dispositions d USING (disp_id)
               WHERE d.client_id = %s ORDER BY k.card_id""",
            (client_id,),
        )]  # fmt: skip
        if not cards:
            raise NotFoundError(f"Client {client_id} has no cards")
        if len(cards) > 1:
            raise ValueError(f"Client {client_id} has several cards {cards}: pass card_id")
        card_id = cards[0]
    elif not _rows(conn, "SELECT 1 FROM bank.cards WHERE card_id = %s", (card_id,)):
        raise NotFoundError(f"Card {card_id} not found")
    row = _rows(
        conn,
        """INSERT INTO ops.card_blocks (card_id, reason, created_by) VALUES (%s, %s, %s)
           ON CONFLICT (card_id) DO NOTHING
           RETURNING block_id, card_id, reason, created_by, created_at::text""",
        (card_id, reason.strip()[:500], created_by),
    )
    if not row:
        return {"card_id": card_id, "status": "already_blocked"}
    return {**row[0], "status": "blocked"}
