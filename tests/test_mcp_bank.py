from types import SimpleNamespace

from bankmate.agent.tools import MAX_RESULT_CHARS, answer_messages, to_text
from bankmate.mcp_bank.client import ToolSpec, _result_payload
from bankmate.mcp_bank.core import _clean


def test_structured_result_is_unwrapped():
    r = SimpleNamespace(structured_content={"result": [1, 2]}, content=[])
    assert _result_payload(r) == [1, 2]
    r = SimpleNamespace(structured_content={"a": 1, "b": 2}, content=[])
    assert _result_payload(r) == {"a": 1, "b": 2}


def test_text_result_is_parsed_as_json():
    r = SimpleNamespace(structured_content=None, content=[SimpleNamespace(text='{"x": 1}')])
    assert _result_payload(r) == {"x": 1}
    r = SimpleNamespace(structured_content=None, content=[SimpleNamespace(text="not found")])
    assert _result_payload(r) == "not found"


def test_tool_spec_as_openai_tool():
    spec = ToolSpec("get_loan_status", "Loan", {"type": "object"}, True, False)
    assert spec.as_openai_tool()["function"]["name"] == "get_loan_status"


def test_long_results_are_truncated_for_small_context():
    assert len(to_text("x" * 10_000)) < MAX_RESULT_CHARS + 20


def test_answer_prompt_lists_calls_and_statuses():
    from decimal import Decimal

    log = [
        {"name": "get_client_profile", "args": {"client_id": 2}, "status": "done",
         "result": _clean({"balance": Decimal("10.50")})},
        {"name": "create_ticket", "args": {"subject": "x"}, "status": "rejected"},
    ]  # fmt: skip
    text = answer_messages("Клиент 2", log, "ru")[1]["content"]
    assert '"balance": 10.5' in text
    assert "create_ticket" in text and "rejected" in text


def test_ungrounded_ids():
    from bankmate.agent.tools import ungrounded_ids

    known = 'Клиент 2378 {"cards": [{"card_id": 107}]}'
    assert ungrounded_ids({"card_id": 107, "reason": "x"}, known) == []
    assert ungrounded_ids({"card_id": 12345}, known) == ["card_id=12345"]
    assert ungrounded_ids({"client_id": 2378, "priority": "high"}, known) == []
    assert ungrounded_ids({"client_id": None, "subject": "x"}, known) == []
