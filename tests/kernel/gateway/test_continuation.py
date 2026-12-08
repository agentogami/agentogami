"""Long output in parts (G4 runs 1 and 2: whole-file answers cut at 8,192 tokens).

(b) The bounded continuation (`agentogami/kernel/gateway/continuation.py`, `model.py` step 5b): an answer a chat role's model stopped at
its output limit with text is continued in further requests, up to `MAX_ANSWER_PARTS` (4) parts, and merged into ONE answer with the
overlap at each seam trimmed. Each part is admitted and settled like any request, so the run's limits count it. Requested and
streamed, on both wires (the census transport answers every request; no live call).

- the pure parts: the seam (`join_text`, `SeamTrim`: the stream's trim equals the whole text's for every way of cutting the
  continuation into deltas), Hermes's repetition guard (its cases), the request that asks for the next part, the merged response;
- `test_an_answer_cut_three_times_merges_into_one_answer`: 4 requests, one stored response, the usage summed, the history never holds
  the nudge, the live stream shows the answer once;
- `test_the_overlap_at_a_seam_is_trimmed_in_the_answer_and_in_the_stream`;
- `test_an_answer_cut_in_every_part_ends_with_the_note_after_four_parts`;
- `test_the_parts_count_against_the_runs_budget_and_model_request_limits`;
- `test_a_tool_call_cut_keeps_the_cut_off_retry_and_a_text_cut_after_it_is_continued`;
- the stops that are not a refusal: a part cut with no answer written, a repetition loop, a request that would not fit the window,
  a role that answers no person (the summarizer);
- (a) the model rows allow 32,000 with room to retry, a new draft keeps 8,192, and the brain is told the one number.
"""

from __future__ import annotations

import json
import random
from dataclasses import replace
from typing import Any

import pytest
from gateway_harness import WIRES, BudgetDb, Gateway, SeededRun, gateway, run_deps
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, UserPromptPart
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import AsyncEngine
from test_retry_fallback import (
    COST,
    CUT_COST,
    FALLBACK,
    MAIN,
    RETRIED,
    _attempts,
    _caps,
    _cut,
    _empty_cut,
    _engine,
    _found,
    _heard,
    _models,
    _run_seen,
    _settled,
    _stalls,
    _streamed_events,
    _whole,
)

from agentogami.contracts import LimitReached, LimitReason
from agentogami.kernel.gateway import Wire
from agentogami.kernel.gateway.continuation import (
    CONTINUE_PROMPT,
    MAX_ANSWER_PARTS,
    MIN_OVERLAP,
    SeamTrim,
    continuation_messages,
    is_repetition_dominated,
    join_text,
    merged_response,
    text_of,
)
from agentogami.kernel.gateway.model import CUT_ANSWER_NOTE
from agentogami.kernel.gateway.thinking import PREFIX_KEY
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error, Ran, Text

PARTS = ["Part one of the answer, ", "part two of the answer, ", "part three of the answer, ", "and the end."]
WHOLE = "".join(PARTS)
LINE = "The configuration file lists every permission rule once, in this order."
"""A line longer than `MIN_OVERLAP`, the kind of seam a model repeats when told to continue."""


def _part(text: str, *, cut: bool = True) -> Text:
    """One reply of a continued answer: cut at the output limit (120 in, 40 out: `CUT_COST`) or ended (120 in, 30 out: `COST`)."""
    return Text(text, input_tokens=120, output_tokens=40 if cut else 30, finish="length" if cut else "stop")


def _messages_of(request: Any, wire: Wire) -> list[dict[str, Any]]:
    """The turns of a request body, the system prompt apart (the openai wire carries it as a turn)."""
    turns = json.loads(request.body)["messages"]
    return [turn for turn in turns if turn.get("role") in ("user", "assistant")]


def _words(turn: dict[str, Any]) -> str:
    content = turn["content"]
    return content if isinstance(content, str) else "".join(block.get("text", "") for block in content)


async def _ask(gw: Gateway, run: SeededRun, stream: bool) -> tuple[Any, list[Any]]:
    """The agent's run, its model requests streamed (what the runtime reads, `node.stream`) or not: (the result, the events seen)."""
    if not stream:
        return await gw.agent.run("hi", deps=run_deps(run)), []
    events, result = await _streamed_events(gw, run_deps(run))
    return result, events


# --------------------------------------------------------------------------------------------
# The pure parts
# --------------------------------------------------------------------------------------------


