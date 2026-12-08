"""Загрузка своих таблиц (CSV / XLSX) в схему uploads — для вопросов к ним через GenBI.

Типы колонок определяются автоматически, имена приводятся к snake_case латиницей
(русские и казахские заголовки транслитерируются), исходный заголовок и допустимые
значения категориальных колонок сохраняются в комментариях — по ним LLM пишет SQL.
"""

import io
import re
from dataclasses import dataclass
from pathlib import PurePath

import pandas as pd
import psycopg
from psycopg.types.json import Jsonb

SCHEMA = "uploads"
SUPPORTED = {".csv", ".xlsx"}
MAX_ROWS = 1_000_000
MAX_COLUMNS = 100
MAX_ENUM_VALUES = 15

_TRANSLIT = dict(
    zip(
        "абвгдеёжзийклмнопрстуфхцчшщъыьэюяәғқңөұүһі",
        ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "_", "y", "_", "e", "yu", "ya", "a", "g", "q", "n", "o", "u", "u", "h", "i"],
        strict=True,
    )
)


class DatasetError(ValueError):
    pass


@dataclass
class DatasetInfo:
    table: str
    rows: int
    columns: list[str]


def to_identifier(text: str, fallback: str) -> str:
    s = "".join(_TRANSLIT.get(ch, ch) for ch in str(text).strip().lower())
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    if not s:
        s = fallback
    if s[0].isdigit():
        s = f"{fallback}_{s}"
    return s[:50]


def _read(filename: str, data: bytes) -> pd.DataFrame:
    ext = PurePath(filename).suffix.lower()
    if ext == ".xlsx":
        return pd.read_excel(io.BytesIO(data))
    if ext == ".csv":
        for encoding in ("utf-8-sig", "cp1251"):
            try:
                return pd.read_csv(io.BytesIO(data), sep=None, engine="python", encoding=encoding)
            except UnicodeDecodeError:
                continue
        raise DatasetError("Не удалось определить кодировку CSV (ожидается UTF-8 или Windows-1251)")
    raise DatasetError(f"Формат {ext} не поддерживается для таблиц. Поддерживаются: CSV, XLSX")


def _coerce_dates(df: pd.DataFrame) -> pd.DataFrame:
    for col in df.columns:
        if df[col].dtype == object:
            parsed = pd.to_datetime(df[col], errors="coerce", format="mixed", dayfirst=True)
            if parsed.notna().mean() > 0.9:
                df[col] = parsed
    return df


def _pg_type(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_integer_dtype(series):
        return "bigint"
    if pd.api.types.is_float_dtype(series):
        # целые числа с пропусками pandas хранит как float
        non_null = series.dropna()
        return "bigint" if len(non_null) and (non_null % 1 == 0).all() else "double precision"
    if pd.api.types.is_datetime64_any_dtype(series):
        has_time = (series.dropna().dt.normalize() != series.dropna()).any()
        return "timestamp" if has_time else "date"
    return "text"


def _comment(original: str, series: pd.Series, pg_type: str) -> str:
    if pg_type == "text":
        values = series.dropna().astype(str).unique()
        if 0 < len(values) <= MAX_ENUM_VALUES and len(series) > len(values):
            enum = " | ".join("'" + v.replace("'", "") + "'" for v in sorted(values))
            return f"{enum} -- column '{original}'"
    return f"Column '{original}'"


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def load_dataset(
    conn: psycopg.Connection, filename: str, data: bytes, job_id: str | None = None
) -> DatasetInfo:
    """job_id — для обработчика очереди: отметка «задача выполнена» пишется в той же
    транзакции, что и таблица, поэтому повторная доставка сообщения не создаст дубль."""
    try:
        df = _read(filename, data)
    except DatasetError:
        raise
    except Exception as e:  # битый файл, пустой лист и т.п.
        raise DatasetError(f"Не удалось прочитать {filename}: {e}") from e

    df = df.dropna(how="all").dropna(axis=1, how="all")
    if df.empty:
        raise DatasetError(f"В {filename} нет данных")
    if len(df) > MAX_ROWS or len(df.columns) > MAX_COLUMNS:
        raise DatasetError(f"Слишком большая таблица: максимум {MAX_ROWS} строк и {MAX_COLUMNS} колонок")
    df = _coerce_dates(df)

    names: list[str] = []
    for i, col in enumerate(df.columns, 1):
        name = to_identifier(col, f"col{i}")
        while name in names:
            name = f"{name}_{i}"
        names.append(name)

    base = to_identifier(PurePath(filename).stem, "dataset")
    table, n = base, 2
    while conn.execute(
        "SELECT 1 FROM pg_tables WHERE schemaname = %s AND tablename = %s", (SCHEMA, table)
    ).fetchone():
        table, n = f"{base}_{n}", n + 1

    types = [_pg_type(df[c]) for c in df.columns]
    columns_sql = ", ".join(f'"{n}" {t}' for n, t in zip(names, types, strict=True))
    with conn.transaction():
        conn.execute(f'CREATE TABLE {SCHEMA}."{table}" ({columns_sql})')
        conn.execute(f'COMMENT ON TABLE {SCHEMA}."{table}" IS {_quote(f"Uploaded from {filename}")}')
        for name, original, pg_type in zip(names, df.columns, types, strict=True):
            comment = _comment(str(original), df[original], pg_type)
            conn.execute(f'COMMENT ON COLUMN {SCHEMA}."{table}"."{name}" IS {_quote(comment)}')
        cols = ", ".join(f'"{n}"' for n in names)
        with conn.cursor().copy(f'COPY {SCHEMA}."{table}" ({cols}) FROM STDIN') as copy:
            for row in df.itertuples(index=False):
                copy.write_row([None if pd.isna(v) else _plain(v) for v in row])
        info = DatasetInfo(table=f"{SCHEMA}.{table}", rows=len(df), columns=names)
        if job_id:
            conn.execute(
                "INSERT INTO ingestion_done (job_id, result) VALUES (%s, %s)",
                (job_id, Jsonb(info.__dict__)),
            )
    conn.execute(f'ANALYZE {SCHEMA}."{table}"')
    return info


def _plain(v):
    if isinstance(v, pd.Timestamp):
        return v.to_pydatetime()
    if hasattr(v, "item"):  # numpy-скаляры
        return v.item()
    return v


def drop_dataset(conn: psycopg.Connection, table: str) -> bool:
    name = table.removeprefix(f"{SCHEMA}.")
    if not re.fullmatch(r"[a-z0-9_]+", name):
        return False
    exists = conn.execute(
        "SELECT 1 FROM pg_tables WHERE schemaname = %s AND tablename = %s", (SCHEMA, name)
    ).fetchone()
    if exists:
        conn.execute(f'DROP TABLE {SCHEMA}."{name}"')
    return bool(exists)
