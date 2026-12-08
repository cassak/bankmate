import asyncio
from types import SimpleNamespace

import httpx

from bankmate.mcp_bank.server import IDEMPOTENCY_META_KEY, BearerAuth, _meta_value

TOKEN = "secret-token-0123456789"


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _status(headers: dict) -> int:
    async def go():
        transport = httpx.ASGITransport(app=BearerAuth(_ok_app, TOKEN))
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
            return (await client.post("/mcp", headers=headers)).status_code

    return asyncio.run(go())


def test_request_without_token_is_rejected():
    assert _status({}) == 401


def test_request_with_wrong_token_is_rejected():
    assert _status({"Authorization": "Bearer wrong"}) == 401
    assert _status({"Authorization": TOKEN}) == 401  # без схемы Bearer


def test_request_with_token_passes():
    assert _status({"Authorization": f"Bearer {TOKEN}"}) == 200


def test_idempotency_key_is_read_from_meta():
    def ctx(meta):
        return SimpleNamespace(request_context=SimpleNamespace(meta=meta))

    assert _meta_value(ctx({IDEMPOTENCY_META_KEY: "t1:c1"}), IDEMPOTENCY_META_KEY) == "t1:c1"
    assert _meta_value(ctx(None), IDEMPOTENCY_META_KEY) is None
    assert _meta_value(ctx({}), IDEMPOTENCY_META_KEY) is None
