"""Пользователи и журнал аудита в PostgreSQL."""

import logging
import secrets

import psycopg
from psycopg.types.json import Jsonb

from bankmate import db
from bankmate.auth.security import ROLES, Role, User, hash_password, verify_password

log = logging.getLogger("bankmate.auth")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username      TEXT PRIMARY KEY,
    full_name     TEXT NOT NULL DEFAULT '',
    role          TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    active        BOOLEAN NOT NULL DEFAULT true,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Журнал аудита: только добавление. Изменить или удалить запись нельзя даже владельцу
-- таблицы — триггер отклоняет UPDATE/DELETE/TRUNCATE.
CREATE TABLE IF NOT EXISTS audit_log (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor       TEXT NOT NULL,
    role        TEXT,
    action      TEXT NOT NULL,
    session_id  TEXT,
    details     JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_log_at_idx ON audit_log (at DESC);

CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log;
CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();
DROP TRIGGER IF EXISTS audit_log_no_truncate ON audit_log;
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_append_only();
"""

# Демо-пользователи (по одному на роль); пароль — DEMO_PASSWORD из .env
DEMO_USERS: list[tuple[str, str, Role]] = [
    ("analyst", "Аналитик (демо)", "analyst"),
    ("operator", "Операционист (демо)", "operator"),
    ("supervisor", "Супервайзер (демо)", "supervisor"),
]


def init(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA)


def upsert_user(conn, username: str, password: str, role: Role, full_name: str = "") -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    conn.execute(
        """INSERT INTO users (username, full_name, role, password_hash) VALUES (%s, %s, %s, %s)
           ON CONFLICT (username) DO UPDATE SET full_name = EXCLUDED.full_name,
               role = EXCLUDED.role, password_hash = EXCLUDED.password_hash, active = true""",
        (username, full_name, role, hash_password(password)),
    )


def seed_demo_users(conn, password: str) -> None:
    for username, name, role in DEMO_USERS:
        exists = conn.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone()
        if not exists:
            upsert_user(conn, username, password, role, name)
            log.info("created demo user %s (%s)", username, role)


# Хэш-заглушка: проверка пароля для несуществующего пользователя занимает то же время,
# поэтому по времени ответа нельзя узнать, какие логины существуют
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def authenticate(username: str, password: str) -> User | None:
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT username, role, full_name, password_hash FROM users "
            "WHERE username = %s AND active",
            (username,),
        ).fetchone()
    if row is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, row[3]):
        return None
    return User(row[0], row[1], row[2])


def audit(user: User | None, action: str, details: dict | None = None,
          session_id: str | None = None) -> None:  # fmt: skip
    """Запись в журнал. Сбой аудита не должен молча пропасть — пусть вызывающий узнает."""
    with db.get_pool().connection() as conn:
        conn.execute(
            "INSERT INTO audit_log (actor, role, action, session_id, details) "
            "VALUES (%s, %s, %s, %s, %s)",
            (user.username if user else "anonymous", user.role if user else None, action,
             session_id, Jsonb(details or {})),
        )  # fmt: skip


def read_audit(limit: int = 100, actor: str | None = None) -> list[dict]:
    with db.get_pool().connection() as conn:
        rows = conn.execute(
            """SELECT id, at, actor, role, action, session_id, details FROM audit_log
               WHERE %s::text IS NULL OR actor = %s ORDER BY id DESC LIMIT %s""",
            (actor, actor, limit),
        ).fetchall()
    cols = ("id", "at", "actor", "role", "action", "session_id", "details")
    return [{**dict(zip(cols, r, strict=True)), "at": r[1].isoformat()} for r in rows]
