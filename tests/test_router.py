from langchain_core.language_models.fake_chat_models import FakeListChatModel

from bankmate.agent.router import decide, parse_decision


def test_parse_valid_json():
    d = parse_decision('{"route": "chat", "query": "Привет"}', "Привет")
    assert (d.route, d.query) == ("chat", "Привет")


def test_parse_json_wrapped_in_text():
    raw = 'Вот ответ:\n```json\n{"route": "rag", "query": "Лимит Platinum"}\n```'
    assert parse_decision(raw, "а для Platinum?").query == "Лимит Platinum"


def test_unknown_route_falls_back_to_rag():
    assert parse_decision('{"route": "weather", "query": "x"}', "x").route == "rag"


def test_garbage_falls_back_to_original_question():
    d = parse_decision("не JSON вообще", "Какой лимит?")
    assert (d.route, d.query) == ("rag", "Какой лимит?")


def test_empty_query_falls_back_to_question():
    assert parse_decision('{"route": "rag", "query": "  "}', "Вопрос").query == "Вопрос"


def test_decide_uses_llm_output():
    llm = FakeListChatModel(responses=['{"route": "rag", "query": "Лимит Platinum"}'])
    history = [{"role": "user", "content": "Лимит по Gold?"}]
    assert decide(llm, "а для Platinum?", history).query == "Лимит Platinum"


def test_decide_survives_llm_failure():
    class Broken(FakeListChatModel):
        def invoke(self, *a, **kw):
            raise ConnectionError("ollama down")

    d = decide(Broken(responses=[""]), "Вопрос", [])
    assert (d.route, d.query) == ("rag", "Вопрос")


def test_answer_lang_only_for_supported_languages():
    assert parse_decision('{"route": "chat", "query": "x", "answer_lang": "en"}', "x").answer_lang == "en"
    assert parse_decision('{"route": "chat", "query": "x", "answer_lang": "de"}', "x").answer_lang is None
    assert parse_decision('{"route": "chat", "query": "x", "answer_lang": null}', "x").answer_lang is None