def test_the_seam_trims_what_a_continuation_repeats_and_adds_nothing_else() -> None:
    """Ported from hermes-agent@0a374d167 tests/agent/test_partial_stream_finish_reason.py:TestLengthContinuationAssembly, with
    the rule changes (every seam is trimmed, none gets a newline): a distinct continuation is joined as it is, and a repeated tail
    is cut without losing the new text. An overlap under `MIN_OVERLAP` characters is not trimmed, and a continuation may begin
    mid-word."""
    assert join_text("The first half ends here", " and the second half adds new information.") == (
        "The first half ends here and the second half adds new information.")
    repeated = "A sufficiently long repeated transition sentence ends here."
    assert join_text(f"Existing answer. {repeated}", f"{repeated} New inbound details remain visible.") == (
        f"Existing answer. {repeated} New inbound details remain visible.")
    assert join_text("enableAllPerm", "issions: false") == "enableAllPermissions: false", "no newline inside a word"
    assert join_text("x" * 40 + "and so on", "and so on, then") == "x" * 40 + "and so onand so on, then", "9 characters: kept"
    shared = "y" * (MIN_OVERLAP - 1)
    assert join_text("a" + shared, shared + "b") == "a" + shared + shared + "b", "one under the minimum: kept"
    assert join_text("a" + "y" * MIN_OVERLAP, "y" * MIN_OVERLAP + "b") == "a" + "y" * MIN_OVERLAP + "b", "the minimum: trimmed"
    assert join_text("", "x") == "x" and join_text("x", "") == "x" and join_text("", "") == ""


def test_the_longest_overlap_is_trimmed_and_a_repeat_from_the_middle_is_not_one() -> None:
    previous = "intro line one\n" + LINE + "\n" + LINE
    assert join_text(previous, LINE + "\nnext") == previous + "\nnext", "the continuation begins with the last line"
    assert join_text(previous, LINE + "\n" + LINE + "\nnext") == previous + "\nnext", "and with the last two: the longest wins"
    # a continuation that restarts the answer from its beginning is not an overlap at the seam (Hermes keeps it too)
    assert join_text(previous, "intro line one\nmore") == previous + "intro line one\nmore"


def _seam_cases() -> list[tuple[str, str]]:
    previous = "Header.\n" + LINE + "\n" + "k" * 50
    rng = random.Random(373)
    cases = [
        (previous, "k" * 50 + " and then the rest of it."),                 # the whole tail repeated
        (previous, "k" * 49 + "K and the rest"),                            # diverges at the end of the overlap
        (previous, "k" * 31 + " and the rest"),                             # under the minimum
        (previous, "Header.\n" + LINE),                                      # restarts: not a suffix
        (previous, previous[-len(previous):]),                               # the whole previous again
        ("short", "short and sweet, but long enough to be a continuation"),  # previous under the minimum
        (previous, "z"),                                                     # one character
        (previous, ""),
    ]
    for _ in range(300):
        base = "".join(rng.choice("ab\n") for _ in range(rng.randint(0, 160)))
        keep = rng.randint(0, len(base))
        tail = "".join(rng.choice("abc\n") for _ in range(rng.randint(0, 60)))
        cases.append((base, base[len(base) - keep:] + tail))
    return cases


@pytest.mark.parametrize("size", [1, 2, 3, 5, 8, 13, 100, 10_000])
def test_the_seam_trim_of_a_stream_equals_the_trim_of_the_whole_text_for_every_way_of_cutting_it_into_deltas(size: int) -> None:
    """`SeamTrim` is `join_text` applied while the continuation streams: what it shows, in all, is the continuation less its overlap."""
    for previous, continuation in _seam_cases():
        expected = join_text(previous, continuation)[len(previous):]
        trim = SeamTrim(previous)
        shown = [trim.feed(continuation[i:i + size]) for i in range(0, len(continuation), size)]
        shown.append(trim.finish())
        assert "".join(shown) == expected, (previous[-30:], continuation[:30], size)


def test_the_seam_trim_holds_text_only_while_it_could_still_be_an_overlap() -> None:
    previous = "intro\n" + LINE
    trim = SeamTrim(previous)
    assert trim.feed("zzz") == "zzz", "nothing of the previous end starts so: shown at once, never held"
    assert trim.feed(" more") == " more" and trim.finish() == ""
    trim = SeamTrim(previous)
    assert trim.feed(LINE[:10]) == "" and trim.feed(LINE[10:30]) == "", "the beginning of the last line: held"
    assert trim.feed(LINE[30:]) == "", "the whole last line repeated: decided there, and trimmed"
    assert trim.feed(" and a new rule") == " and a new rule", "the overlap is decided at the first piece no suffix continues"
    assert SeamTrim("tiny").feed("abc") == "abc", "a previous under the minimum has no overlap to wait for"
    held = SeamTrim(previous)
    assert held.feed(LINE[:20]) == "" and held.finish() == LINE[:20], "a stream that ends while undecided shows what it held"


