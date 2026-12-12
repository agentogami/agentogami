"""The typed-answer output check (context/typed_answer.py) and the rule it reads (events/answer_schema.py). No model, no
database: the hook with a stand-in run context, as `test_identity.py` reads the identity check."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.exceptions import ModelRetry

from agentogami.contracts import OutputSpec
from agentogami.kernel.compose.questions import ClarifyingQuestion, QuestionAnswer
from agentogami.kernel.context.typed_answer import TypedAnswerCheck
from agentogami.kernel.events.answer_schema import ERRORS_SHOWN, RETRY_CHARS, OutputInvalid, check_answer, object_text, retry_text

SCHEMA = {
    "type": "object",
    "required": ["number", "total"],
    "properties": {"number": {"type": "string"}, "total": {"type": "number"}, "issued": {"type": "string", "format": "date"}},
    "additionalProperties": False,
}
GOOD = '{"number": "INV-7", "total": 12.5}'


class Stop:
    def __init__(self, set_: bool = False) -> None:
        self._set = set_

    def is_set(self) -> bool:
        return self._set


def run(output: Any, *, retry: int = 0, always: bool = False, stopped: bool = False) -> Any:
    check = TypedAnswerCheck(OutputSpec.model_validate({"schema": SCHEMA, "always": always}))
    ctx = SimpleNamespace(deps=SimpleNamespace(stop=Stop(stopped)), retry=retry, max_retries=3)
    return asyncio.run(check.before_output_process(ctx, output_context=None, output=output))


@pytest.mark.parametrize("text, bare", [
    (GOOD, GOOD),
    ("  \n" + GOOD + "\n ", GOOD),
    ("```json\n" + GOOD + "\n```", GOOD),
    ("```\n" + GOOD + "\n```", GOOD),
    ("Here it is: " + GOOD, None),                       # prose around JSON is other text
    ("```json\n" + GOOD + "\n```\nAnything else?", None),  # more than one fenced block's worth
    ("```python\n" + GOOD + "\n```", None),
    ("[1, 2]", None),
])
def test_what_is_read_as_a_json_answer(text: str, bare: str | None) -> None:
    assert object_text(text) == bare


def test_a_matching_answer_passes_as_its_bare_json_text() -> None:
    assert run("```json\n" + GOOD + "\n```") == GOOD


@pytest.mark.parametrize("answer", [
    '{"number": "INV-7", "total": "PRIVATE-VALUE-1"}',          # wrong type
    '{"number": "INV-7"}',                                        # missing a required field
    '{"number": "INV-7", "total": 1, "extra": "PRIVATE-VALUE-2"}',  # a property the schema does not allow
    '{"number": "INV-7", "total": 1, "issued": "PRIVATE-VALUE-3"}',  # not a date
    '{"number": "INV-7", "total": NaN}',                          # not JSON
    '{"number": "INV-7", "total": 1',                             # cut short
])
def test_a_wrong_answer_goes_back_to_the_model_with_its_problems_and_never_its_values(answer: str) -> None:
    with pytest.raises(ModelRetry) as caught:
        run(answer)
    message = str(caught.value)
    assert message.startswith("Your answer must be one JSON object") and "PRIVATE-VALUE" not in message
    assert len(message) <= RETRY_CHARS


def test_the_last_wrong_answer_the_budget_allows_raises_output_invalid_not_a_retry() -> None:
    """`ctx.retry` is the output retries used so far (the SDK's own count); at `max_retries` no retry is left, so the check
    fails the run itself, with the registry's reason, and its message names no value."""
    with pytest.raises(ModelRetry):
        run('{"total": "PRIVATE-VALUE"}', retry=2)
    with pytest.raises(OutputInvalid) as caught:
        run('{"total": "PRIVATE-VALUE"}', retry=3)
    assert caught.value.run_failure_reason == "output_invalid" and "PRIVATE" not in str(caught.value)


def test_other_text_passes_unless_always_and_then_it_is_asked_again() -> None:
    question = "Which invoice: March or April?"
    assert run(question) == question
    with pytest.raises(ModelRetry) as caught:
        run(question, always=True)
    assert "was not a JSON object" in str(caught.value)
    with pytest.raises(OutputInvalid):
        run(question, always=True, retry=3)


def test_the_check_is_skipped_while_the_run_is_stopping_and_data_outputs_are_not_read() -> None:
    assert run("Stopped: the step limit was reached.", always=True, retry=3, stopped=True) == "Stopped: the step limit was reached."
    card = QuestionAnswer(questions=(ClarifyingQuestion(question="Which invoice?", choices=("March", "April")),))
    assert run(card, always=True, retry=3) is card


def test_the_retry_prompt_lists_at_most_five_problems_within_its_length() -> None:
    many = {"type": "object", "properties": {f"f{n}": {"type": "number"} for n in range(12)}}
    answer = "{" + ", ".join(f'"f{n}": "x"' for n in range(12)) + "}"
    checked = check_answer(OutputSpec.model_validate({"schema": many}), answer)
    assert len(checked.problems) == ERRORS_SHOWN + 1
    text = retry_text(checked.problems)
    assert text.count("\n- ") == ERRORS_SHOWN + 1 and text.endswith("Reply again with only the corrected JSON object.")
    long_paths = tuple(f"$.{'k' * 400} must be of type \"number\"" for _ in range(9))
    assert len(retry_text(long_paths)) <= RETRY_CHARS
