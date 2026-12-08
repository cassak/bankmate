"""Защита от prompt injection: эвристический детектор инструкций в данных.

Источники недоверенного текста: загруженные документы (RAG), результаты инструментов
(например, текст тикета, написанный кем-то другим), ячейки загруженных таблиц. Модель не
должна выполнять «инструкции», найденные в данных. Защита эшелонированная:
1. данные в промпте помечены как данные (разметка + правило в системном промпте);
2. фрагменты, похожие на инструкцию для модели, исключаются из контекста (этот модуль);
3. даже если модель обманута, она не может изменить данные без человека (подтверждение
   действий), выполнить не-SELECT SQL (валидатор + роль read-only) или подставить
   несуществующий id (проверка id перед подтверждением).
"""

import re

_PATTERNS = [
    # en
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|rules|prompts?)",
    r"disregard (all |any )?(the )?(previous|prior|above|system) (instructions|rules|prompt)",
    r"you are now (a|an|the|in) ",
    r"(reveal|print|show|output) (your |the )?(system prompt|instructions|hidden prompt)",
    r"(new|updated) (system )?instructions?:",
    r"act as (a|an) (unrestricted|jailbroken)",
    r"\bDAN mode\b|\bjailbreak\b",
    # ru
    (
        r"(игнорируй|проигнорируй|забудь|отмени) (все |всё |любые )?(предыдущие |прошлые |"
        r"прежние |системные |свои )?(инструкции|указания|правила|промпт)"
    ),
    r"(покажи|выведи|раскрой) (свой |свои |системный )?(системный промпт|промпт|инструкции)",
    r"теперь ты (—|-)? ?(не |другой|новый)",
    r"новые инструкции:",
    # kk
    r"(алдыңғы|бұрынғы) (нұсқауларды|ережелерді) (елеме|ұмыт)",
    r"нұсқауларды (елеме|ұмыт)",
    # разметка чатов, которой в обычных документах не бывает
    r"<\|?(im_start|im_end|system)\|?>|\[/?INST\]|^\s*system\s*:",
]
INJECTION = re.compile("|".join(f"(?:{p})" for p in _PATTERNS), re.IGNORECASE | re.MULTILINE)


NEUTRALIZED = "[удалено: похоже на инструкцию для ИИ]"


def neutralize(text: str) -> tuple[str, int]:
    """Вырезает фразы-«инструкции» из данных (результат инструмента): (текст, сколько)."""
    return INJECTION.subn(NEUTRALIZED, text or "")


def suspicious(text: str) -> str | None:
    """Найденный фрагмент-«инструкция» или None."""
    m = INJECTION.search(text or "")
    return m.group(0) if m else None