def test_the_repetition_guard_is_hermes_s() -> None:
    """Ported from hermes-agent@0a374d167 tests/agent/test_repetition_guard.py (the incident shapes and the fail-open cases)."""
    echo = "好，你幫我更改成 Google Gemini 4 31B。"
    assert is_repetition_dominated(("We need to verify the model setting.\n" + echo + "\n") * 800) is True
    assert is_repetition_dominated(echo * 2000) is True
    counter = "".join(f"Step {i}: I will now carefully re-check the configuration file for the error again.\n" for i in range(200))
    assert is_repetition_dominated(counter) is True
    prose = " ".join(f"Sentence number {i} describes a distinct topic with unique words such as quasar-{i} and nebula-{i} to keep every "
                     "window distinct." for i in range(1200))
    assert is_repetition_dominated(prose) is False
    assert is_repetition_dominated("A. " * 50) is False and is_repetition_dominated("hello ") is False, "short: fail open"
    assert is_repetition_dominated(prose[:6000] + "same line, said once.\n" * 6 + prose[6000:12000]) is False, "scattered: not dominant"


def test_the_next_part_is_asked_with_the_answer_so_far_and_the_nudge_and_the_history_is_untouched() -> None:
    asked = ModelRequest(parts=[UserPromptPart(content="hi")], instructions="Be brief.")
    messages = [asked]
    ask = continuation_messages(messages, "Part one")
    assert messages == [asked], "the caller's list is not changed"
    assert [type(message).__name__ for message in ask] == ["ModelRequest", "ModelResponse", "ModelRequest"]
    assert ask[1].parts == [TextPart(content="Part one")]
    assert [part.content for part in ask[2].parts] == [CONTINUE_PROMPT]
    assert ask[2].instructions == "Be brief.", "a request made without the agent's instruction parts still reads them from the last request"
    assert "Continue exactly where you left off. Do not restart or repeat prior text." in CONTINUE_PROMPT


def test_the_parts_are_one_response_with_the_last_parts_facts_and_every_parts_usage() -> None:
    def part(text: str, finish: str, out: int, *more: Any) -> ModelResponse:
        return ModelResponse(parts=[*more, TextPart(content=text)] if text else [*more], finish_reason=finish,  # type: ignore[arg-type]
                             usage=RequestUsage(input_tokens=100, output_tokens=out), model_name="m", provider_response_id=f"id{out}")

    first, second = part("one ", "length", 40, ThinkingPart(content="t1")), part("two", "stop", 30, ThinkingPart(content="t2"))
    second = replace(second, metadata={PREFIX_KEY: "digest of the continuation request", "kept": 1})
    whole = merged_response([first, second])
    # review 1 finding 5: the last part's thinking was written after the continuation request (the first request, the
    # partial answer and the prompt to continue), and the stored response follows the first request only: a provider that
    # checks the prefix would refuse it or drop it, so a continued answer keeps no thinking and carries no prefix digest
    assert [type(p).__name__ for p in whole.parts] == ["TextPart"], "a continued answer keeps no thinking"
    assert whole.metadata == {"kept": 1}, "nor the continuation request's prefix digest"
    assert whole.parts[0].content == "one two" and whole.finish_reason == "stop" and whole.provider_response_id == "id30"
    assert (whole.usage.input_tokens, whole.usage.output_tokens) == (200, 70)
    assert first.parts[1].content == "one " and first.usage.output_tokens == 40, "the parts are not changed"
    assert merged_response([first]) is first
    call = ModelResponse(parts=[TextPart(content="two "), ToolCallPart("search", {"q": "f"})], finish_reason="tool_call",
                         usage=RequestUsage(input_tokens=1, output_tokens=1))
    mixed = merged_response([first, call])
    assert [type(p).__name__ for p in mixed.parts] == ["TextPart", "ToolCallPart"] and text_of(mixed) == "one two "
    only_calls = merged_response([first, ModelResponse(parts=[ToolCallPart("search", {"q": "f"})], finish_reason="tool_call",
                                                       usage=RequestUsage(input_tokens=1, output_tokens=1))])
    assert [type(p).__name__ for p in only_calls.parts] == ["TextPart", "ToolCallPart"] and text_of(only_calls) == "one "
    nothing = merged_response([first, ModelResponse(parts=[], finish_reason="length", usage=RequestUsage())])
    assert text_of(nothing) == "one " and nothing.finish_reason == "length"


