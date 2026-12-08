"""MCP-клиент для агента: список инструментов и их вызов по протоколу MCP (streamable HTTP).

Граф LangGraph синхронный, а MCP SDK асинхронный, поэтому каждый вызов выполняется в
отдельном потоке со своим event loop. Сессия открывается на каждый вызов: для внутреннего
сервиса это дешевле, чем следить за долгоживущим соединением.
"""

import asyncio
import contextvars
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx2
from mcp.client.client import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import RequestParamsMeta

from bankmate import tls

log = logging.getLogger("bankmate.mcp")

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp")
TIMEOUT = 20
IDEMPOTENCY_META_KEY = "io.bankmate/idempotency-key"
ACTOR_META_KEY = "io.bankmate/actor"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    read_only: bool  # readOnlyHint из MCP: True — выполняем без подтверждения
    destructive: bool

    def as_openai_tool(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


class ToolError(RuntimeError):
    pass


def _sync(coro):
    # copy_context: в поток уходят contextvars, в т.ч. текущий спан — вызов MCP попадает
    # в трассу узла графа, а не начинает новую
    ctx = contextvars.copy_context()
    return _executor.submit(ctx.run, asyncio.run, coro).result(timeout=TIMEOUT + 5)


def _result_payload(result) -> Any:
    """CallToolResult → dict: structured_content, иначе текст (JSON, если это JSON)."""
    if getattr(result, "structured_content", None):
        data = result.structured_content
        # MCPServer оборачивает не-объектные результаты в {"result": ...}
        return data.get("result", data) if isinstance(data, dict) and len(data) == 1 else data
    text = "\n".join(getattr(c, "text", "") for c in result.content or [])
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


class McpBank:
    def __init__(self, url: str, token: str = ""):
        self.url = url
        self.token = token
        self._tools: list[ToolSpec] | None = None

    def _client(self) -> Client:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        files = tls.tls_files()
        if files and self.url.startswith("https://"):
            # mTLS: проверяем сервер по внутреннему CA и предъявляем сертификат агента
            http = httpx2.AsyncClient(
                headers=headers,
                timeout=httpx2.Timeout(TIMEOUT, read=TIMEOUT * 15),
                verify=tls.client_ssl_context(files),
            )
        else:
            http = create_mcp_http_client(headers=headers)
        transport = streamable_http_client(self.url, http_client=http)
        return Client(transport, read_timeout_seconds=TIMEOUT)

    def tools(self) -> list[ToolSpec]:
        if self._tools is None:
            self._tools = _sync(self._list_tools())
        return self._tools

    def tool(self, name: str) -> ToolSpec | None:
        return next((t for t in self.tools() if t.name == name), None)

    def call(
        self, name: str, arguments: dict, idempotency_key: str | None = None, actor: str = ""
    ) -> Any:
        """idempotency_key уходит в _meta запроса: повтор того же вызова (ретрай, повторное
        выполнение узла после сбоя) не создаёт дубль на стороне сервера."""
        result = _sync(self._call(name, arguments, idempotency_key, actor))
        payload = _result_payload(result)
        if result.is_error:
            raise ToolError(payload if isinstance(payload, str) else json.dumps(payload))
        return payload

    async def _list_tools(self) -> list[ToolSpec]:
        async with self._client() as client:
            listed = await client.list_tools()
        specs = []
        for t in listed.tools:
            a = t.annotations
            read_only = bool(a and a.read_only_hint)
            specs.append(
                ToolSpec(
                    name=t.name,
                    description=t.description or "",
                    input_schema=t.input_schema,
                    read_only=read_only,
                    # по спецификации MCP: не read-only и без явного destructiveHint=false —
                    # считаем потенциально разрушительным
                    destructive=not read_only and (a is None or a.destructive_hint is not False),
                )
            )
        log.info("MCP tools: %s", [s.name for s in specs])
        return specs

    async def _call(self, name: str, arguments: dict, idempotency_key: str | None, actor: str):
        # _meta MCP: служебные данные вызова, которые модель не видит и не может подменить
        fields = {IDEMPOTENCY_META_KEY: idempotency_key, ACTOR_META_KEY: actor}
        fields = {k: v for k, v in fields.items() if v}
        meta = RequestParamsMeta(**fields) if fields else None
        async with self._client() as client:
            return await client.call_tool(name, arguments, meta=meta)
