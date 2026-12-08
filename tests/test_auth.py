"""Пароли, JWT и проверка прав на уровне API (Redis и агент подменены)."""

import time

import fakeredis
import jwt
import pytest
from fastapi.testclient import TestClient

from bankmate.agent.graph import AgentEvent
from bankmate.agent.memory import ChatMemory
from bankmate.auth import security
from bankmate.auth.security import (
    InvalidTokenError,
    User,
    hash_password,
    issue_token,
    read_token,
    verify_password,
)

SECRET = "s" * 40


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch):
    monkeypatch.setattr(security, "_secret", lambda: SECRET)


# ---------- пароли и токены ----------


def test_password_hash_roundtrip():
    stored = hash_password("correct horse")
    assert stored.startswith("scrypt$") and "correct horse" not in stored
    assert verify_password("correct horse", stored)
    assert not verify_password("wrong", stored)
    assert hash_password("same") != hash_password("same")  # соль у каждого хэша своя


def test_token_roundtrip():
    user = User("alice", "operator", "Alice")
    assert read_token(issue_token(user)) == user


def test_expired_token_is_rejected():
    with pytest.raises(InvalidTokenError):
        read_token(issue_token(User("a", "analyst"), ttl_seconds=-1))


def test_forged_tokens_are_rejected():
    claims = {"sub": "mallory", "role": "supervisor", "iss": "bankmate", "exp": time.time() + 60}
    with pytest.raises(InvalidTokenError):
        read_token(jwt.encode(claims, "another-secret-" * 3, algorithm="HS256"))
    with pytest.raises(InvalidTokenError):  # alg=none
        read_token(jwt.encode(claims, None, algorithm="none"))
    with pytest.raises(InvalidTokenError):
        read_token(jwt.encode({**claims, "role": "admin"}, SECRET, algorithm="HS256"))


def test_role_hierarchy():
    assert User("s", "supervisor").can("operator")
    assert not User("a", "analyst").can("operator")


# ---------- API ----------


class FakeAgent:
    def __init__(self):
        self.resumed = []

    def chat(self, question, history, thread_id=None, actor=""):
        yield AgentEvent("route", {"route": "tools", "lang": "ru", "query": question})
        pending = {"tool": "block_card", "args": {"client_id": 41, "reason": "кража"},
                   "destructive": True, "description": "", "thread_id": "t-1"}  # fmt: skip
        yield AgentEvent("done", {"answer": "", "hits": [], "sql_result": None, "tools": [],
                                  "pending": pending})  # fmt: skip

    def resume(self, thread_id, approved, actor=""):
        self.resumed.append((thread_id, approved, actor))
        yield AgentEvent("done", {"answer": "Готово", "hits": [], "sql_result": None,
                                  "tools": [{"name": "block_card", "status": "done"}],
                                  "pending": None})  # fmt: skip


@pytest.fixture
def client(monkeypatch):
    from bankmate.api import main
    from bankmate.auth import deps

    memory = ChatMemory(fakeredis.FakeRedis(decode_responses=True), 600, 20)
    agent = FakeAgent()
    audit: list[tuple] = []
    monkeypatch.setattr(main, "get_memory", lambda: memory)
    monkeypatch.setattr(deps, "get_memory", lambda: memory)
    monkeypatch.setattr(main, "get_agent", lambda: agent)
    monkeypatch.setattr(main.users, "audit", lambda user, action, details=None, session_id=None:
                        audit.append((user.username if user else None, action)))  # fmt: skip
    c = TestClient(main.app)  # без with: lifespan (БД) не запускается
    c.agent, c.audit = agent, audit
    return c


def auth(role: str, name: str | None = None) -> dict:
    return {"Authorization": f"Bearer {issue_token(User(name or role, role))}"}


def test_requests_without_token_are_rejected(client):
    assert client.get("/documents").status_code == 401
    assert client.post("/chat/stream", json={"question": "Привет"}).status_code == 401
    bad = {"Authorization": "Bearer not-a-jwt"}
    assert client.get("/sessions/00000000-0000-0000-0000-000000000001/messages",
                      headers=bad).status_code == 401  # fmt: skip


def test_analyst_cannot_upload_or_read_audit(client):
    files = {"file": ("a.md", b"# x", "text/markdown")}
    assert client.post("/documents", files=files, headers=auth("analyst")).status_code == 403
    assert client.get("/audit", headers=auth("operator")).status_code == 403


def _pending_session(client, role: str) -> str:
    r = client.post("/chat", json={"question": "Заблокируй карту клиента 41"}, headers=auth(role))
    assert r.status_code == 200
    body = r.json()
    assert body["pending"]["required_role"] == "supervisor"
    assert "thread_id" not in body["pending"]
    return body["session_id"]


def test_destructive_action_needs_supervisor(client):
    sid = _pending_session(client, "operator")
    r = client.post("/chat/resume/stream", json={"session_id": sid, "approved": True},
                    headers=auth("operator"))  # fmt: skip
    assert r.status_code == 403
    assert client.agent.resumed == []
    assert ("operator", "action_denied") in client.audit
    # действие осталось ждать: операционист может его отклонить
    r = client.post("/chat/resume/stream", json={"session_id": sid, "approved": False},
                    headers=auth("operator"))  # fmt: skip
    assert r.status_code == 200
    assert client.agent.resumed == [("t-1", False, "operator")]
    assert ("operator", "action_rejected") in client.audit


def test_supervisor_approval_is_executed_once_and_audited(client):
    sid = _pending_session(client, "supervisor")
    body = {"session_id": sid, "approved": True}
    r = client.post("/chat/resume/stream", json=body, headers=auth("supervisor"))
    assert r.status_code == 200 and "event: done" in r.text
    assert client.agent.resumed == [("t-1", True, "supervisor")]
    assert ("supervisor", "action_approved") in client.audit
    assert ("supervisor", "action_result") in client.audit
    assert client.post("/chat/resume/stream", json=body,
                       headers=auth("supervisor")).status_code == 404  # fmt: skip


def test_foreign_session_is_hidden(client):
    sid = _pending_session(client, "supervisor")
    other = auth("supervisor", name="someone-else")
    assert client.get(f"/sessions/{sid}/messages", headers=other).status_code == 404
    assert client.post("/chat/resume/stream", json={"session_id": sid, "approved": True},
                       headers=other).status_code == 404  # fmt: skip
    assert client.agent.resumed == []


def test_favicon_is_public(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    r = client.get("/static/favicon.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")


def test_logout_revokes_only_this_token(client):
    other_device = auth("operator")
    token = auth("operator")
    assert client.get("/auth/me", headers=token).status_code == 200
    assert client.post("/auth/logout", headers=token).status_code == 204
    r = client.get("/auth/me", headers=token)
    assert r.status_code == 401 and "вышли" in r.json()["detail"]
    assert client.get("/auth/me", headers=other_device).status_code == 200
    assert ("operator", "logout") in client.audit


def test_role_requirement_wording(client):
    sid = _pending_session(client, "operator")
    r = client.post("/chat/resume/stream", json={"session_id": sid, "approved": True},
                    headers=auth("operator"))  # fmt: skip
    assert r.json()["detail"] == "Подтвердить может только супервайзер"
    files = {"file": ("a.md", b"# x", "text/markdown")}
    r = client.post("/documents", files=files, headers=auth("analyst"))
    assert r.json()["detail"] == "Нужна роль: операционист или выше"