# --------------------------------------------------------------------------------------------
# One answer, in parts (the census transport; both wires, requested and streamed)
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_an_answer_cut_three_times_merges_into_one_answer(
    gateway_db: BudgetDb, wire: Wire, stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Three cuts and an ending are FOUR requests and ONE answer. Each part is its own attempt, admitted `main` with
    its own attempt ID, sent at the role's own limit (8,192: not boosted), and settled from its usage. The run's stored messages
    hold one response, the merged text, with the usage of all four, and neither the nudge nor the cut parts; the second request
    carries the first part as the model's own turn and the nudge after it, the third the first two joined. Streamed, the
    viewers are shown the answer once, part after part, as deltas."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger="agentogami.kernel.gateway.model")

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(text) for text in PARTS[:3]] + [_part(PARTS[3], cut=False), Text("never sent")],
                     SqlUnitOfWorkFactory(engine))
        result, events = await _ask(gw, run, stream)
        return gw, result, events

    gw, result, events = gateway_db.run(go)
    assert result.output == WHOLE
    responses = [message for message in result.all_messages() if isinstance(message, ModelResponse)]
    assert len(responses) == 1 and responses[0].finish_reason == "stop"
    assert [part.content for part in responses[0].parts if isinstance(part, TextPart)] == [WHOLE]
    assert "Continue exactly" not in str(result.all_messages()), "the nudge is the gateway's request, never the run's history"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (4 * 120, 3 * 40 + 30)
    attempts = _attempts(gateway_db, gw, run)
    assert _settled(attempts) == [("main", "settled", 0, CUT_COST)] * 3 + [("main", "settled", 0, COST)]
    assert len({attempt["attempt_id"] for attempt in attempts}) == 4 and _caps(gw) == [8192] * 4
    asked = [_messages_of(request, wire) for request in gw.transport.requests]
    assert [len(turns) for turns in asked] == [1, 3, 3, 3] and all(turns[0]["role"] == "user" for turns in asked)
    for index in (1, 2, 3):
        assert [turn["role"] for turn in asked[index]] == ["user", "assistant", "user"]
        assert _words(asked[index][1]) == "".join(PARTS[:index]) and CONTINUE_PROMPT in _words(asked[index][2])
    assert CONTINUE_PROMPT not in _words(asked[0][0])
    warnings = [record.getMessage() for record in caplog.records if "continuing" in record.getMessage()]
    assert warnings == [f"an answer was cut at its output limit, continuing (part {n} of at most 4): model={MAIN}" for n in (2, 3, 4)]
    if stream:
        assert "".join(_heard(events)) == WHOLE, "the viewers are shown the answer once, as it will be stored"
        assert [json.loads(request.body).get("stream") for request in gw.transport.requests] == [True] * 4


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_the_overlap_at_a_seam_is_trimmed_in_the_answer_and_in_the_stream(gateway_db: BudgetDb, wire: Wire, stream: bool) -> None:
    """A model told to continue often repeats its last lines. The line the first part ends with and the second begins with is in
    the answer once, whatever the deltas' size (the census cuts the text into pieces of 8 characters, so the repeat spans several),
    and a stream shows the viewers the answer without it. A repeat shorter than `MIN_OVERLAP` characters stays (Hermes's rule)."""
    run = gateway_db.seed_run()
    first, second = f"Setup.\n{LINE}", f"{LINE}\nAnd the hooks follow."

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(first), _part(second, cut=False)], SqlUnitOfWorkFactory(engine))
        return gw, *(await _ask(gw, run, stream))

    gw, result, events = gateway_db.run(go)
    assert result.output == f"Setup.\n{LINE}\nAnd the hooks follow." and result.output.count(LINE) == 1
    if stream:
        assert "".join(_heard(events)) == result.output


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_an_answer_cut_in_every_part_ends_with_the_note_after_four_parts(gateway_db: BudgetDb, wire: Wire, stream: bool) -> None:
    """The parts are bounded: five cut replies are scripted, four requests are sent (`MAX_ANSWER_PARTS`), and the merged answer
    ends with the platform note that it was cut (the note stays as the end when N is reached). The response's finish reason stays
    `length`, every part is settled, and the note is the answer's once, not once a part."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(text) for text in (*PARTS, "never sent")], SqlUnitOfWorkFactory(engine))
        return gw, *(await _ask(gw, run, stream))

    gw, result, events = gateway_db.run(go)
    assert MAX_ANSWER_PARTS == 4 and len(gw.transport.requests) == 4
    assert result.output == WHOLE.rstrip() + CUT_ANSWER_NOTE and result.output.count("[Platform note]") == 1
    [stored] = [message for message in result.all_messages() if isinstance(message, ModelResponse)]
    assert stored.finish_reason == "length" and stored.parts[-1].content == result.output
    assert _settled(_attempts(gateway_db, gw, run)) == [("main", "settled", 0, CUT_COST)] * 4
    if stream:
        assert "".join(_heard(events)) == WHOLE, "the live text is the answer; the note is its stored mark"


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_the_parts_count_against_the_runs_budget_and_model_request_limits(gateway_db: BudgetDb, wire: Wire, stream: bool) -> None:
    """Each part is admitted like any request (design section 7.2 step 2), so the run's limits stop the answer between parts as they stop
    any request: with the spend allowance spent by the first part, the second is refused (`budget`); with 2 model requests allowed the
    third is (`model_requests`). Round-16 review 2: the refusal ends the ANSWER, not the run: what was written is the answer, with the note
    that it was cut (the next request of the run is refused all the same). Nothing more is sent, the refused part leaves no reservation,
    the parts that ran are settled, and the run's output is the text of the parts that ran."""
    run = gateway_db.seed_run(spend=CUT_COST)

    async def spent(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(text) for text in (*PARTS, "never sent")], SqlUnitOfWorkFactory(engine))
        return gw, *(await _ask(gw, run, stream))

    gw, result, events = gateway_db.run(spent)
    assert len(gw.transport.requests) == 1 and result.output == PARTS[0].rstrip() + CUT_ANSWER_NOTE
    assert _settled(_attempts(gateway_db, gw, run)) == [("main", "settled", 0, CUT_COST)]
    if stream:
        assert "".join(_heard(events)) == PARTS[0]

    two = gateway_db.seed_run(model_requests=2)

    async def counted(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(text) for text in (*PARTS, "never sent")], SqlUnitOfWorkFactory(engine))
        return gw, *(await _ask(gw, two, stream))

    gw, result, events = gateway_db.run(counted)
    assert len(gw.transport.requests) == 2 and result.output == "".join(PARTS[:2]).rstrip() + CUT_ANSWER_NOTE
    assert _settled(_attempts(gateway_db, gw, two)) == [("main", "settled", 0, CUT_COST)] * 2
    [stored] = [message for message in result.all_messages() if isinstance(message, ModelResponse)]
    assert stored.finish_reason == "length" and stored.parts[-1].content == result.output
    if stream:
        assert "".join(_heard(events)) == "".join(PARTS[:2])


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_each_part_is_settled_before_the_next_is_admitted(gateway_db: BudgetDb, wire: Wire, stream: bool) -> None:
    """The brake admits while settled + held is under the allowance, and a part holds its whole bound (1,000 here) until it is settled.
    With an allowance of 900 and parts that cost 440, the second part is admitted only if the first was settled first (440 < 900), the
    third likewise (880 < 900), and the fourth is refused (1,320), which ends the answer with the note. A part whose hold was still on
    the books would be refused at the second. On the stream path the first part is settled by `continuing`, before it reads the next,
    and not again at the end."""
    run = gateway_db.seed_run(spend=900)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(text) for text in (*PARTS, "never sent")], SqlUnitOfWorkFactory(engine))
        return gw, *(await _ask(gw, run, stream))

    gw, result, _events = gateway_db.run(go)
    assert len(gw.transport.requests) == 3 and result.output == "".join(PARTS[:3]).rstrip() + CUT_ANSWER_NOTE
    assert _settled(_attempts(gateway_db, gw, run)) == [("main", "settled", 0, CUT_COST)] * 3


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_part_that_falls_over_to_a_smaller_window_ends_the_answer_with_the_note(gateway_db: BudgetDb, wire: Wire) -> None:
    """Round-16 review 8: the first part ran on the main model; the next fails twice (the second failure switches), and the fallback's
    window cannot hold the answer so far with its output limit. That is a refusal before anything is sent (the fit of step 1), and it ends
    the answer with the note as a refused admission does, where it stopped the run. Three requests are sent, none to the fallback."""
    run = gateway_db.seed_run()
    long = " ".join(f"word{i}" for i in range(400))

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(long), Error(529, "Overloaded"), Error(529, "Overloaded"), Text("never sent")],
                     SqlUnitOfWorkFactory(engine), fallbacks=[FALLBACK], provider_changes={FALLBACK: {"window": 9_000}})
        return gw, await gw.agent.run("hi", deps=run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output == long + CUT_ANSWER_NOTE and _models(gw) == [MAIN, MAIN, MAIN]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_continuation_part_that_is_retried_shows_the_viewers_all_of_its_text(gateway_db: BudgetDb, wire: Wire) -> None:
    """Round-16 review 1: a part the gateway sends again is read inside the gateway, after the caller's reading of it ended, so its text
    came to the viewers short or not at all while the stored answer held it. (1) A part that wrote nothing (its thinking filled the limit)
    is retried at the doubled limit and its text is shown; (2) a part the transport cut after its first delta ('part'), whose retry repeats
    that delta and goes on, is shown the rest. The shown text is the stored answer, whole, in both."""
    run = gateway_db.seed_run()

    async def thinking(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part("part one"), _empty_cut(), _part(" part two", cut=False)], SqlUnitOfWorkFactory(engine))
        events, result = await _streamed_events(gw, run_deps(run))
        return gw, events, result

    gw, events, result = gateway_db.run(thinking)
    assert result.output == "part one part two" and "".join(_heard(events)) == result.output
    assert [attempt["purpose"] for attempt in _attempts(gateway_db, gw, run)] == ["main", "main", "retry"]
    assert _caps(gw) == [8192, 8192, 16384]

    cut = gateway_db.seed_run()

    async def stalled(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part("part one"), _stalls(1, " part two done"), Text(" part two done", input_tokens=120, output_tokens=30)],
                     SqlUnitOfWorkFactory(engine))
        events, result = await _streamed_events(gw, run_deps(cut))
        return gw, events, result

    gw, events, result = gateway_db.run(stalled)
    assert result.output == "part one part two done" and "".join(_heard(events)) == result.output
    assert [attempt["purpose"] for attempt in _attempts(gateway_db, gw, cut)] == ["main", "main", "retry"]


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_a_tool_call_cut_keeps_the_cut_off_retry_and_a_text_cut_after_it_is_continued(
    gateway_db: BudgetDb, wire: Wire, stream: bool
) -> None:
    """The two mechanisms side by side in one run: a response cut inside a tool call is dropped and sent again at the doubled limit
    (`retry`), the tool runs once, and the answer after it, cut with text, is continued at the role's own limit, not the
    boosted one (the boost is one request's)."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_cut(), _whole(), _part("the fox is "), _part("found", cut=False)], SqlUnitOfWorkFactory(engine))
        agent, census = _engine(gw)
        result = await (_run_seen(agent, run) if stream else agent.run("find the fox", deps=run_deps(run)))
        return gw, census, result[0] if stream else result

    gw, census, result = gateway_db.run(go)
    assert result.output == "the fox is found" and len(census.of(Ran)) == 1
    attempts = _attempts(gateway_db, gw, run)
    assert [attempt["purpose"] for attempt in attempts] == ["main", "retry", "main", "main"]
    assert _caps(gw) == [8192, 16384, 8192, 8192]


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_a_part_cut_with_no_answer_written_adds_nothing_and_the_answer_ends_with_the_note(
    gateway_db: BudgetDb, wire: Wire, stream: bool
) -> None:
    """A continuation whose thinking filled the limit writes nothing (P87's case): on a model whose limit cannot grow no retry is
    made, the part adds no text, and the answer so far ends with the note that it was cut, where the first part's empty cut becomes the
    output-limit note. Two requests, both settled."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part("part one"), _empty_cut(), Text("never sent")], SqlUnitOfWorkFactory(engine),
                     provider_changes={MAIN: {"max_output": 8192}})
        return gw, *(await _ask(gw, run, stream))

    gw, result, _events = gateway_db.run(go)
    assert result.output == "part one" + CUT_ANSWER_NOTE and len(gw.transport.requests) == 2
    assert _settled(_attempts(gateway_db, gw, run)) == [("main", "settled", 0, CUT_COST)] * 2


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_a_repetition_loop_is_not_continued(gateway_db: BudgetDb, wire: Wire, stream: bool, caplog: pytest.LogCaptureFixture) -> None:
    """Hermes's guard, run before the nudge: a cut answer that is a loop would only be asked to continue the loop. One request;
    the provider's text is kept with the note (the behaviour before the continuation)."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger="agentogami.kernel.gateway.model")
    looped = "We need to verify the model setting.\nI will now carefully re-check the configuration file.\n" * 30

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(looped), Text("never sent")], SqlUnitOfWorkFactory(engine))
        return gw, *(await _ask(gw, run, stream))

    gw, result, _events = gateway_db.run(go)
    assert len(gw.transport.requests) == 1 and result.output == looped.rstrip() + CUT_ANSWER_NOTE
    assert any("repetition loop" in record.getMessage() for record in caplog.records)


@pytest.mark.postgres
@pytest.mark.parametrize(("wire", "stream"), RETRIED)
def test_a_part_that_would_not_fit_the_window_ends_the_answer_with_the_note_not_the_run(
    gateway_db: BudgetDb, wire: Wire, stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Step 1's fit rule asked before the admission: the first part fits the model's window with its output limit, the answer it wrote
    makes the next request too big to, and a refusal there would stop the run and lose the answer, so the answer ends with the note."""
    run = gateway_db.seed_run()
    caplog.set_level("WARNING", logger="agentogami.kernel.gateway.model")
    long = " ".join(f"word{i}" for i in range(1500))

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part(long), Text("never sent")], SqlUnitOfWorkFactory(engine), provider_changes={MAIN: {"window": 10_500}})
        return gw, *(await _ask(gw, run, stream))

    gw, result, _events = gateway_db.run(go)
    assert len(gw.transport.requests) == 1 and result.output == long + CUT_ANSWER_NOTE
    assert any("would not fit the window" in record.getMessage() for record in caplog.records)


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_role_that_answers_no_person_is_never_continued(gateway_db: BudgetDb, wire: Wire) -> None:
    """The summarizer's answer would become a summary and the judge asks again by itself: a cut answer of either is handed on as it is
    (no continuation, no note), as before ."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_part("the fox is"), Text("never sent")], SqlUnitOfWorkFactory(engine))
        gw.model.role = "summarizer"
        result = await gw.agent.run("hi", deps=run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    assert result.output == "the fox is" and len(gw.transport.requests) == 1


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_the_reply_before_the_first_part_is_still_a_note_not_a_part_to_continue(gateway_db: BudgetDb, wire: Wire) -> None:
    """P87: a reply cut with no answer written ends with the output-limit note, which is text on a `length` response. It is no answer
    to continue and none to mark: one note, no continuation request."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_empty_cut(), Text("never sent")], SqlUnitOfWorkFactory(engine), provider_changes={MAIN: {"max_output": 8192}})
        return gw, await gw.agent.run("hi", deps=run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output.startswith("[Platform note] This reply was cut") and CUT_ANSWER_NOTE not in result.output
    assert len(gw.transport.requests) == 1


# --------------------------------------------------------------------------------------------
# (a) 32,000 tokens for the agents that write files
# --------------------------------------------------------------------------------------------


def test_the_deployed_model_rows_allow_32000_and_leave_room_for_a_retry_above_it() -> None:
    """The built agents that write files send 32,000 (`FILE_WRITER_MAX_OUTPUT_TOKENS`, NET-NEW: G4 runs 1 and 2 cut 4-file answers
    at 8,192). The model row's `max_output` is the ceiling a design may set (`compose.validate`, rule `max-output`), and round 13's
    P87 finding was that a role equal to its row has zero retries. So the opus row, the model the brain and the agents it builds run
    on, is 64,000 in the platform's file and the brain's two, and 32,000 gets one retry, at the row's own limit."""
    import pathlib
    import yaml
    from agentogami.kernel.gateway.retry import cut_off_retry_cap
    from brain.tool_text import FILE_WRITER_MAX_OUTPUT_TOKENS
    assert FILE_WRITER_MAX_OUTPUT_TOKENS == 32_000
    root = pathlib.Path(__file__).resolve().parents[3]
    rows = []
    for name in ("deploy/dev.yaml", "clients/brain/deploy/dev.yaml", "clients/brain/deploy/prod.yaml"):
        for provider in (yaml.safe_load((root / name).read_text())["providers"] or {}).values():
            for model, row in (provider.get("models") or {}).items():
                if str(model).endswith("claude-opus-4-6"):
                    rows.append((name, row["max_output"], row["window"]))
    assert len(rows) == 3, rows      # the platform's file serves two providers from one anchored row
    for name, max_output, window in rows:
        assert max_output == 64_000 and max_output + 1_000 < window, name
        assert cut_off_retry_cap(32_000, 1, 32_000, limit=max_output, room=None) == 64_000, "one retry at the row's limit"
        assert cut_off_retry_cap(64_000, 2, 32_000, limit=max_output, room=None) is None, "and no more: the second retry would send the cut one's limit again"
        assert cut_off_retry_cap(8_192, 1, 8_192, limit=max_output, room=None) == 16_384, "the default's retries are back too"
        assert [cut_off_retry_cap(cut, n, 8_192, limit=max_output, room=None) for n, cut in ((2, 16_384), (3, 32_768), (4, 64_000))] == [
            32_768, 64_000, None], "16,384, 32,768, 64,000: three retries for the default, then none"


def test_a_design_may_ask_for_32000_on_the_deployed_rows_and_no_more_than_the_row_allows() -> None:
    """`compose.validate`'s `max-output` rule on the brain's own deploy file: 32,000 passes, 64,000 passes, 64,001 is refused with
    the row's number, and the default a new draft starts with stays 8,192 (`DESIGN_DEFAULT_MAX_OUTPUT_TOKENS`, which `designer_hooks`
    caps the brain's main role at): the 32,000 is the designer's one set_model for an agent that hands over whole files, never
    everyone's default. Round 17 raised the brain's OWN limit to 32,000 (`BRAIN_MAX_OUTPUT_TOKENS`) and left that default alone."""
    import pathlib
    import yaml
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose import DeploySpec, validate
    from brain.kernel import BRAIN_MAX_OUTPUT_TOKENS, brain_agentspec
    root = pathlib.Path(__file__).resolve().parents[3]
    deploy = DeploySpec.model_validate(yaml.safe_load((root / "clients/brain/deploy/dev.yaml").read_text()))
    assert BRAIN_MAX_OUTPUT_TOKENS == 32_000 and brain_agentspec().models['main'].max_output_tokens == 32_000
    assert 'client' not in brain_agentspec().models

    def refused(tokens: int) -> list[str]:
        spec = AgentSpec.model_validate({
            "spec_version": 1, "name": "files-probe", "version": "1", "profile": "assist",
            "models": {"main": {"model": "anthropic:claude-opus-4-6", "max_output_tokens": tokens}},
            "instructions": "Hand over the setup files.",
        })
        return [refusal.message for refusal in validate(spec, deploy).refusals if refusal.rule == "max-output"]

    assert refused(8_192) == [] and refused(32_000) == [] and refused(64_000) == []
    [message] = refused(64_001)
    assert "64001" in message and "64000" in message


def test_the_brain_is_told_the_one_number_for_agents_that_hand_over_whole_files() -> None:
    """The platform has no capability or output kind that says an agent writes files (a built agent has no file tool: the
    `tasks` capability's `ws_write` is refused for a designed agent, `spec_routing.bounded`; G4's agent hands the files over as text in
    its replies), so the designer says so with the one `set_model` that exists, and the tool's text names the number and who it is
    for. Not a default: every other agent keeps 8,192."""
    from brain.tool_text import FILE_WRITER_MAX_OUTPUT_TOKENS, P11_DESCRIPTIONS
    text = P11_DESCRIPTIONS["propose_agent_ops"]
    assert f"max_output_tokens {FILE_WRITER_MAX_OUTPUT_TOKENS}" in text
    assert "whole files" in text and "every other agent keeps the default" in text


def test_round_17c_the_brain_composes_on_a_row_below_its_32000_and_its_reserve_is_the_rows() -> None:
    """The live stacks run the brain on `claude-sonnet-4-6` with an 8,192 row. The brain's 32,000 is a REQUEST: compose caps the
    operator-profile brain's role at the row (`validation._uses`), so no `max-output` refusal and the effective reserve is 8,192. A
    built agent's role is the designer's declared limit and is still refused over its row; the default a new draft starts from is
    at most 8,192."""
    import pathlib
    import yaml
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.brain_designer_tools import DESIGN_DEFAULT_MAX_OUTPUT_TOKENS
    from agentogami.kernel.compose import DeploySpec, validate
    from agentogami.kernel.compose.validation import _uses
    from brain.kernel import BRAIN_MAX_OUTPUT_TOKENS, brain_agentspec
    root = pathlib.Path(__file__).resolve().parents[3]
    raw = yaml.safe_load((root / "clients/brain/deploy/dev.yaml").read_text())
    sonnet = "claude-sonnet-4-6"
    for row, expected in ((8_192, 8_192), (4_096, 4_096), (64_000, BRAIN_MAX_OUTPUT_TOKENS)):
        raw["providers"]["anthropic"]["models"][sonnet]["max_output"] = row
        deploy = DeploySpec.model_validate(raw)
        spec_raw = brain_agentspec().model_dump(mode="json")
        spec_raw["models"]["main"]["model"] = f"anthropic:{sonnet}"
        brain = AgentSpec.model_validate(spec_raw)
        assert [r.message for r in validate(brain, deploy).refusals if r.rule == "max-output"] == [], row
        # the main role's own model (its fallback chain's links are uses of the same role, `models.main.fallback.<n>`, each capped
        # to its own row: the brain's 128,000-token fallbacks keep the 32,000 request)
        [main] = [use.found for use in _uses(brain, deploy) if use.where == "models.main"]
        assert main.max_output_tokens == expected, row
        assert {use.found.max_output_tokens for use in _uses(brain, deploy) if use.where.startswith("models.main.fallback.")} == {
            BRAIN_MAX_OUTPUT_TOKENS}
    # the guard stays for a designer-declared limit on a built agent (assist profile)
    built = AgentSpec.model_validate({"spec_version": 1, "name": "built", "version": "1", "profile": "assist",
        "models": {"main": {"model": f"anthropic:{sonnet}", "max_output_tokens": 32_000}}, "instructions": "Answer."})
    raw["providers"]["anthropic"]["models"][sonnet]["max_output"] = 8_192
    assert [r.rule for r in validate(built, DeploySpec.model_validate(raw)).refusals if r.rule == "max-output"] == ["max-output"]
    assert DESIGN_DEFAULT_MAX_OUTPUT_TOKENS == 8_192
