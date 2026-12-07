"""Роутер: одним вызовом LLM выбирает маршрут и переписывает вопрос в самостоятельный запрос.

«А для Platinum?» после вопроса про лимиты Gold → «Лимит снятия наличных в сутки по карте Platinum».
Без этого поиск по документам на уточняющих вопросах ничего не находит.
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Literal

from langchain_core.language_models import BaseChatModel

from bankmate.language import SUPPORTED

log = logging.getLogger("bankmate.router")

Route = Literal["rag", "chat"]
ROUTES: set[str] = {"rag", "chat"}

ROUTER_PROMPT = """Ты — маршрутизатор запросов внутреннего ассистента банка BankMate.
Определи маршрут для ПОСЛЕДНЕГО сообщения пользователя с учётом истории диалога и верни ТОЛЬКО JSON:
{"route": "<rag|chat>", "query": "<самостоятельный запрос>", "answer_lang": <"kk"|"ru"|"en"|null>}

Маршруты:
- "rag"  — нужен факт из документов: банковские продукты, тарифы, лимиты, регламенты, регуляторика
           (Basel, LCR, KYC, AML), кредиты, риски, термины. Сюда же уточнения к прошлому ответу,
           которым нужны новые факты: «а для Platinum?», «расскажи подробнее», «а какие исключения?».
           Если сомневаешься — выбирай "rag".
- "chat" — разговор без новых фактов: приветствие, «как дела», благодарность, вопрос о самом
           ассистенте («что ты умеешь?»), вопросы и просьбы о самом диалоге или прошлом ответе
           («почему ты так ответил?», «переведи на английский», «сократи», «объясни проще»).

Поле "query": перепиши последнее сообщение так, чтобы оно было понятно без истории
(раскрой «это», «её», «а для …?», «подробнее»). Сохрани язык пользователя.
Для "chat" просто повтори сообщение.

Поле "answer_lang": заполняй, только если пользователь ЯВНО просит ответ на другом языке
(«переведи на английский», «ответь на казахском», «in Russian please»): "kk", "ru" или "en".
Иначе — null.

Примеры:
История: user: «Лимит снятия наличных по карте Gold?» → Сообщение: «а для Platinum?»
{"route": "rag", "query": "Лимит снятия наличных в сутки по карте Platinum", "answer_lang": null}

История: assistant: «KYC — это идентификация клиента…» → Сообщение: «расскажи подробнее»
{"route": "rag", "query": "Подробно: что включают процедуры KYC", "answer_lang": null}

История: assistant: «Лимит по карте Gold — 1 000 000 ₸ [1]» → Сообщение: «почему ты так решил?»
{"route": "chat", "query": "почему ты так решил?", "answer_lang": null}

История: assistant: «KYC — это идентификация клиента…» → Сообщение: «переведи на английский»
{"route": "chat", "query": "переведи на английский", "answer_lang": "en"}

Сообщение: «Привет! Как дела?»
{"route": "chat", "query": "Привет! Как дела?", "answer_lang": null}

Сообщение: «What is the LCR?»
{"route": "rag", "query": "What is the liquidity coverage ratio (LCR)?", "answer_lang": null}

Сообщение: «Gold картасының лимиті қандай?»
{"route": "rag", "query": "Gold картасы бойынша қолма-қол ақша алу лимиті қандай?", "answer_lang": null}"""


@dataclass
class RouteDecision:
    route: Route
    query: str
    answer_lang: str | None = None  # явная просьба ответить на другом языке


def _format_history(history: list[dict]) -> str:
    lines = [f"{m['role']}: «{m['content'][:300]}»" for m in history[-4:]]
    return "\n".join(lines) if lines else "(пусто)"


def parse_decision(raw: str, question: str) -> RouteDecision:
    """Разбор ответа модели. При любом сбое — безопасный дефолт: rag по исходному вопросу."""
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    try:
        data = json.loads(match.group(0)) if match else {}
    except json.JSONDecodeError:
        data = {}
    route = data.get("route") if data.get("route") in ROUTES else "rag"
    query = data.get("query")
    if not isinstance(query, str) or not query.strip():
        query = question
    answer_lang = data.get("answer_lang") if data.get("answer_lang") in SUPPORTED else None
    return RouteDecision(route=route, query=query.strip(), answer_lang=answer_lang)


def decide(llm: BaseChatModel, question: str, history: list[dict]) -> RouteDecision:
    messages = [
        {"role": "system", "content": ROUTER_PROMPT},
        {
            "role": "user",
            "content": f"История:\n{_format_history(history)}\n\nСообщение: «{question}»",
        },
    ]
    try:
        raw = llm.invoke(messages).content
    except Exception:
        log.exception("router failed, falling back to rag")
        return RouteDecision(route="rag", query=question)
    return parse_decision(str(raw), question)
