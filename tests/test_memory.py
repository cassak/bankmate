import fakeredis

from bankmate.agent.memory import ChatMemory


def _memory(max_messages: int = 20) -> ChatMemory:
    return ChatMemory(fakeredis.FakeRedis(decode_responses=True), 3600, max_messages)


def test_append_and_load_roundtrip_with_unicode():
    m = _memory()
    m.append("s1", {"role": "user", "content": "Лимит?"}, {"role": "assistant", "content": "1 000 000 ₸"})
    assert m.load("s1") == [
        {"role": "user", "content": "Лимит?"},
        {"role": "assistant", "content": "1 000 000 ₸"},
    ]


def test_sessions_are_isolated():
    m = _memory()
    m.append("a", {"role": "user", "content": "x"})
    assert m.load("b") == []


def test_history_is_trimmed_to_last_messages():
    m = _memory(max_messages=4)
    for i in range(10):
        m.append("s", {"role": "user", "content": str(i)})
    assert [x["content"] for x in m.load("s")] == ["6", "7", "8", "9"]


def test_ttl_is_set_and_clear_works():
    m = _memory()
    m.append("s", {"role": "user", "content": "x"})
    assert 0 < m.r.ttl(m._key("s")) <= 3600
    m.clear("s")
    assert m.load("s") == []


def test_pending_action_can_be_taken_only_once():
    import fakeredis

    from bankmate.agent.memory import ChatMemory

    m = ChatMemory(fakeredis.FakeRedis(decode_responses=True), 60, 10)
    m.set_pending("s", {"thread_id": "t", "tool": "create_ticket"})
    assert m.get_pending("s")["tool"] == "create_ticket"
    assert m.pop_pending("s")["thread_id"] == "t"
    assert m.pop_pending("s") is None


def test_session_belongs_to_first_user():
    import fakeredis

    from bankmate.agent.memory import ChatMemory

    m = ChatMemory(fakeredis.FakeRedis(decode_responses=True), 60, 10)
    assert m.claim("s1", "alice")
    assert m.claim("s1", "alice")  # повторно — свой диалог
    assert not m.claim("s1", "bob")
    assert m.owner("s1") == "alice"
