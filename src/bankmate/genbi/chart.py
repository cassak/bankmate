"""Выбор графика по форме результата — детерминированно, без LLM.

Одна «подпись» (категория/дата) + 1–3 числовые колонки → столбцы или линия.
"""

import re

_TIME_NAME = re.compile(r"(date|month|year|quarter|week|day|period|time)", re.IGNORECASE)
_ISO_DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?")
MAX_POINTS = 60
SCALE_RATIO = 20


def _is_number(v) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def suggest_chart(columns: list[str], rows: list[list]) -> dict | None:
    if not 2 <= len(rows) <= MAX_POINTS or len(columns) < 2:
        return None

    numeric = [i for i in range(len(columns)) if all(_is_number(r[i]) or r[i] is None for r in rows)]
    labels = [i for i in range(len(columns)) if i not in numeric]

    # Год/месяц числом (1995, 7) — это ось X, а не значение
    if not labels and _TIME_NAME.search(columns[0]):
        labels, numeric = [0], numeric[1:]

    if len(labels) != 1 or not 1 <= len(numeric) <= 3:
        return None

    # Серии разного масштаба (тысячи клиентов и проценты) на одной оси нечитаемы:
    # оставляем последнюю колонку — обычно это и есть итоговая метрика запроса
    peaks = [max(abs(r[i] or 0) for r in rows) for i in numeric]
    if len(numeric) > 1 and max(peaks) > SCALE_RATIO * max(min(peaks), 1e-9):
        numeric = numeric[-1:]

    x = labels[0]
    values = [r[x] for r in rows]
    temporal = bool(_TIME_NAME.search(columns[x])) or all(
        isinstance(v, str) and _ISO_DATE.match(v) for v in values
    )
    return {
        "type": "line" if temporal else "bar",
        "x": columns[x],
        "y": [columns[i] for i in numeric],
    }
