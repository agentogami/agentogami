"""through the packaged brain, the real kernel and Studio's routes, with a scripted model (no live model, no network): the
words of the client's turn that failed at the provider reach the designer on the client's next turn, and Studio's thread shows
them once, where the client wrote them.

The harness is `test_brain_tail_resume._run` (a design conversation in brain:<wid>, each turn started through the sessions route).
"""
import json

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_tail_resume import GOOD, NEEDS, _run
from test_brain_designer_tools_native import WORDS

from agentogami.testing.census.models import Error, Text, ToolCall

pytestmark = pytest.mark.postgres

ASK = "make the tone formal and add a refund rule"


def _user_texts(body):
    texts = []
    for message in json.loads(body)["messages"]:
        if message["role"] != "user":
            continue
        content = message["content"]
        for block in content if isinstance(content, list) else [{"type": "text", "text": content}]:
            if block.get("type") == "text":
                texts.append(block["text"])
    return texts


def test_the_designer_reads_the_failed_turns_words_on_the_next_turn(brain_api_db, brain_client, tmp_path, monkeypatch):
    from brain import tool_text
    script = [Error(status=400, message="scripted refusal"), Text("Noted: formal tone and a refund rule.")]
    turns = [(ASK, "words-1", False), ("please continue", "words-2", False)]
    bodies, rows, _wid, _products, _settings, _estimates = _run(brain_api_db, brain_client, tmp_path, monkeypatch,
                                                                tool_text.PROMPT, script, turns)
    assert [row["status"] for row in rows] == ["failed", "completed"], "fixture: the first turn failed at the provider"
    [second] = bodies[1]
    texts = _user_texts(second)
    carried = [text for text in texts if ASK in text]
    assert len(carried) == 1, [text[:120] for text in texts]
    assert carried[0].startswith("[platform note: an earlier message of this conversation was not answered")
    assert texts.index(carried[0]) < texts.index("please continue")


def test_the_thread_shows_the_carried_words_once():
    """Studio's thread (`_wire_transcript`) leaves out the platform's carried copy in the next turn's message; the failed turn's
    own message stays where the client wrote it. A client message that only looks like a carry (the same opening, alone in its
    request) is the client's and is shown."""
    from agentogami.hosts.workspace_transcripts import _wire_transcript
    from agentogami.kernel.runtime.failed_turns import carried_text
    carry = carried_text(ASK, "an error stopped it before it finished", writes=False)
    forged = "[platform note: an earlier message of this conversation was not answered. hi"
    rows = [
        ("run_a", 0, ModelRequest(parts=[UserPromptPart(ASK)])),
        ("run_b", 0, ModelRequest(parts=[UserPromptPart(carry), UserPromptPart("please continue")])),
        ("run_b", 1, ModelResponse(parts=[TextPart("Noted.")])),
        ("run_c", 0, ModelRequest(parts=[UserPromptPart(forged)])),
    ]
    shown = [[part["text"] for part in message["parts"]] for message in _wire_transcript(rows)]
    assert shown == [[ASK], ["please continue"], ["Noted."], [forged]]


def _tool_results(body):
    """The text of each tool result a request carries."""
    found = []
    for message in json.loads(body)["messages"]:
        for block in message["content"] if isinstance(message["content"], list) else []:
            if block.get("type") == "tool_result":
                content = block.get("content")
                found.append(content if isinstance(content, str) else json.dumps(content))
    return found


def test_the_designer_can_act_on_the_carried_request(brain_api_db, brain_client, tmp_path, monkeypatch):
    """I3: the client's design request failed at the provider; on "please continue" the designer records the needs and edits
    the draft with an internal audience quoting the client's sentence from the carried request (`propose_agent_ops`). An
    internal audience is checked against what the client wrote only, never the needs file (`said_by_client_themselves`), so the
    batch lands only when the evidence check reads the words inside the platform's copy as the client's."""
    from brain import tool_text
    staff = "Only our own staff will use it at the counter, never guests."
    ops = [GOOD[0], {"op": "set_audience", "audience": "internal", "evidence": {"kind": "client_words", "text": staff}}]
    script = [Error(status=400, message="scripted refusal"), ToolCall("record_needs", {"statements": NEEDS}),
              ToolCall("propose_agent_ops", {"ops": ops}), Text("Done: the purpose and the audience are set.")]
    turns = [(f"{WORDS}. {staff}", "act-1", False), ("please continue", "act-2", False)]
    bodies, rows, *_ = _run(brain_api_db, brain_client, tmp_path, monkeypatch, tool_text.PROMPT, script, turns)
    assert [row["status"] for row in rows] == ["failed", "completed"]
    proposed = [result for result in _tool_results(bodies[1][-1]) if "failed_cycles" in result or '\\"ok\\"' in result]
    assert len(proposed) == 1 and '\\"ok\\": true' in proposed[0], proposed


def test_a_failed_autopilot_wake_is_not_carried(brain_api_db, brain_client, tmp_path, monkeypatch):
    """I4: the platform's own wake in brain:<wid> (`Runtime._start_host_continuation`, origin `unclassified`) fails; its input is
    the platform's text, so the client's next turn does not carry it."""
    from brain import tool_text
    wake = "[Platform event] the self-test finished; continue."
    script = [Text("Hello."), Error(status=400, message="scripted refusal"), Text("Fine.")]
    turns = [("hello", "wake-1", False), (wake, "wake-2", "wake"), ("what now?", "wake-3", False)]
    bodies, rows, *_ = _run(brain_api_db, brain_client, tmp_path, monkeypatch, tool_text.PROMPT, script, turns)
    assert [row["status"] for row in rows] == ["completed", "failed", "completed"]
    assert all(wake not in text for text in _user_texts(bodies[2][0]))
