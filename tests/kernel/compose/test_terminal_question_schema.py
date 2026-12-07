"""05.15: Hermes question limits, strict choices and data-only identity."""
import pytest
from pydantic import ValidationError

from agentogami.kernel.compose.questions import QuestionAnswer


@pytest.mark.parametrize("payload", [
    {"questions": []},
    {"questions": [{"question": "Which?"}] * 6},
    {"questions": [{"question": "  "}]},
    {"questions": [{"question": "Which?", "choices": ["A", "B", "C", "D", "E"]}]},
    {"questions": [{"question": "Which?", "choices": ["  "]}]},
    {"questions": [{"question": "Which?", "choices": []}]},
    {"questions": [{"question": "Which?", "choices": ["x" * 8001]}]},
    {"questions": [{"question": "Which?", "choices": [42]}]},
    {"questions": [{"question": "Which?", "multi_select": "yes"}]},
    {"questions": [{"question": "Which?", "session_id": "model-selected"}]},
    {"questions": [{"question": "Which?", "mode": "work"}]},
])
def test_terminal_questions_refuse_unbounded_blank_or_non_data_choices(payload):
    with pytest.raises(ValidationError):
        QuestionAnswer.model_validate(payload)


def test_terminal_questions_keep_actual_answer_text_and_support_open_and_multi_select():
    payload = {"questions": [
        {"question": "Where?", "choices": None, "multi_select": False},
        {"question": "Which?", "choices": ["First", "Second"], "multi_select": True},
    ]}
    assert QuestionAnswer.model_validate(payload).model_dump(mode="json") == payload


@pytest.mark.parametrize("text", ["\x00", "before\x00after", "\ud800", "\udfff"])
@pytest.mark.parametrize("field", ["question", "choice"])
def test_terminal_question_text_rejects_values_that_cannot_persist_exactly(text, field):
    question = {"question": "Which?", "choices": ["Valid"]}
    if field == "question":
        question["question"] = text
    else:
        question["choices"] = [text]
    with pytest.raises(ValidationError):
        QuestionAnswer.model_validate({"questions": [question]})


def test_terminal_question_unicode_and_boundary_choice_roundtrip_without_canonicalization():
    from agentogami.kernel.runtime.execution import without_nul

    payload = {"questions": [{"question": "  کدام؟ café 🌍\n", "choices": ["🌍" * 8000], "multi_select": False}]}
    accepted = QuestionAnswer.model_validate(payload).model_dump(mode="json")
    assert accepted == payload
    assert QuestionAnswer.model_validate(without_nul(accepted)).model_dump(mode="json") == payload
