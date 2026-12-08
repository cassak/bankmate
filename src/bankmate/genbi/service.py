"""Фасад GenBI для агента: описание данных и выполнение запросов.

Вынесен в отдельный объект, чтобы граф можно было тестировать с подменой (без PostgreSQL).
"""

from dataclasses import dataclass

import psycopg

from bankmate.genbi import catalog, executor, sql_guard
from bankmate.genbi.executor import QueryResult


class QueryError(Exception):
    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


@dataclass
class GenBI:
    def schema(self, question: str = "") -> str:
        """Описание схемы; если вопрос называет загруженную таблицу — только её
        (меньше шума в промпте, нет соблазна соединить несвязанные датасеты)."""
        tables = catalog.load_tables()
        return catalog.describe(catalog.mentioned_uploads(tables, question) or tables)

    def context(self, sql: str) -> str:
        return catalog.data_context(catalog.load_tables(), sql_guard.referenced_tables(sql))

    def summary(self) -> str:
        tables = catalog.load_tables()
        return catalog.catalog_summary(tables) if tables else ""

    def run(self, sql: str) -> QueryResult:
        try:
            enums = catalog.enum_values(catalog.load_tables())
            safe_sql = sql_guard.validate(sql, enums=enums)
        except sql_guard.UnsafeSQLError as e:
            raise QueryError(str(e), e.retryable) from e
        try:
            return executor.execute(safe_sql)
        except psycopg.errors.InsufficientPrivilege as e:
            raise QueryError(_first_line(e), retryable=False) from e
        except psycopg.errors.QueryCanceled as e:
            raise QueryError("Query timed out (15s): simplify it", retryable=True) from e
        except psycopg.Error as e:
            raise QueryError(_first_line(e), retryable=True) from e


def _first_line(e: Exception) -> str:
    return str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
