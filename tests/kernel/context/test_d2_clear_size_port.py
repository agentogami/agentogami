"""HE final review B6 ported to the kernel (05.74; was `tests/test_fr_clear_size.py` on the legacy `WindowContextManager`).

The size check of the shortening projection (`agentogami/kernel/context/shortening.py`, 04.75) counts only what shortening
removes, the old tool RESULT text: a call with an 81,000-char argument and the output "ok" wins nothing, so no batch runs
(the call and its arguments are never rewritten); results under the 20,000-token minimum are not shortened one by one but
the eligible results are summed, and a batch that reaches the minimum shortens every one of them.

Pure projection, no model call and no database: the same bound validator `test_shortening.py` drives (`PairIntegrity`).
"""

from __future__ import annotations

import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.usage import RunUsage

from agentogami.kernel.context import shortening
from agentogami.kernel.context.pairs import PairIntegrity, split_pairs
from agentogami.testing.db import run_async
from agentogami.testing.fakes.model import ScriptedModel


def _project(messages):
    async def go():
        model = ScriptedModel([])
        received = []
        request = ModelRequestContext(model=model, messages=messages, model_settings=None,
                                      model_request_parameters=ModelRequestParameters())
        ctx = RunContext(deps=None, model=model, usage=RunUsage())

        async def handler(request):
            received.append(request.messages)
            return ModelResponse(parts=[TextPart("captured without a model call")])

        await PairIntegrity().wrap_model_request(ctx, request_context=request, handler=handler)
        return received[0]
    return run_async(go())


def _old_turn(calls):
    """One old turn: a user prompt, the model's tool calls (id, args, output) and their results, then its text."""
    return [ModelRequest(parts=[UserPromptPart("old goal")]),
            ModelResponse(parts=[ToolCallPart(name, args, call_id) for call_id, name, args, _ in calls]),
            ModelRequest(parts=[ToolReturnPart(name, output, call_id) for call_id, name, _, output in calls]),
            ModelResponse(parts=[TextPart("old turn done")])]


def _recent_turns():
    # the newest three turns stay whole (PROTECTED_TURNS), whatever their size
    out = []
    for turn in range(1, 4):
        out += [ModelRequest(parts=[UserPromptPart(f"turn {turn}")]),
                ModelResponse(parts=[ToolCallPart("research_read", {"topic": f"t{turn}"}, f"recent-{turn}")]),
                ModelRequest(parts=[ToolReturnPart("research_read", "o" * 24_000, f"recent-{turn}")]),
                ModelResponse(parts=[TextPart("done")])]
    return out


def _returns(messages):
    return {part.tool_call_id: part.content for message in messages for part in message.parts
            if isinstance(part, ToolReturnPart)}


def test_he_example_a_big_argument_with_a_short_output_is_not_shortened() -> None:
    messages = _old_turn([("old", "write_file", {"path": "a.txt", "body": "x" * 81_000}, "ok")]) + _recent_turns()
    projected = _project(messages)
    assert _returns(projected) == _returns(messages)
    # the arguments stay whole in every case: a response is passed through as the same object
    assert [m for m in projected if isinstance(m, ModelResponse)] == [m for m in messages if isinstance(m, ModelResponse)]
    assert split_pairs(projected) == []


def test_the_batch_that_wins_nothing_does_not_run(monkeypatch) -> None:
    summarised = []
    real = shortening._summarize_tool_result
    monkeypatch.setattr(shortening, "_summarize_tool_result", lambda *a: summarised.append(a) or real(*a))
    messages = _old_turn([("old", "write_file", {"path": "a.txt", "body": "x" * 81_000}, "ok")]) + _recent_turns()
    _project(messages)
    assert summarised == []


def test_big_outputs_are_still_shortened() -> None:
    # Two results of 48,000 chars each: ~24,000 tokens to win together, over the 20,000-token minimum.
    messages = _old_turn([(f"big{i}", "research_read", {"topic": f"big{i}"}, "y" * 48_000) for i in range(2)]) + _recent_turns()
    returns = _returns(_project(messages))
    for call_id in ("big0", "big1"):
        assert len(returns[call_id]) < 1000 and "shortened" in returns[call_id], call_id
    # the newest turns are not touched
    assert returns["recent-1"] == "o" * 24_000


@pytest.mark.parametrize("chars,runs", [(39_996, False), (40_000, True)])
def test_the_minimum_is_summed_over_the_batch_not_per_result(chars, runs) -> None:
    # two equal results whose estimates together sit just under / at the 20,000-token minimum
    messages = _old_turn([(f"r{i}", "research_read", {"topic": str(i)}, "y" * chars) for i in range(2)]) + _recent_turns()
    returns = _returns(_project(messages))
    assert (returns["r0"] != "y" * chars) is runs and (returns["r1"] != "y" * chars) is runs
