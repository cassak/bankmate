"""Память диалога в Redis: список сообщений на сессию, с TTL и ограничением длины."""

import json
from functools import lru_cache

import redis

from bankmate.config import get_settings


class ChatMemory:
    def __init__(self, client: redis.Redis, ttl_seconds: int, max_messages: int):
        self.r = client
        self.ttl = ttl_seconds
        self.max = max_messages

    @staticmethod
    def _key(session_id: str) -> str:
        return f"bankmate:chat:{session_id}"

    def load(self, session_id: str) -> list[dict]:
        return [json.loads(m) for m in self.r.lrange(self._key(session_id), 0, -1)]

    def append(self, session_id: str, *messages: dict) -> None:
        key = self._key(session_id)
        pipe = self.r.pipeline()
        pipe.rpush(key, *(json.dumps(m, ensure_ascii=False) for m in messages))
        pipe.ltrim(key, -self.max, -1)
        pipe.expire(key, self.ttl)
        pipe.execute()

    def clear(self, session_id: str) -> None:
        self.r.delete(self._key(session_id), self._pending_key(session_id))

    # ---------- владелец диалога ----------

    @staticmethod
    def _owner_key(session_id: str) -> str:
        return f"bankmate:owner:{session_id}"

    def claim(self, session_id: str, username: str) -> bool:
        """Первый, кто пишет в диалог, становится его владельцем; чужой диалог — False.
        SET NX атомарен: два пользователя не могут «захватить» один id одновременно."""
        key = self._owner_key(session_id)
        self.r.set(key, username, nx=True, ex=self.ttl)
        if self.r.get(key) != username:
            return False
        self.r.expire(key, self.ttl)
        return True

    def owner(self, session_id: str) -> str | None:
        return self.r.get(self._owner_key(session_id))

    # ---------- действие, ожидающее подтверждения сотрудника ----------

    @staticmethod
    def _pending_key(session_id: str) -> str:
        return f"bankmate:pending:{session_id}"

    def set_pending(self, session_id: str, pending: dict) -> None:
        self.r.set(self._pending_key(session_id), json.dumps(pending, ensure_ascii=False),
                   ex=self.ttl)  # fmt: skip

    def get_pending(self, session_id: str) -> dict | None:
        raw = self.r.get(self._pending_key(session_id))
        return json.loads(raw) if raw else None

    def pop_pending(self, session_id: str) -> dict | None:
        """Атомарно забирает ожидающее действие: одно подтверждение — одно выполнение."""
        raw = self.r.getdel(self._pending_key(session_id))
        return json.loads(raw) if raw else None

    def ping(self) -> bool:
        return bool(self.r.ping())


@lru_cache
def get_memory() -> ChatMemory:
    s = get_settings()
    client = redis.Redis.from_url(s.redis_url, decode_responses=True)
    return ChatMemory(client, s.memory_ttl_hours * 3600, s.memory_max_messages)
