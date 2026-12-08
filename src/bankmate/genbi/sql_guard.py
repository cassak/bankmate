"""Проверка сгенерированного SQL перед выполнением (sqlglot).

Это второй рубеж: основной — роль bankmate_reader (только SELECT, read-only, таймаут).
Здесь отсекаем всё, кроме одного SELECT по разрешённым схемам, и ставим LIMIT.
"""

import re

import sqlglot
from sqlglot import exp

ALLOWED_SCHEMAS = {"bank", "uploads"}
DEFAULT_LIMIT = 200

_FORBIDDEN_NODES = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Drop, exp.Create, exp.Alter,
    exp.TruncateTable, exp.Command, exp.Into, exp.Lock, exp.Copy, exp.Grant,
)  # fmt: skip
_FORBIDDEN_FUNCTIONS = re.compile(
    r"^(pg_|lo_|dblink|set_config|current_setting|query_to_xml|xpath|copy)", re.IGNORECASE
)


class UnsafeSQLError(ValueError):
    """retryable=True — ошибку можно исправить перегенерацией (синтаксис);
    False — запрос в принципе запрещён (DELETE, DROP, системные таблицы)."""

    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def extract_sql(text: str) -> str:
    """SQL из ответа модели: блок ```sql ...``` или весь текст."""
    m = re.search(r"```(?:sql|postgresql)?\s*(.+?)```", text, re.DOTALL | re.IGNORECASE)
    sql = (m.group(1) if m else text).strip()
    return sql.rstrip(";").strip()


Enums = dict[tuple[str, str], set[str]]  # (таблица, колонка) → допустимые значения


def _check_enum_values(stmt: exp.Expression, enums: Enums) -> None:
    """Сравнение категориальной колонки со значением, которого в ней нет, — частая ошибка LLM
    (operation = 'pension' вместо purpose = 'pension'): запрос молча вернёт 0 строк.
    Превращаем это в исправимую ошибку с подсказкой допустимых значений."""
    aliases = {t.alias_or_name.lower(): t.name.lower() for t in stmt.find_all(exp.Table)}
    tables = set(aliases.values())

    def resolve(col: exp.Column) -> tuple[str, str] | None:
        name = col.name.lower()
        if col.table:
            key = (aliases.get(col.table.lower(), col.table.lower()), name)
            return key if key in enums else None
        owners = [(t, name) for t in tables if (t, name) in enums]
        return owners[0] if len(owners) == 1 else None

    def check(col: exp.Expression, values: list[exp.Expression]) -> None:
        if not isinstance(col, exp.Column) or not (key := resolve(col)):
            return
        allowed = enums[key]
        for v in values:
            if isinstance(v, exp.Literal) and v.is_string and v.this not in allowed:
                options = ", ".join(f"'{a}'" for a in sorted(allowed))
                # Подсказка, где это значение есть на самом деле (сначала — в той же таблице)
                owners = sorted(
                    (k for k, vals in enums.items() if v.this in vals and k != key),
                    key=lambda k: k[0] != key[0],
                )
                hint = (
                    f" Value '{v.this}' is in column {owners[0][0]}.{owners[0][1]}: "
                    f"use {owners[0][1]} = '{v.this}' instead."
                    if owners
                    else ""
                )
                raise UnsafeSQLError(
                    f"Value '{v.this}' does not exist in {key[0]}.{key[1]} "
                    f"(allowed: {options}).{hint}",
                    retryable=True,
                )

    for node in stmt.find_all(exp.EQ, exp.NEQ):
        check(node.left, [node.right])
        check(node.right, [node.left])
    for node in stmt.find_all(exp.In):
        check(node.this, node.expressions)


def referenced_tables(sql: str) -> set[str]:
    """schema.table всех таблиц запроса (без CTE)."""
    try:
        stmt = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return set()
    ctes = {c.alias_or_name.lower() for c in stmt.find_all(exp.CTE)}
    return {
        f"{t.db.lower()}.{t.name.lower()}" if t.db else t.name.lower()
        for t in stmt.find_all(exp.Table)
        if t.db or t.name.lower() not in ctes
    }


def validate(sql: str, limit: int = DEFAULT_LIMIT, enums: Enums | None = None) -> str:
    """Возвращает безопасный SQL (с LIMIT) или бросает UnsafeSQLError с понятной причиной."""
    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except sqlglot.errors.ParseError as e:
        detail = e.errors[0]["description"] if e.errors else str(e)
        raise UnsafeSQLError(f"SQL syntax error: {detail}", retryable=True) from e
    if len(statements) != 1:
        raise UnsafeSQLError("Only one SQL statement is allowed", retryable=True)
    stmt = statements[0]
    if not isinstance(stmt, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise UnsafeSQLError(f"Only SELECT queries are allowed, got {stmt.key.upper()}")

    for node in stmt.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise UnsafeSQLError(f"Forbidden operation: {node.key.upper()}")
        if isinstance(node, exp.Func):
            name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            if _FORBIDDEN_FUNCTIONS.match(name or ""):
                raise UnsafeSQLError(f"Forbidden function: {name}")

    cte_names = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE)}
    for table in stmt.find_all(exp.Table):
        schema = (table.db or "").lower()
        name = table.name.lower()
        if not schema and name in cte_names:
            continue
        # Не та схема/таблица — обычная ошибка модели, её можно исправить повторной генерацией.
        # Неисправимыми остаются только изменение данных и опасные функции (см. выше).
        if schema and schema not in ALLOWED_SCHEMAS:
            raise UnsafeSQLError(
                f"Schema '{schema}' is not available. Use only: {', '.join(sorted(ALLOWED_SCHEMAS))}",
                retryable=True,
            )
        if name.startswith("pg_") or name in {"information_schema"}:
            raise UnsafeSQLError(f"System table '{name}' is not available", retryable=True)

    if enums:
        _check_enum_values(stmt, enums)

    if stmt.args.get("limit") is None:
        stmt = stmt.limit(limit)
    return stmt.sql(dialect="postgres")
