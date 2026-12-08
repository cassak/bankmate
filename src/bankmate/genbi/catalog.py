"""Каталог данных для GenBI: какие таблицы доступны и как их описать LLM.

Описание собирается из information_schema и комментариев PostgreSQL (COMMENT ON),
поэтому новые таблицы (загруженные CSV/XLSX) сразу становятся доступны агенту.
"""

import re
from dataclasses import dataclass, field

import psycopg

from bankmate.config import get_settings
from bankmate.db import get_pool

SCHEMAS = ("bank", "uploads")
READER_ROLE = "bankmate_reader"


@dataclass
class Column:
    name: str
    type: str
    comment: str | None = None
    references: str | None = None
    primary_key: bool = False


@dataclass
class Table:
    schema: str
    name: str
    comment: str | None = None
    rows: int = 0
    columns: list[Column] = field(default_factory=list)

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


_TABLES_SQL = """
SELECT n.nspname, c.relname, obj_description(c.oid, 'pg_class'), c.reltuples::bigint
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%s) AND c.relkind = 'r'
ORDER BY n.nspname, c.relname
"""

_COLUMNS_SQL = """
SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
       col_description(c.oid, a.attnum)
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%s) AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attnum
"""

_KEYS_SQL = """
SELECT n.nspname, c.relname, a.attname, con.contype,
       fn.nspname || '.' || fc.relname || '.' || fa.attname
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = con.conkey[1]
LEFT JOIN pg_class fc ON fc.oid = con.confrelid
LEFT JOIN pg_namespace fn ON fn.oid = fc.relnamespace
LEFT JOIN pg_attribute fa ON fa.attrelid = fc.oid AND fa.attnum = con.confkey[1]
WHERE n.nspname = ANY(%s) AND con.contype IN ('p', 'f') AND array_length(con.conkey, 1) = 1
"""


def load_tables(conn: psycopg.Connection | None = None) -> list[Table]:
    def _run(c: psycopg.Connection) -> list[Table]:
        schemas = list(SCHEMAS)
        tables = {
            (s, t): Table(s, t, comment, max(rows, 0))
            for s, t, comment, rows in c.execute(_TABLES_SQL, (schemas,)).fetchall()
        }
        for s, t, col, typ, comment in c.execute(_COLUMNS_SQL, (schemas,)).fetchall():
            if (s, t) in tables:
                tables[(s, t)].columns.append(Column(col, typ, comment))
        for s, t, col, kind, ref in c.execute(_KEYS_SQL, (schemas,)).fetchall():
            for column in tables.get((s, t), Table(s, t)).columns:
                if column.name == col:
                    column.primary_key |= kind == "p"
                    column.references = ref if kind == "f" else column.references
        return list(tables.values())

    if conn is not None:
        return _run(conn)
    with get_pool().connection() as c:
        return _run(c)


def describe(tables: list[Table]) -> str:
    """Компактное описание схемы для промпта генерации SQL."""
    blocks = []
    for t in tables:
        head = f"TABLE {t.qualified} (~{t.rows:,} rows)".replace(",", " ")
        if t.comment:
            head += f" -- {t.comment}"
        lines = [head]
        for c in t.columns:
            line = f"  {c.name} {c.type}"
            if c.primary_key:
                line += " PK"
            if c.references:
                line += f" -> {c.references}"
            if c.comment:
                line += f" -- {c.comment}"
            lines.append(line)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


_ENUM_VALUE = re.compile(r"'([^']+)'")


def enum_values(tables: list[Table]) -> dict[tuple[str, str], set[str]]:
    """Допустимые значения категориальных колонок из комментариев вида "'a' | 'b' | 'c'"."""
    enums = {}
    for t in tables:
        for c in t.columns:
            if c.comment and c.comment.startswith("'") and "|" in c.comment:
                enums[(t.name, c.name)] = set(_ENUM_VALUE.findall(c.comment))
    return enums


BANK_CONTEXT = (
    "анонимизированные данные чешского банка (датасет Berka, PKDD'99) за 1993–1998 годы; "
    "суммы в чешских кронах — пиши «крон» или «CZK»"
)


def mentioned_uploads(tables: list[Table], question: str) -> list[Table]:
    """Загруженные таблицы, которые пользователь явно назвал («в таблице bank_marketing»)."""
    q = question.lower()
    return [
        t for t in tables
        if t.schema == "uploads" and (t.name in q or t.name.replace("_", " ") in q)
    ]  # fmt: skip


def data_context(tables: list[Table], used: set[str]) -> str:
    """Описание источников, реально использованных в запросе (для формулировки вывода)."""
    parts = []
    if any(name.startswith("bank.") for name in used):
        parts.append(BANK_CONTEXT)
    for t in tables:
        if t.schema == "uploads" and t.qualified in used:
            parts.append(f"таблица {t.qualified}, загружена пользователем ({t.comment or 'файл'}); "
                         "период и валюта неизвестны — не придумывай их")
    return "; ".join(parts)


def catalog_summary(tables: list[Table]) -> str:
    """Короткий список таблиц для роутера (чтобы он знал, какие данные есть)."""
    return ", ".join(f"{t.qualified} ({t.comment or 'uploaded table'})" for t in tables)


# ---------- роль только для чтения ----------


def ensure_reader_role(conn: psycopg.Connection) -> None:
    """Роль, от имени которой выполняется сгенерированный SQL.

    Главная защита GenBI: даже если валидатор пропустит что-то лишнее, роль может только
    читать схемы bank и uploads, с таймаутом и read-only транзакциями.
    """
    password = get_settings().genbi_reader_password
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER_ROLE,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    conn.execute(f"{verb} ROLE {READER_ROLE} LOGIN PASSWORD '{password.replace(chr(39), '')}'")
    for schema in SCHEMAS:
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        conn.execute(f"GRANT USAGE ON SCHEMA {schema} TO {READER_ROLE}")
        conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {READER_ROLE}")
        conn.execute(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {READER_ROLE}"
        )
    conn.execute(f"ALTER ROLE {READER_ROLE} SET default_transaction_read_only = on")
    conn.execute(f"ALTER ROLE {READER_ROLE} SET statement_timeout = '15s'")
    conn.execute(f"ALTER ROLE {READER_ROLE} SET search_path = {', '.join(SCHEMAS)}")
