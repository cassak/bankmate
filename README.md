# BankMate — внутренний AI Copilot банка

Pet-проект: AI-ассистент для сотрудников банка на **локальных LLM**. Работает только на публичных данных или на ваших собственных файлах.

**Статус: этап 2 из 6 — LangGraph-агент над RAG, память в Redis.** Дальше по плану: GenBI (text-to-SQL на банковском датасете Berka), MCP-сервер банковских систем, Kafka + gRPC микросервисы, Helm/CI/evals.

## Что умеет сейчас
- Загрузка PDF / DOCX / MD / TXT (drag-and-drop в веб-чате, через API или CLI), дедупликация по SHA-256.
- Чанкинг с перекрытием и сохранением номеров страниц, эмбеддинги `bge-m3` (мультиязычные: RU/KZ/EN).
- **Гибридный поиск** в PostgreSQL: pgvector (HNSW, cosine) + full-text, объединение через Reciprocal Rank Fusion.
- Ответ со ссылками `[1]`, `[2]` на фрагменты и страницы; честное «нет ответа в документах».
- **LangGraph-агент**: роутер выбирает маршрут (`rag` — по документам, `chat` — диалог) и переписывает
  уточняющие вопросы в самостоятельные («а для Platinum?» → «Лимит снятия наличных по карте Platinum»).
- **Память диалога в Redis** (TTL 24 ч, последние 20 сообщений): история переживает перезагрузку страницы.
- Стриминг шагов агента (SSE): маршрут → найденные источники → токены ответа.
- Провайдер-абстракция LLM: Ollama / OpenAI / Azure OpenAI переключаются через `.env`.

## Архитектура
```
web-чат ──SSE──► FastAPI ──► LangGraph-агент ─────────────────────────────► Redis (память)
                   │           START → route ─┬─ rag  → retrieve → generate → END
                   │                          └─ chat → chitchat ──────────→ END
                   │                                       │
                   └─► загрузка: parse → chunk → embed ──► PostgreSQL + pgvector (vector + FTS, RRF)
                                                 LLM: Ollama / OpenAI / Azure (через .env)
```

## Быстрый старт
Нужны Docker и (рекомендуется на Mac) Ollama на хосте — он использует GPU, в Docker на Mac Ollama работает только на CPU.

```bash
# 1. Модели (один раз)
brew install ollama && ollama serve &     # или приложение с ollama.com
ollama pull qwen2.5:7b && ollama pull bge-m3

# 2. Запуск
make up            # создаст .env из .env.example, поднимет Postgres + API
make data          # скачает публичные документы в data/public/docs
make ingest        # проиндексирует их + data/samples

open http://localhost:8000          # веб-чат
open http://localhost:8000/docs     # Swagger
```

Без Ollama на хосте: `make up-docker-llm` (Ollama в контейнере, модели скачаются автоматически — следите за `docker compose logs -f ollama-pull`).

## Данные для проверки
| Источник | Что внутри |
|---|---|
| EBA/GL/2020/06 (PDF, ~100 стр.) | Руководство Европейского банковского регулятора по выдаче и мониторингу кредитов |
| Wikipedia RU/EN (CC BY-SA) | Basel III, LCR, KYC, кредитный риск, отмывание денег |
| `data/samples/sample_card_policy.md` | Вымышленный регламент по картам — для вопросов про лимиты/тарифы |
| Ваши файлы | Любые PDF/DOCX/MD/TXT — перетащите в чат |

Примеры вопросов:
- «Какой лимит снятия наличных в сутки по карте Gold?» → регламент, с таблицей.
- «Что EBA требует оценить при кредитовании потребителя?» (на русском — по английскому PDF, со страницами).
- «Какой минимальный уровень LCR по Basel III?»
- «Какая ставка по ипотеке?» → должен ответить, что в документах этого нет.
- Диалог с уточнениями: «Лимит снятия по Gold?» → «а для Platinum?» → «а сколько стоит её обслуживание?»
- «Привет, что ты умеешь?» → маршрут «Диалог», без поиска.

Конкретный диалог можно открыть по ссылке `http://localhost:8000/?session=<id>`.

## API
| Метод | Путь | |
|---|---|---|
| POST | `/documents` | загрузить файл (multipart `file`) |
| GET | `/documents` | список документов |
| DELETE | `/documents/{id}` | удалить |
| POST | `/chat` | `{"question": "...", "session_id": null}` → ответ, маршрут, запрос, источники, `session_id` |
| POST | `/chat/stream` | то же, SSE: `session` → `route` → `sources` → `token`… → `done` |
| GET | `/sessions/{id}/messages` | история диалога из Redis |
| DELETE | `/sessions/{id}` | очистить диалог |
| GET | `/health` | проверка БД |

```bash
curl -F file=@my_policy.pdf localhost:8000/documents
curl -s localhost:8000/chat -H 'Content-Type: application/json' -d '{"question":"Какие лимиты по картам?"}' | jq
```

## Разработка
```bash
make test    # pytest в контейнере
make lint    # ruff
make reset   # удалить базу знаний (нужно при смене EMBED_DIM)
```

## Структура
```
src/bankmate/
  config.py        настройки из .env
  llm.py           провайдер-абстракция (LangChain chat-модель, эмбеддинги)
  agent/           graph.py (LangGraph), router.py, memory.py (Redis)
  db.py            схема и пул соединений
  rag/             parsers, chunker, store (гибридный поиск), ingest, answer (промпты)
  api/main.py      FastAPI
  cli.py           python -m bankmate.cli ingest <пути>
web/               веб-чат
scripts/           загрузка публичных данных
tests/
```
