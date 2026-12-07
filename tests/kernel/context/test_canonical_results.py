"""Gap 3 of the cache audit (docs/refactor/caching/01-cache-audit-2026-10-18.md section 4; "send = save"; 02.97):
structured tool results and dict tool-call arguments are rendered canonical (keys sorted, compact, non-ASCII
unescaped) on every request copy, so the bytes a turn sent are the bytes the next turn sends after its history is
reloaded from Postgres JSONB, which keeps an object's keys in its own order.

- `test_dict_result_is_byte_stable_across_a_reload`: a real two-run session through runtime, on Postgres. Run 1's
  tool returns a dict whose keys JSONB reorders; run 2's first request repeats run 1's last request's history byte
  for byte, and the result's text is canonical already on run 1 (what the model saw then is what it sees now). The
  stored row keeps the tool's own value.
- `test_canonical_value_*`, `test_canonical_part_*`, `test_canonical_message_*`: the renderer
  (`events/canonical.py`): nested keys sorted, the same object when already canonical, files and string arguments
  as they are, a structured value first made JSON as the SDK makes it, labels wrapping the canonical text.

Ported from hermes-agent@0a374d16 agent/conversation_loop.py:_canonicalize_tool_call_arguments (L1001-1008) and
`_canonicalize_api_tool_calls` (L1033-1053); see `events/canonical.py`.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, Rig, Turn  # noqa: E402
from pydantic import BaseModel  # noqa: E402
from pydantic_ai.messages import (  # noqa: E402
    BinaryContent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from runtime_harness import RuntimeDb, migrated_runtime_db  # noqa: E402

from agentogami.kernel.context.tail import labelled  # noqa: E402
from agentogami.kernel.events.canonical import canonical_message, canonical_part, canonical_value  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

# The audit's d-faq result: JSONB gives it back as {state, sha256, draft_id, revision, workspace_id}.
RESULT = {"workspace_id": "ws_0123456789ab", "state": "draft", "sha256": "ab" * 32, "draft_id": "drf_1",
          "revision": 3, "note": "café", "nested": {"zeta": 1, "alpha": [{"b": 2, "a": 1}]}}


def canonical_text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    yield from migrated_runtime_db(pg_schema)


def _no_markers(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return json.loads(json.dumps(messages), object_hook=lambda item: {k: v for k, v in item.items() if k != "cache_control"})


@pytest.mark.postgres
def test_dict_result_is_byte_stable_across_a_reload(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "draft"}),)), Turn(text="Saved."), Turn(text="Still saved.")])

    async def on_look(prepared: Any) -> Any:
        return dict(RESULT)

    rig.probe.on_look = on_look
    first = rig.execute("Save the draft.")
    second = rig.execute("Is it saved?")
    assert first.error is None and second.error is None

    # The store reorders the dict's keys (the cause), and keeps the tool's value (storage unchanged).
    [row] = [part for message in rig.stored(first.lease.run_id) if isinstance(message, ModelRequest)
             for part in message.parts if isinstance(part, ToolReturnPart)]
    assert row.content == RESULT, "the stored result is not the tool's own value"
    assert list(row.content) != sorted(RESULT) and list(row.content) != list(RESULT), (
        "JSONB kept an order this test cannot tell apart: pick other keys"
    )

    bodies = rig.census.bodies()
    assert len(bodies) == 3, "run 1: a tool call, then an answer; run 2: an answer"
    turn_one_last, turn_two_first = _no_markers(bodies[1]["messages"]), _no_markers(bodies[2]["messages"])
    # Run 1's last request: the question, the call and its result, with no tail here (no volatile port, no status).
    assert [message["role"] for message in turn_one_last] == ["user", "assistant", "user"]
    assert [block["type"] for block in turn_one_last[-1]["content"]] == ["tool_result"]
    assert json.dumps(turn_two_first[: len(turn_one_last)]) == json.dumps(turn_one_last), (
        "turn 2's first request does not repeat turn 1's last history byte for byte (send = save across a reload)"
    )
    sent = [block for block in turn_one_last[-1]["content"][0]["content"] if block["type"] == "text"]
    assert [block["text"] for block in sent] == [canonical_text(RESULT)], (
        "turn 1 did not already send the canonical form: the model saw other bytes than it sees after a reload"
    )


def test_canonical_value_sorts_every_depth_and_keeps_canonical_values() -> None:
    assert json.dumps(canonical_value(RESULT), ensure_ascii=False, separators=(",", ":")) == canonical_text(RESULT)
    already = {"a": [1, {"b": None, "c": "é"}], "z": 2.5}
    assert canonical_value(already) is already, "an already canonical value was copied"
    assert canonical_value(RESULT) is not RESULT and list(RESULT)[0] == "workspace_id", "the input was changed in place"
    assert canonical_value(["x", 1, True, None]) == ["x", 1, True, None]


def test_canonical_value_makes_structured_values_json_first() -> None:
    class Draft(BaseModel):
        workspace_id: str
        state: str

    @dataclass
    class Row:
        zeta: int
        alpha: int

    assert canonical_value(Draft(workspace_id="w", state="s")) == {"state": "s", "workspace_id": "w"}
    assert list(canonical_value(Draft(workspace_id="w", state="s"))) == ["state", "workspace_id"]
    assert list(canonical_value({"row": Row(zeta=1, alpha=2)})["row"]) == ["alpha", "zeta"]
    assert canonical_value({"t": (2, 1)}) == {"t": [2, 1]}, "a tuple is the JSON array the store gives back"


def test_canonical_part_results_and_dict_arguments_only() -> None:
    result = ToolReturnPart(tool_name="probe.look", tool_call_id="c1", content=dict(RESULT))
    canonical = canonical_part(result)
    assert canonical is not result and (canonical.tool_call_id, canonical.tool_name) == ("c1", "probe.look")
    assert canonical.model_response_str() == canonical_text(RESULT), "the wire text is not the canonical JSON"
    assert list(result.content)[0] == "workspace_id", "the stored part was changed in place"

    image = BinaryContent(data=b"\x89PNG", media_type="image/png")
    listed = ToolReturnPart(tool_name="t", tool_call_id="c2", content=["text", {"b": 1, "a": 2}, image])
    copied = canonical_part(listed)
    assert copied.content[0] == "text" and copied.content[2] is image, "a text or a file of a list changed"
    assert list(copied.content[1]) == ["a", "b"]

    for same in (ToolReturnPart(tool_name="t", tool_call_id="c3", content="plain text"),
                 ToolReturnPart(tool_name="t", tool_call_id="c4", content={"a": 1, "b": 2}),
                 ToolCallPart(tool_name="t", args='{"z": 1, "a": 2}', tool_call_id="c5"),
                 TextPart(content="hi"), UserPromptPart(content="hi")):
        assert canonical_part(same) is same, f"{same!r} was copied"

    call = ToolCallPart(tool_name="t", args={"z": 1, "a": {"y": 1, "b": 2}}, tool_call_id="c6")
    sorted_call = canonical_part(call)
    assert sorted_call.args_as_json_str() == '{"a":{"b":2,"y":1},"z":1}' and sorted_call.tool_call_id == "c6"
    assert list(call.args) == ["z", "a"], "the stored call was changed in place"


def test_canonical_message_labels_the_canonical_text() -> None:
    request = ModelRequest(parts=[ToolReturnPart(tool_name="web.fetch", tool_call_id="c1", content=dict(RESULT))])
    [copied] = labelled([request], frozenset({"web.fetch"}))
    text = copied.parts[0].content
    assert isinstance(text, str) and text.startswith('<untrusted_tool_result source="web.fetch">')
    assert canonical_text(RESULT) in text, "the label wraps another rendering than the canonical one"
    assert canonical_message(request, frozenset()) is not request
    response = ModelResponse(parts=[ToolCallPart(tool_name="t", args={"b": 1, "a": 2}, tool_call_id="c1")])
    assert list(canonical_message(response, frozenset()).parts[0].args) == ["a", "b"]
    plain = ModelResponse(parts=[TextPart(content="hi")])
    assert canonical_message(plain, frozenset()) is plain
