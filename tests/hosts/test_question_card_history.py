"""P29: an answered (or superseded) question card stays in the conversation history.

The brain asks as the run's typed answer (`final_result` = `QuestionAnswer`, 05.15). The Studio shows it live as
the latest run; once the client answers, that run is history and its tool payload is withheld like every other tool's
(`admin_withheld`, `never_reveal`). The transcript therefore carries the card as its own visible `question` part, for
the terminal question only, so the client, staff and a judge reading the transcript see what was asked.
"""
import json

import pytest
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from sqlalchemy import update
from test_api import ALICE, BOB, OPS, Clock, api_client, api_db, on_the_host, serving  # noqa: F401
from test_workspace_run_attribution import workspace_client
from wiring_harness import settings_for

from agentogami.hosts.workspace_transcripts import _wire_transcript
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

QUESTION = {"questions": [
    {"question": "Do you sell **online** or in a shop?", "choices": ["Online", "In a shop"], "multi_select": False},
    {"question": "محصولات شما کجا فروخته می‌شوند؟", "multi_select": False}]}
SHOWN = [{"question": "Do you sell **online** or in a shop?", "choices": ["Online", "In a shop"], "multi_select": False},
         {"question": "محصولات شما کجا فروخته می‌شوند؟", "choices": None, "multi_select": False}]
CANARY = "tool-payload-canary-7c1e"


def call(name, args, call_id):
    return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args, tool_call_id=call_id)])


def back(name, content, call_id):
    return ModelRequest(parts=[ToolReturnPart(tool_name=name, content=content, tool_call_id=call_id)])


def user(text):
    return ModelRequest(parts=[UserPromptPart(content=text)])


def cards(transcript):
    return [(message["role"], part) for message in transcript for part in message["parts"] if part["kind"] == "question"]


def tools(transcript):
    return [part for message in transcript for part in message["parts"] if part["kind"] == "tool"]


def test_the_terminal_question_is_a_visible_part_in_the_assistants_message_and_its_tool_stays_withheld():
    rows = [("run_a", 0, user("Make a bot")),
            ("run_a", 1, ModelResponse(parts=[TextPart(content="I have two questions.")])),
            ("run_a", 2, call("record_needs", {"statements": CANARY}, "c0")),
            ("run_a", 3, back("record_needs", CANARY, "c0")),
            ("run_a", 4, call("final_result", json.dumps(QUESTION), "c1")),   # stored as the model's JSON text
            ("run_a", 5, back("final_result", "Final result processed.", "c1")),
            ("run_b", 0, user("Online")),
            ("run_b", 1, ModelResponse(parts=[TextPart(content="Great.")]))]
    transcript = _wire_transcript(rows, None, {"run_a": SHOWN})
    [(role, card)] = cards(transcript)
    assert role == "assistant", "the card is the brain's, never the client's"
    assert card == {"kind": "question", "id": "run_a:4:0:question", "questions": SHOWN}
    # In order: the question sits in the brain's message, and the client's answer is the next user message.
    flat = [(m["role"], p["kind"], p.get("text")) for m in transcript for p in m["parts"]]
    assert flat[flat.index(("assistant", "question", None)) + 1] == ("user", "text", "Online")
    # Every tool payload, the question call's included, is withheld exactly as before.
    by_name = {part["name"]: part for part in tools(transcript)}
    assert set(by_name) == {"record_needs", "final_result"}
    for part in by_name.values():
        assert part["args"] == {} and part["output"] is None and part["error"] is None
        assert part["admin_withheld"]["never_reveal"] is True and part["admin_withheld"]["reveal_ref"] is None
        assert part["admin_withheld"]["reason"] == "tool_payload"
    assert CANARY not in json.dumps(transcript)
    # The same history without the run's recorded question (the other routes ask for none) shows no card.
    assert cards(_wire_transcript(rows)) == []


