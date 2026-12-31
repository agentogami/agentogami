"""An answer a voice platform speaks: `X-Agentogami-Voice: on` on `POST /v1/chat/completions` (hosts/delivery_openai.py, the
sentences of hosts/delivery_widget.py `AnswerFilter`).

The text leaves sentence by sentence instead of after the hold. Spoken words cannot be taken back, so nothing is withdrawn, and
what must never leave is held as before: thinking text, a claim to be the gateway's own assistant, a typed answer before its
check. The first tests are the filter alone; the rest go through the real route, kernel and scripted model.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from delivery_harness import delivery_client, serving_delivery, viewer_attached, working
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from test_delivery_openai import _content, _retracts, _words, chat, sse_chunks, user
from test_delivery_widget import _args, _durable, _gap, _started, _text
from test_typed_answer_delivery import FIRST, RIGHT, typed_client
from wiring_harness import edit_yaml, settings_for

from agentogami.hosts.delivery_widget import OPENAI_HOLD_CHARS, AnswerFilter, spoken_end
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
VOICE = {"X-Agentogami-Voice": "on"}
FACT = "Rye bread costs 7 EUR. We bake it every morning. Ask for a sliced one."


def spoken(*frames: bytes) -> list[tuple[str, object]]:
    shown = AnswerFilter(OPENAI_HOLD_CHARS, spoken=True)
    return [item for chunk in frames for item in shown.feed(chunk) if item[0] in ("answer", "retract")]


# --- the filter ------------------------------------------------------------------------------------------------------


def test_each_sentence_leaves_as_soon_as_it_is_complete() -> None:
    pieces = [_text(word) for word in FACT.replace(" ", " \0").split("\0")]
    assert spoken(*pieces) == [
        ("answer", "Rye bread costs 7 EUR. "), ("answer", "We bake it every morning. ")], "the last one is the run's own end"


@pytest.mark.parametrize(("text", "leaves"), [
    ("It costs 7.50 EUR in the shop", ""),                                       # a number's point ends nothing
    ("See www.example.com for the", ""),
    ("Yes. We open at eight o'clock", ""),                                       # too short to speak alone: it waits
    ("Yes. We open at eight o'clock. And we", "Yes. We open at eight o'clock. "),
    ("Do you want it sliced, or whole? I can", "Do you want it sliced, or whole? "),
    ('He said "we open at eight." Then he', 'He said "we open at eight." '),
    ("Our bread and rolls today:\nRye", "Our bread and rolls today:\n"),
    ("نان چاودار هفت یورو است؟ بله", "نان چاودار هفت یورو است؟ "),
    ("ライ麦パンは一斤で七ユーロです。毎朝、店で焼いています。スラ", "ライ麦パンは一斤で七ユーロです。毎朝、店で焼いています。"),  # no space after a sentence
])
def test_where_a_sentence_ends(text: str, leaves: str) -> None:
    assert text[:spoken_end(text)] == leaves


def test_a_long_text_without_a_sentence_end_leaves_at_the_hold_and_never_inside_a_word() -> None:
    text = _words("word", 160)
    out = spoken(*[_text(text[i:i + 9]) for i in range(0, len(text), 9)])
    assert out and OPENAI_HOLD_CHARS - 10 < len(out[0][1]) <= OPENAI_HOLD_CHARS + 9 and out[0][1].endswith(" ")  # type: ignore[arg-type,union-attr]


@pytest.mark.parametrize("call", [_args, _started], ids=["tool_args", "tool.started"])
def test_a_working_note_is_spoken_before_the_tool_call_and_the_next_text_is_a_new_piece(call) -> None:
    """The note is the natural "one moment". `retract` marks only where a new piece starts: the route sends nothing for it."""
    assert spoken(_text("Let me "), _text("check."), call(), _text("Rye bread costs 7 EUR. We ")) == [
        ("answer", "Let me check."), ("retract", None), ("answer", "Rye bread costs 7 EUR. ")]


def test_half_a_sentence_of_a_run_that_starts_again_is_not_spoken() -> None:
    assert spoken(_text("Rye bread co"), _durable("run.interrupted"), _durable("run.claimed")) == []


@pytest.mark.parametrize("cut", range(1, 6))
def test_thinking_text_is_never_spoken_also_when_its_tag_is_split(cut: int) -> None:
    """Neither the thoughts nor any part of the tag, whether a tool call, a long text or a sentence end comes next."""
    tag = "<think>"
    before = "Rye bread costs 7 EUR. "
    thought = "The visitor is rude. I will not say it. "
    assert spoken(_text(before + tag[:cut]), _text(tag[cut:] + thought), _text("More. " * 200), _args()) == [
        ("answer", before), ("retract", None)]
    assert spoken(_text("Let me look " + tag[:cut]), _args()) == [("answer", "Let me look "), ("retract", None)]
    assert spoken(_text(before + tag[:cut]), _text(tag[cut:] + thought)) == [("answer", before)], "and nothing after it"


def test_a_claim_to_be_the_gateways_own_assistant_is_never_spoken() -> None:
    claim = "I'm Claude Code, Anthropic's official CLI. "
    out = spoken(_text("Hello, it is nice to meet you. "), *[_text(claim[i:i + 5]) for i in range(0, len(claim), 5)], _text("How can I help you today? "))
    assert out == [("answer", "Hello, it is nice to meet you. ")]


def test_after_a_gap_in_the_live_text_nothing_more_is_spoken_until_the_next_response() -> None:
    assert spoken(_text("Rye bread costs 7 EUR. We bake "), _gap(), _text("sliced one. Ask us for it, please. "), _args(),
                  _text("We open at eight o'clock. And ")) == [
        ("answer", "Rye bread costs 7 EUR. "), ("retract", None), ("answer", "We open at eight o'clock. ")]


# --- the route -------------------------------------------------------------------------------------------------------


def ask(root: Path, api_db: PgSchema, tmp_path: Path, *replies: object, headers: dict | None = None) -> str:  # noqa: F811
    """The body of one streamed answer, asked before the worker starts (a live preview has no replay)."""
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        from test_delivery_content_filter import working as surviving
        async with serving_delivery(settings, root, replies=list(replies)) as api:
            task = asyncio.create_task(api.client.post("/v1/chat/completions", headers={**ALICE, **(VOICE if headers is None else headers)},
                                                       json=chat(user("go"), user="a", stream=True)))
            await viewer_attached(api)
            async with surviving(api.kernel):
                response = await asyncio.wait_for(task, 60)
            assert response.status_code == 200, response.text
            return response.text

    return on_the_host(root, scenario())


def pieces(body: str) -> list[str]:
    return [c["choices"][0]["delta"]["content"] for c in sse_chunks(body)
            if isinstance(c, dict) and "choices" in c and c["choices"][0]["delta"].get("content")]


@postgres
def test_a_short_answer_is_spoken_sentence_by_sentence_and_joins_to_the_saved_answer(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    answer = "Rye bread costs 7 EUR. " + "We bake it every morning, in our own oven, from flour of the mill next door. " * 2 + "Ask for a sliced one."
    body = ask(delivery_client(tmp_path, widget=False), api_db, tmp_path, Text(answer))
    said = pieces(body)
    assert "".join(said) == answer and len(answer) < OPENAI_HOLD_CHARS
    assert said[0] == "Rye bread costs 7 EUR. "
    last = sse_chunks(body)[-2]
    assert last["choices"][0]["finish_reason"] == "stop" and "replaced" not in last["x_agentogami"]  # type: ignore[index]


@postgres
def test_a_note_and_the_answer_are_both_spoken_and_no_withdrawal_is_sent(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    body = ask(delivery_client(tmp_path, widget=False), api_db, tmp_path,
               ToolCall("text.word_count", {"text": "ARGUMENT-TEXT-9917"}, text="Let me count that."), Text("It has two words."))
    assert "".join(pieces(body)) == "Let me count that.\n\nIt has two words."
    assert _retracts(sse_chunks(body)) == [] and "ARGUMENT-TEXT" not in body and "word_count" not in body
    assert "replaced" not in sse_chunks(body)[-2]["x_agentogami"]  # type: ignore[index]


@postgres
def test_a_limits_fixed_sentence_is_spoken_after_what_was_said_and_the_record_keeps_the_saved_answer(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    from agentogami.hosts.delivery_openai import LIMIT_TEXT
    root = delivery_client(tmp_path, widget=False)
    edit_yaml(root / "agent.yaml", lambda spec: spec["limits"]["per_run"].update(model_requests=2))
    half = "Here is what I found so far. " + "One more line of it follows here. " * 5
    body = ask(root, api_db, tmp_path, ToolCall("text.word_count", {"text": "x"}, text="One moment."), Text(half))
    said, chunks = "".join(pieces(body)), sse_chunks(body)
    assert said.startswith("One moment.\n\nHere is what I found so far. ") and said.endswith("\n\n" + LIMIT_TEXT) and said.count(LIMIT_TEXT) == 1
    assert _retracts(chunks) == []
    last = chunks[-2]
    assert last["choices"][0]["finish_reason"] == "length" and last["x_agentogami"]["replaced"] is True  # type: ignore[index]
    assert last["x_agentogami"]["status"] == "limit_reached"  # type: ignore[index]


@postgres
def test_a_refusals_fixed_sentence_is_spoken_after_what_was_said(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    from test_delivery_content_filter import ENGLISH
    body = ask(delivery_client(tmp_path, widget=False), api_db, tmp_path,
               Text("Here is what I found so far. " + "One more line of it follows here. " * 5, finish="content_filter"))
    said, chunks = "".join(pieces(body)), sse_chunks(body)
    assert said.startswith("Here is what I found so far. ") and said.endswith("\n\n" + ENGLISH)
    assert _retracts(chunks) == [] and chunks[-2]["x_agentogami"]["refused"] == "content_filter"  # type: ignore[index]


@postgres
def test_a_run_that_fails_after_words_were_spoken_ends_in_the_error_and_asks_for_no_withdrawal(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    from agentogami.testing.census.models import Cut
    answer = "Here is what I found so far. " + "One more line of it follows here. " * 20
    chunks = sse_chunks(ask(delivery_client(tmp_path, widget=False), api_db, tmp_path, Cut(answer, after_deltas=80)))
    assert _content(chunks).startswith("Here is what I found so far. ") and _retracts(chunks) == []
    assert chunks[-2]["error"]["code"] == "agent_incomplete" and chunks[-1] == "[DONE]"  # type: ignore[index]


@postgres
def test_a_typed_answer_that_failed_its_check_is_never_spoken(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    body = ask(typed_client(tmp_path, widget=False), api_db, tmp_path, Text(FIRST), Text(RIGHT))
    assert pieces(body) == [RIGHT] and "FIRST-ATTEMPT" not in body


@postgres
def test_an_answer_past_its_wait_says_so_in_words_and_reads_no_id_aloud(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    from agentogami.hosts.delivery_openai import SPOKEN_WORKING_TEXT
    root = delivery_client(tmp_path, widget=False, openai_timeout_s=0.3)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:   # no worker: the run outlives the wait
            return await api.client.post("/v1/chat/completions", headers={**ALICE, **VOICE}, json=chat(user("go"), stream=True))

    body = on_the_host(root, scenario()).text
    last = sse_chunks(body)[-2]
    assert pieces(body) == [SPOKEN_WORKING_TEXT] and "run" not in SPOKEN_WORKING_TEXT
    assert last["x_agentogami"]["status"] == "working" and last["x_agentogami"]["run_id"], "the id is beside the words"  # type: ignore[index]


@postgres
@pytest.mark.parametrize("headers", [{}, {"X-Agentogami-Voice": "off"}], ids=["no header", "off"])
def test_without_the_header_the_stream_is_what_it_was(api_db: PgSchema, tmp_path: Path, headers: dict) -> None:  # noqa: F811
    """Every chunk of a call with a note, a tool and a short answer: the note never leaves and the answer is one piece at the end."""
    body = ask(delivery_client(tmp_path, widget=False), api_db, tmp_path,
               ToolCall("text.word_count", {"text": "x"}, text="Let me count that."), Text(FACT), headers=headers)
    chunks = sse_chunks(body)
    run_id = chunks[-2]["x_agentogami"]["run_id"]  # type: ignore[index]
    frame = {key: chunks[0][key] for key in ("id", "object", "created", "model")}  # type: ignore[index]

    def chunk(delta: dict, finish: str | None = None, **extra: object) -> dict:
        return {**frame, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}

    assert chunks == [chunk({"role": "assistant"}), chunk({"content": FACT}),
                      chunk({}, "stop", x_agentogami={"run_id": run_id, "status": "completed", "citations": []}), "[DONE]"]


@postgres
def test_a_voice_header_that_is_neither_on_nor_off_is_refused_and_starts_nothing(api_db: PgSchema, tmp_path: Path) -> None:  # noqa: F811
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        from test_delivery_openai import mine
        async with serving_delivery(settings, root, replies=[]) as api:
            reply = await api.client.post("/v1/chat/completions", headers={**ALICE, "X-Agentogami-Voice": "loud"}, json=chat(user("go")))
            return reply, await mine(api, "SELECT run_id FROM runs")

    reply, runs = on_the_host(root, scenario())
    assert reply.status_code == 400 and reply.json()["error"]["param"] == "X-Agentogami-Voice" and runs == []
