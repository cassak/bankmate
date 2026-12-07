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

log = logging.getLogger("bankmate.router")

Route = Literal["rag", "chat"]
ROUTES: set[str] = {"rag", "chat"}

ROUTER_PROMPT = """Ты — маршрутизатор запросов внутреннего ассистента банка BankMate.
Определи маршрут для ПОСЛЕДНЕГО сообщения пользователя и верни ТОЛЬКО JSON:
{"route": "<rag|chat>", "query": "<самостоятельный поисковый запрос>"}

Маршруты:
- "rag"  — любой вопрос по существу: банковские продукты, тарифы, лимиты, регламенты, регуляторика
           (Basel, LCR, KYC, AML), кредиты, риски, термины. Если сомневаешься — выбирай "rag".
- "chat" — приветствие, благодарность, вопрос о самом ассистенте («что ты умеешь?»),
           просьба переформулировать или сократить предыдущий ответ.

Поле "query": перепиши последнее сообщение так, чтобы оно было понятно без истории диалога
(раскрой местоимения и сокращения вроде «а для Platinum?», «а сколько это стоит?»).
Сохрани язык пользователя. Для "chat" просто повтори сообщение.

Примеры:
История: user: «Лимит снятия наличных по карте Gold?» → Сообщение: «а для Platinum?»
{"route": "rag", "query": "Лимит снятия наличных в сутки по карте Platinum"}

Сообщение: «Привет! Что ты умеешь?»
{"route": "chat", "query": "Привет! Что ты умеешь?"}

Сообщение: «What is the LCR?»
{"route": "rag", "query": "What is the liquidity coverage ratio (LCR)?"}"""


@dataclass
class RouteDecision:
    route: Route
    query: str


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
    return RouteDecision(route=route, query=query.strip())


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