def test_only_the_accepted_terminal_question_of_a_run_that_recorded_one_becomes_a_card():
    ok = back("final_result", "Final result processed.", "c")
    retry = ModelRequest(parts=[RetryPromptPart(content="fix it", tool_name="final_result", tool_call_id="c")])
    asked = {"r": SHOWN}
    decoys = [
        ("a run that did not end on the question (limit, stop, failure, plain answer)",
         [("r", 0, call("final_result", QUESTION, "c")), ("r", 1, ok)], {}),
        ("another run's question", [("r", 0, call("final_result", QUESTION, "c")), ("r", 1, ok)], {"other": SHOWN}),
        ("another tool given the same shape", [("r", 0, call("record_needs", QUESTION, "c")),
                                               ("r", 1, back("record_needs", "ok", "c"))], asked),
        ("a call the SDK sent back for a retry", [("r", 0, call("final_result", {"questions": []}, "c")), ("r", 1, retry)], asked),
        ("a call that never got a return", [("r", 0, call("final_result", QUESTION, "c"))], asked),
    ]
    for label, rows, questions in decoys:
        transcript = _wire_transcript(rows, None, questions)
        assert cards(transcript) == [], label
        for part in tools(transcript):
            assert part["args"] == {} and part["output"] is None and part["admin_withheld"]["never_reveal"] is True, label
    # A retried call and a skipped duplicate: one card, beside the call the SDK accepted.
    rows = [("r", 0, call("final_result", {"questions": []}, "bad")),
            ("r", 1, ModelRequest(parts=[RetryPromptPart(content="fix", tool_name="final_result", tool_call_id="bad")])),
            ("r", 2, ModelResponse(parts=[ToolCallPart(tool_name="final_result", args=QUESTION, tool_call_id="good"),
                                          ToolCallPart(tool_name="final_result", args=QUESTION, tool_call_id="twice")])),
            ("r", 3, ModelRequest(parts=[ToolReturnPart(tool_name="final_result", content="Final result processed.", tool_call_id="good"),
                                         ToolReturnPart(tool_name="final_result", content="skipped", tool_call_id="twice")]))]
    [(role, card)] = cards(_wire_transcript(rows, None, asked))
    assert role == "assistant" and card["id"] == "r:2:0:question" and card["questions"] == SHOWN


@pytest.mark.postgres
def test_an_answered_card_is_in_the_saved_designer_transcript(api_db, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("qc")
    root = api_client(tmp)
    model = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": CANARY}), ToolCall("final_result", QUESTION),
                                          Text("Online it is.")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=model, clock=Clock()) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                transcript_url = f"/api/workspaces/{wid}/brain/transcript"
                first = (await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "Make a shop bot", "request_key": "p29-first"})).json()["run_id"]
                [lease] = await api.kernel.runtime.claim("p29-asker", 1)
                await api.kernel.runtime.execute(lease)
                asked = (await client.get(transcript_url, headers=ALICE)).json()
                [(role, card)] = cards(asked["messages"])
                assert role == "assistant" and card["questions"] == SHOWN and card["id"].startswith(f"{first}:")
                # The client answers as the live card does: the next run, keyed to the question.
                answer = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": "Online", "request_key": f"question:{first}"})
                assert answer.status_code == 202, answer.text
                [lease] = await api.kernel.runtime.claim("p29-answer", 1)
                await api.kernel.runtime.execute(lease)
                for body in ((await client.get(transcript_url, headers=ALICE)).text,):
                    assert CANARY not in body, "the other tool's payload must stay withheld"
                saved = (await client.get(transcript_url, headers=ALICE)).json()
                assert saved["latest_run_id"] == answer.json()["run_id"] != first
                # The answered card is still there, in the first run, followed by the client's answer text.
                [(role, card)] = cards(saved["messages"])
                assert role == "assistant" and card["questions"] == SHOWN and card["id"].startswith(f"{first}:")
                flat = [(m["role"], p["kind"], p.get("text")) for m in saved["messages"] for p in m["parts"]]
                assert flat[flat.index(("assistant", "question", None)) + 1] == ("user", "text", "Online")
                assert ("assistant", "text", "Online it is.") in flat
                named = {part["name"]: part for part in tools(saved["messages"])}
                assert set(named) == {"text.word_count", "final_result"}
                for part in named.values():
                    assert part["args"] == {} and part["output"] is None
                    assert part["admin_withheld"]["never_reveal"] is True
                # Whoever may not read this conversation still cannot; the operator reads the same words as the owner.
                assert (await client.get(transcript_url, headers=BOB)).status_code == 404
                operator = await client.get(f"/api/admin/workspaces/{wid}/transcripts/brain", headers=OPS)
                assert operator.status_code == 200, operator.text
                assert [part["questions"] for _role, part in cards(operator.json()["messages"])] == [SHOWN]
                assert CANARY not in operator.text
                # The card is the run's recorded outcome: the same call in a run that did not end on the question is no card.
                for change in ({"status": "limit_reached", "limit_reason": "tool_calls"}, {"status": "completed", "limit_reason": None, "result": "A plain answer."}):
                    async with api.host.engine.begin() as connection:
                        await connection.execute(update(tables.runs).where(tables.runs.c.run_id == first).values(**change))
                    assert cards((await client.get(transcript_url, headers=ALICE)).json()["messages"]) == [], change

    on_the_host(root, scenario())
