"""Выполнение проверенного SQL от имени роли только для чтения."""

import datetime as dt
from dataclasses import asdict, dataclass
from decimal import Decimal
from functools import lru_cache

from psycopg_pool import ConnectionPool

from bankmate.config import get_settings
from bankmate.genbi.chart import suggest_chart

MAX_ROWS = 200


@dataclass
class QueryResult:
    sql: str
    columns: list[str]
    rows: list[list]
    row_count: int
    truncated: bool
    chart: dict | None

    def to_dict(self, max_rows: int | None = None) -> dict:
        d = asdict(self)
        if max_rows is not None:
            d["rows"] = d["rows"][:max_rows]
        return d


def to_json_value(v):
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dt.datetime | dt.date):
        return v.isoformat()
    if isinstance(v, int | float | str | bool) or v is None:
        return v
    return str(v)


@lru_cache
def _pool() -> ConnectionPool:
    pool = ConnectionPool(get_settings().genbi_database_url, min_size=1, max_size=4, open=False)
    pool.open(wait=True)
    return pool


def execute(sql: str, max_rows: int = MAX_ROWS) -> QueryResult:
    with _pool().connection() as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute(sql)
            columns = [d.name for d in cur.description or []]
            raw = cur.fetchmany(max_rows + 1)
        conn.rollback()
    rows = [[to_json_value(v) for v in r] for r in raw[:max_rows]]
    return QueryResult(
        sql=sql,
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=len(raw) > max_rows,
        chart=suggest_chart(columns, rows),
    )
