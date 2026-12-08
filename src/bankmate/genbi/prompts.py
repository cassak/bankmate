"""Промпты GenBI: вопрос → SQL (с самоисправлением по ошибке) и результат → ответ."""

import re

from bankmate.language import INSTRUCTIONS, Lang

SQL_SYSTEM = """You are a senior PostgreSQL data analyst at a bank.
Write ONE read-only PostgreSQL SELECT query that answers the user's question.

DATABASE SCHEMA:
{schema}

RULES:
- Use ONLY the tables listed above, with exactly the schema shown in their TABLE line
  (e.g. bank.loans, uploads.sales). Never invent tables or schemas.
- Tables in schema "uploads" are separate datasets uploaded by users, unrelated to "bank":
  NEVER join bank.* with uploads.* tables.
- For categorical columns use ONLY the exact values listed in column comments.
- Data covers 1993-01-01..1998-12-31; "now"/"today" means DATE '1999-01-01'. Money is CZK.
- Add WHERE filters ONLY for conditions explicitly stated in the question. Never add a date range
  that covers the whole dataset; never filter birth_date unless the question is about age/birth.
- Give every computed column a clear snake_case alias (total_amount, loans_count, avg_salary).
- Round averages and money to 2 decimals: round(avg(x)::numeric, 2).
- Client age in years: date_part('year', age(DATE '1999-01-01', birth_date)). Never subtract dates for age.
- For "top N" use ORDER BY ... LIMIT N; otherwise LIMIT 50 for lists. Never SELECT * from transactions.
- For time series group by date_trunc('month'|'year', ...)::date or extract(year ...)::int and ORDER BY it.
- Return ONLY the SQL in a ```sql block, no explanations.

{examples}"""

BANK_EXAMPLES = """EXAMPLES:
Q: How many loans are in debt or defaulted?
```sql
SELECT count(*) AS bad_loans FROM bank.loans WHERE status IN ('finished_default', 'running_debt')
```
Q: Top 3 regions by number of clients
```sql
SELECT d.region, count(*) AS clients_count
FROM bank.clients c JOIN bank.districts d ON d.district_id = c.district_id
GROUP BY d.region ORDER BY clients_count DESC LIMIT 3
```
Q: Monthly card withdrawals volume in 1998
```sql
SELECT date_trunc('month', trans_date)::date AS month, round(sum(amount), 2) AS total_amount
FROM bank.transactions
WHERE operation = 'card_withdrawal' AND trans_date >= DATE '1998-01-01' AND trans_date < DATE '1999-01-01'
GROUP BY 1 ORDER BY 1
```"""

SQL_RETRY = """The previous query failed.
Query:
```sql
{sql}
```
Error: {error}

Fix the query. Return ONLY the corrected SQL in a ```sql block."""


def sql_messages(
    schema: str, question: str, failed_sql: str | None = None, error: str | None = None
) -> list[dict]:
    # Примеры про bank.* показываем, только если эти таблицы есть в схеме: иначе модель
    # копирует «bank.» даже для загруженных таблиц
    examples = BANK_EXAMPLES if "TABLE bank." in schema else ""
    messages = [
        {"role": "system", "content": SQL_SYSTEM.format(schema=schema, examples=examples)},
        {"role": "user", "content": question},
    ]
    if failed_sql and error:
        messages += [
            {"role": "assistant", "content": f"```sql\n{failed_sql}\n```"},
            {"role": "user", "content": SQL_RETRY.format(sql=failed_sql, error=error)},
        ]
    return messages


ANSWER_SYSTEM = """Ты — BankMate, аналитик данных банка. Пользователь задал вопрос, по нему выполнен
SQL-запрос. Таблица и график с результатом уже показаны пользователю.

О данных: {data_context}

Сформулируй короткий вывод (1–4 предложения): прямой ответ на вопрос и ключевые цифры из результата.
- Используй ТОЛЬКО числа из результата, не придумывай и не пересчитывай их.
- Максимумы, минимумы и итоги бери из блока «Итоги» — они посчитаны точно.
- Не складывай проценты, доли и средние значения.
- Не перечисляй таблицу целиком; для рейтингов назови лидера(ов).
- Если результат пустой — так и скажи и предположи, почему (например, нет данных за период).
- Не упоминай SQL, таблицы и названия колонок."""


def _num(v) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:,.2f}".replace(",", " ")
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:,}".replace(",", " ")
    return str(v)


_NON_ADDITIVE = re.compile(r"(avg|mean|rate|percent|pct|share|ratio|median|age)", re.IGNORECASE)


def result_facts(columns: list[str], rows: list[list]) -> list[str]:
    """Детерминированные итоги: малые модели ошибаются, сравнивая числа «в уме»."""
    if len(rows) < 2:
        return []
    labels = [i for i, _ in enumerate(columns) if not all(_num(r[i]) or r[i] is None for r in rows)]
    label = labels[0] if labels else 0
    facts = []
    for i, col in enumerate(columns):
        values = [(r[i], r[label]) for r in rows if _num(r[i])]
        if i == label or len(values) != len(rows):
            continue
        hi = max(values, key=lambda x: x[0])
        lo = min(values, key=lambda x: x[0])
        fact = f"{col}: максимум {_fmt(hi[0])} ({hi[1]}), минимум {_fmt(lo[0])} ({lo[1]})"
        if not _NON_ADDITIVE.search(col):  # сумма средних и процентов бессмысленна
            fact += f", сумма {_fmt(round(sum(v for v, _ in values), 2))}"
        facts.append(fact)
    return facts


def format_result(columns: list[str], rows: list[list], row_count: int, truncated: bool) -> str:
    if not rows:
        return "(пустой результат)"
    head = " | ".join(columns)
    lines = [head, "-" * len(head)] + [" | ".join(_fmt(v) for v in r) for r in rows[:30]]
    more = row_count - 30 if row_count > 30 else 0
    if more or truncated:
        lines.append(f"... ещё строк: {more}{'+' if truncated else ''}")
    if facts := result_facts(columns, rows):
        lines += ["", "Итоги (посчитано по всем строкам результата):", *facts]
    return "\n".join(lines)


def answer_messages(
    question: str, result_text: str, lang: Lang, data_context: str = ""
) -> list[dict]:
    system = ANSWER_SYSTEM.format(data_context=data_context or "нет описания")
    return [
        {"role": "system", "content": f"{system}\n\n{INSTRUCTIONS[lang]}"},
        {"role": "user", "content": f"Вопрос: {question}\n\nРезультат запроса:\n{result_text}"},
    ]
