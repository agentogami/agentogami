"""T02.98: the pair-integrity validator, last; fit stops with context (compose-context.md section 5 row 02.98 and
section 6 I13; design section 10.1 L997-1001, I13 L534, section 8.6 L897).

No request reaches the gateway with a tool call whose result is missing, or a result whose call is missing: the
validator (`context/pairs.py:PairIntegrity`) checks the request after every client capability and stops a split
one with `limit_reached(context)`; it never repairs, and it never changes what is stored. A request that cannot fit
its model's window is stopped by the gateway's fit check (02.53), after the validator.

- `test_split_pairs_finds_every_split`: the pair rule on its own, with Hermes's precautions as cases (no database).
- `test_validator_runs_after_client_processor`: a client capability drops one tool result of an earlier turn, as
  a history processor (`ProcessHistory`) or in its own `wrap_model_request`; the run stops with
  `LimitReached(context)` and no request is sent. The control, the same run with no such client, sends a request
  whose every `tool_use` has its `tool_result`.
- `test_user_text_before_results_stops_with_context`: a client `ProcessHistory` moves the user text ahead of the
  results in one request; a user turn closes the open calls, so the results are split from them and the run stops
  with `LimitReached(context)`, nothing sent or admitted. The control, the SDK's own order (results, then the text),
  is sent whole.
- `test_validator_last_in_order_is_enforced`: a client capability placed after the validator, at build
  (`build_engine`: `SpecRejected`) and at run start (`Composer.check`: `GovernanceBypass`).
- `test_unfittable_history_stops_with_context_and_no_request`: through the composed engine, a history beyond a
  64,000-token window stops with `LimitReached(context)`: no request on the census, no reservation, and the
  gateway's warning. The same history with one pair split stops at the validator, before the gateway counts it:
  the validator's warning, and none of the gateway's.
- `test_spilled_result_keeps_its_pair`: through runtime and the artifact store, a result spilled as it returns
  (over its tool's 10K tokens) and one spilled after the step (the step over 30% of the window) each keep their
  call: the request after the call carries the `<persisted-output>` block as that call's `tool_result`, and the
  run completes. Ported from the legacy `tests/test_he_fix_context.py::TestClearingOnlyUnderPressure::
  test_over_the_trigger_one_batch_clears_everything_outside_the_tail` (L192-204: "the call and its id stay
  (pairing, must rule C2)"), the one pairing case there: a batch that replaces old results' bodies keeps each
  call's ID. Stage 2 has no clearing (compaction is spec 04's); the step's spill is the batch that replaces bodies.
- `test_stored_messages_unchanged_by_validator`: the caller's history objects and the run's stored history are
  the same before and after the validator, for a whole history (the run completes) and a split one (it stops).

The Postgres tests use `context_db` (a migrated schema of its own); the spill test uses `pairs_runtime_db`, the
execute tests' rig (`tests/kernel/runtime/execute_harness.py`) on a schema of its own.
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from context_harness import LIMITS, PROMPT, BudgetDb, example
from pydantic_ai import capture_run_messages
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, ProcessHistory
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    NativeToolCallPart,
    NativeToolReturnPart,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

# `context_harness` has put the compose tests' folder on `sys.path`; the runtime tests' folder goes on it here,
# for the execute tests' rig and its probe tools.
_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from compose_harness import (  # noqa: E402
    CLIENT_ID,
    DEV_YAML,
    FAKE_KEY,
    RecordingEmit,
    dev_secrets,
    fixed_ceiling,
    make_budget,
    run_deps,
)
from execute_harness import LOOK, Call, Rig, Turn  # noqa: E402
from runtime_harness import RuntimeDb, migrated_runtime_db  # noqa: E402

from agentogami.adapters.artifacts import FilesystemArtifactStore  # noqa: E402
from agentogami.contracts import GovernanceBypass, LimitReached, LimitReason, PreparedAction, Secret, SpecRejected  # noqa: E402
from agentogami.kernel.compose import Composer, DeploySpec, build_engine, load_deploy  # noqa: E402
from agentogami.kernel.context.pairs import PairIntegrity, split_pairs  # noqa: E402
from agentogami.kernel.context.tail import RequestTail  # noqa: E402
from agentogami.kernel.context.tools import ToolExposure  # noqa: E402
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry  # noqa: E402
from agentogami.kernel.dispatch.spill import PERSISTED_OUTPUT_TAG  # noqa: E402
from agentogami.kernel.gateway import ProviderModel, build_model  # noqa: E402
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

MODEL = "claude-sonnet-4-6"  # the dev file's one model, under its provider `anthropic`
TOOL = "text.word_count"
EARLIER = ("toolu_earlier_1", "toolu_earlier_2")
SPLIT = "the request splits a tool call from its result"
"""The start of the validator's warning (`context/pairs.py`)."""
DOES_NOT_FIT = "request does not fit the context window"
"""The start of the gateway's fit warning (`gateway/model.py:_refuse_what_cannot_fit`, 02.53)."""
PAIRS_REFUSAL = (
    "capabilities: the pair-integrity validator is not right before the request tail (design section 10.1 L1001, I13)"
)


@pytest.fixture(scope="module")
def pairs_runtime_db(pg_schema: PgSchema) -> Any:
    """A schema of its own for this module's runtime test, migrated to head (the runtime tests' `runtime_db`)."""
    yield from migrated_runtime_db(pg_schema)


# --------------------------------------------------------------------------------------------
# Histories
# --------------------------------------------------------------------------------------------


def _earlier_turn() -> list[ModelMessage]:
    """A completed earlier turn of the session: two parallel calls of the example's tool, both answered, then the
    answer. The responses name their provider and model, as stored ones do (the SDK merges no two of them)."""
    first, second = EARLIER
    return [
        ModelRequest(parts=[UserPromptPart("How many words are in: a b, and in: c d e")]),
        ModelResponse(
            parts=[
                ToolCallPart(TOOL, {"text": "a b"}, tool_call_id=first),
                ToolCallPart(TOOL, {"text": "c d e"}, tool_call_id=second),
            ],
            model_name=MODEL, provider_name="anthropic",
        ),
        ModelRequest(parts=[ToolReturnPart(TOOL, 2, tool_call_id=first), ToolReturnPart(TOOL, 3, tool_call_id=second)]),
        ModelResponse(parts=[TextPart("They have 2 and 3 words.")], model_name=MODEL, provider_name="anthropic"),
    ]


def _drop_one_result(messages: list[ModelMessage]) -> list[ModelMessage]:
    """A client's history processor that drops one tool result (I13's injected failure): the first, from the
    first request that holds one. A new list; the request it changes is a copy, and no message is changed."""
    kept: list[ModelMessage] = []
    dropped = False
    for message in messages:
        if not dropped and isinstance(message, ModelRequest):
            results = [part for part in message.parts if isinstance(part, ToolReturnPart)]
            if results:
                message = replace(message, parts=[part for part in message.parts if part is not results[0]])
                dropped = True
        kept.append(message)
    return kept


def _long_history(turns: int = 20, size: int = 16_000) -> list[ModelMessage]:
    """`turns` completed earlier turns, each a call of the example's tool whose result is `size` characters
    (about `size / 4` tokens): 80,000 tokens by default, beyond a 64,000-token window, every pair whole."""
    history: list[ModelMessage] = []
    for turn in range(turns):
        call_id = f"toolu_long_{turn}"
        history += [
            ModelRequest(parts=[UserPromptPart(f"Count the words of text {turn}.")]),
            ModelResponse(
                parts=[TextPart(f"Counting text {turn}."), ToolCallPart(TOOL, {"text": f"text {turn}"}, tool_call_id=call_id)],
                model_name=MODEL, provider_name="anthropic",
            ),
            ModelRequest(parts=[ToolReturnPart(TOOL, "y" * size, tool_call_id=call_id)]),
            ModelResponse(parts=[TextPart(f"Text {turn} is counted.")], model_name=MODEL, provider_name="anthropic"),
        ]
    return history


def _without_one_call(history: list[ModelMessage]) -> list[ModelMessage]:
    """`history` with the call of its first pair removed from its response (a copy): that pair's result is an
    orphan, as in a history loaded or edited without it (Hermes's case for checking every request,
    `agent/turn_request_assembly.py` L155-157)."""
    changed = list(history)
    at = next(index for index, message in enumerate(changed) if isinstance(message, ModelResponse)
              and any(isinstance(part, ToolCallPart) for part in message.parts))
    response = changed[at]
    changed[at] = replace(response, parts=[part for part in response.parts if not isinstance(part, ToolCallPart)])
    return changed


def _dump(messages: list[ModelMessage]) -> bytes:
    return ModelMessagesTypeAdapter.dump_json(messages)


def _wire_pairs(body: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]]]:
    """The `tool_use` IDs of an Anthropic request body, in order, and each `tool_result`'s `tool_use_id` with its
    text, in order."""
    calls: list[str] = []
    results: list[tuple[str, str]] = []
    for message in body["messages"]:
        content = message["content"]
        if isinstance(content, str):
            continue
        for block in content:
            if block["type"] == "tool_use":
                calls.append(block["id"])
            elif block["type"] == "tool_result":
                inner = block.get("content", "")
                text = inner if isinstance(inner, str) else "".join(item.get("text", "") for item in inner)
                results.append((block["tool_use_id"], text))
    return calls, results


# --------------------------------------------------------------------------------------------
# Engines
# --------------------------------------------------------------------------------------------


def _governed(engine: Any, census: CensusTransport) -> Any:
    """The governed model on the dev file's model and prices, its requests going to `census`."""
    prices = Prices(currency="USD", input=400_000, output=2_000_000, cache_read=40_000, cache_write=800_000)
    return build_model(
        "main",
        ProviderModel(wire="anthropic", base_url="https://api.anthropic.com", model_name=MODEL,
                      api_key=Secret(FAKE_KEY), max_output_tokens=1000, window=1_000_000),
        budget=make_budget(RecordingEmit()), units=SqlUnitOfWorkFactory(engine),
        bound=request_bound(prices, 1000), cost=usage_cost(prices), http_client=httpx.AsyncClient(transport=census),
    )


def _deploy(window: int | None = None) -> DeploySpec:
    """The dev file; with `window`, its model's context window."""
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    if window is not None:
        raw["providers"]["anthropic"]["models"][MODEL]["window"] = window
    return DeploySpec.model_validate(raw)


def _composer(engine: Any, census: CensusTransport, deploy: DeploySpec) -> Composer:
    """A fresh `Composer` on `deploy`, its model requests going to `census`."""
    return Composer(
        client_id=CLIENT_ID,
        deploy=deploy,
        units=SqlUnitOfWorkFactory(engine),
        budget=make_budget(RecordingEmit()),
        secrets=dev_secrets(),
        ceiling=fixed_ceiling(),
        http_client=httpx.AsyncClient(transport=census),
    )


async def _drain(ctx: Any, events: Any) -> None:
    """An event stream handler that reads every event: with one, the SDK sends each model request as a stream
    (`node.stream`, the path runtime drives)."""
    async for _event in events:
        pass


def _warnings(caplog: pytest.LogCaptureFixture, start: str) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith(start)]


# --------------------------------------------------------------------------------------------
# The rule
# --------------------------------------------------------------------------------------------


def _ask(text: str = "go") -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(text)])


def _calls(*ids: str) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(TOOL, {"text": i}, tool_call_id=i) for i in ids], model_name=MODEL)


def _results(*ids: str) -> ModelRequest:
    return ModelRequest(parts=[ToolReturnPart(TOOL, 1, tool_call_id=i) for i in ids])


def _said(text: str = "ok") -> ModelResponse:
    return ModelResponse(parts=[TextPart(text)], model_name=MODEL)


_RULE_CASES: dict[str, tuple[list[ModelMessage], list[str]]] = {
    "whole": ([_ask(), _calls("c1", "c2"), _results("c2", "c1"), _said(), _ask()], []),
    "unanswered-call": ([_ask(), _calls("c1", "c2"), _results("c1"), _said(), _ask()], ["c2"]),
    "orphaned-result": ([_ask(), _said(), _results("c1"), _said(), _ask()], ["c1"]),
    "second-result": ([_ask(), _calls("c1"), _results("c1", "c1"), _said(), _ask()], ["c1"]),
    "result-before-any-response": ([_results("c0"), _ask()], ["c0"]),
    # Hermes #94704 (`_pair_tool_calls_positionally` L2929-2935): a result after the next response answers
    # nothing, though its ID is in the transcript; the call is unanswered where it stood.
    "result-after-the-next-response": ([_ask(), _calls("c1"), _said(), _results("c1"), _said(), _ask()], ["c1", "c1"]),
    "unanswered-at-the-end": ([_ask(), _calls("c1"), _ask()], ["c1"]),
    # The results first, then the user text: the order the SDK builds (`_clean_message_history` sorts results to the
    # start of a merged request) and both providers accept.
    "user-text-beside-results": (
        [_ask(), _calls("c1"), ModelRequest(parts=[ToolReturnPart(TOOL, 1, tool_call_id="c1"), UserPromptPart("and")]),
         _said(), _ask()],
        [],
    ),
    # The user text first: it closes the open calls (Hermes `_pair_tool_calls_positionally` L2981-2983), so both
    # calls are unanswered and both results are orphans; the providers reject the wire (Anthropic: a `tool_result`
    # after text in the user turn; OpenAI: a `user` message between the `tool_calls` and the `tool` messages).
    "user-text-before-results": (
        [_ask(), _calls("c1", "c2"),
         ModelRequest(parts=[UserPromptPart("and"), ToolReturnPart(TOOL, 1, tool_call_id="c1"),
                             ToolReturnPart(TOOL, 1, tool_call_id="c2")]),
         _said(), _ask()],
        ["c1", "c2", "c1", "c2"],
    ),
    "retry-of-a-call-answers-it": (
        [_ask(), _calls("c1"), ModelRequest(parts=[RetryPromptPart("bad args", tool_name=TOOL, tool_call_id="c1")]),
         _said(), _ask()],
        [],
    ),
    # A tool's retry closes nothing: it sits among the results (the SDK sorts retry prompts to the start of a merged
    # request), and the user text after them closes nothing either.
    "retry-of-a-call-beside-results": (
        [_ask(), _calls("c1", "c2"),
         ModelRequest(parts=[RetryPromptPart("bad args", tool_name=TOOL, tool_call_id="c1"),
                             ToolReturnPart(TOOL, 1, tool_call_id="c2"), UserPromptPart("and")]),
         _said(), _ask()],
        [],
    ),
    "retry-without-a-tool-is-user-text": (
        [_ask(), _calls("c1"), ModelRequest(parts=[RetryPromptPart("try again", tool_call_id="c1")]), _said(), _ask()],
        ["c1"],
    ),
    # User text again, so it closes the open calls before the results that follow it.
    "retry-without-a-tool-before-results": (
        [_ask(), _calls("c1"),
         ModelRequest(parts=[RetryPromptPart("try again"), ToolReturnPart(TOOL, 1, tool_call_id="c1")]),
         _said(), _ask()],
        ["c1", "c1"],
    ),
    "the-providers-own-calls-are-not-checked": (
        [_ask(), ModelResponse(parts=[NativeToolCallPart("web_search", {}, tool_call_id="n1"),
                                      NativeToolReturnPart("web_search", "found", tool_call_id="n1"), TextPart("ok")],
                               model_name=MODEL), _ask()],
        [],
    ),
}


@pytest.mark.parametrize("case", list(_RULE_CASES))
def test_split_pairs_finds_every_split(case: str) -> None:
    """The pair rule (`split_pairs`): each call answered exactly once in the requests right after its response,
    each result answering a call of the response right before it; Hermes's precautions as cases (an orphan, a
    second result, a result displaced past the next response, an unanswered call at the end). User text closes the
    open calls (Hermes L2981-2983): the results after it are orphans, the results before it answer. A retry prompt
    that names a tool answers its call and closes nothing; one that does not is user text. The provider's own
    calls are not checked. The messages are never changed."""
    messages, expected = _RULE_CASES[case]
    before = _dump(messages)
    assert split_pairs(messages) == expected
    assert _dump(messages) == before


# --------------------------------------------------------------------------------------------
# The validator sees the request after every client capability
# --------------------------------------------------------------------------------------------


class _DropsOneInTheRequest(AbstractCapability[Any]):
    """A client capability that drops one tool result from the request it hands on (`wrap_model_request`, on a
    copy): a processor the SDK runs after every `before_model_request`, in capability order."""

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        return await handler(replace(request_context, messages=_drop_one_result(request_context.messages)))


_CLIENTS: dict[str, Any] = {
    "none": lambda: [],
    "processor": lambda: [ProcessHistory(_drop_one_result)],
    "wrap": lambda: [_DropsOneInTheRequest()],
}


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
@pytest.mark.parametrize("client", list(_CLIENTS))
def test_validator_runs_after_client_processor(
    context_db: BudgetDb, caplog: pytest.LogCaptureFixture, client: str, stream: bool
) -> None:
    """A client capability that drops one tool result of an earlier turn runs before the validator, whether it is
    a history processor (`processor`: `ProcessHistory`, the SDK's replacement for `history_processors=`, in
    `before_model_request`) or changes the request it hands on (`wrap`: `wrap_model_request`): the run stops with
    `LimitReached(context)` before anything is sent or admitted (stop, never repair: design section 8.6 L897,
    ), and the warning names the unanswered call. With no such client (`none`), the same history
    is sent with every call answered on the wire. Over `request` and over `stream`."""
    drop = client != "none"
    seeded = context_db.seed_run()
    census = CensusTransport("anthropic", [Text("Done.")])
    outcome: list[Any] = []

    async def go(engine: Any) -> None:
        agent = build_engine(
            name="pairs-client", model=_governed(engine, census), kernel=KernelToolCapability(ToolRegistry()),
            instructions="Answer.", capabilities=_CLIENTS[client](),
        )
        scope = await fixed_ceiling()(example())
        try:
            result = await agent.run(
                PROMPT, message_history=_earlier_turn(), deps=run_deps(seeded, scope), usage_limits=LIMITS,
                event_stream_handler=_drain if stream else None,
            )
        except LimitReached as stop:
            outcome.append(stop)
        else:
            outcome.append(result.output)

    with caplog.at_level(logging.WARNING):
        context_db.run(go)

    if not drop:
        assert outcome == ["Done."]
        [request] = census.requests
        calls, results = _wire_pairs(json.loads(request.body))
        assert calls == [call_id for call_id, _ in results] == list(EARLIER), (calls, results)
        assert _warnings(caplog, SPLIT) == []
        return
    [stop] = outcome
    assert isinstance(stop, LimitReached) and stop.reason is LimitReason.CONTEXT, stop
    assert census.requests == [], "a request with a split pair was sent"
    assert context_db.reservations(seeded) == [], "a request with a split pair was admitted"
    [warning] = _warnings(caplog, SPLIT)
    assert EARLIER[0] in warning and EARLIER[1] not in warning, warning


def _earlier_turn_with_text() -> list[ModelMessage]:
    """`_earlier_turn` where the request that carries the results also carries user text, after the results: the
    order the SDK builds (it sorts results to the start of a merged request). Whole."""
    history = _earlier_turn()
    answers = history[2]
    history[2] = replace(answers, parts=[*answers.parts, UserPromptPart("Also, thanks.")])
    return history


def _user_text_first(messages: list[ModelMessage]) -> list[ModelMessage]:
    """A client's history processor that moves the user text ahead of the tool results in every request that has
    both (a new list; the request it changes is a copy, and no message is changed)."""
    moved: list[ModelMessage] = []
    for message in messages:
        if isinstance(message, ModelRequest) and any(isinstance(part, ToolReturnPart) for part in message.parts):
            texts = [part for part in message.parts if isinstance(part, UserPromptPart)]
            rest = [part for part in message.parts if not isinstance(part, UserPromptPart)]
            message = replace(message, parts=[*texts, *rest])
        moved.append(message)
    return moved


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
@pytest.mark.parametrize("order", ["results-first", "user-text-first"])
def test_user_text_before_results_stops_with_context(
    context_db: BudgetDb, caplog: pytest.LogCaptureFixture, order: str, stream: bool
) -> None:
    """A user turn closes the open calls (Hermes `_pair_tool_calls_positionally` L2981-2983), so results behind user
    text in one request are split from their calls, and both providers reject that wire (Anthropic: `text` before
    `tool_result` in the user turn; OpenAI: a `user` message between the `tool_calls` and the `tool` messages).
    `user-text-first`: a client history processor (`ProcessHistory`) moves the user text of the request that
    carries the results ahead of them; the run stops with `LimitReached(context)`, nothing is sent (the census has
    no HTTP request) or admitted (no reservation), and the warning names both calls. `results-first`, the control:
    the same history as the SDK builds it sends the results, then the text, with every call answered on the wire.
    Over `request` and over `stream`."""
    moved = order == "user-text-first"
    seeded = context_db.seed_run()
    census = CensusTransport("anthropic", [Text("Done.")])
    outcome: list[Any] = []

    async def go(engine: Any) -> None:
        agent = build_engine(
            name="pairs-user-text", model=_governed(engine, census), kernel=KernelToolCapability(ToolRegistry()),
            instructions="Answer.", capabilities=[ProcessHistory(_user_text_first)] if moved else [],
        )
        scope = await fixed_ceiling()(example())
        try:
            result = await agent.run(
                PROMPT, message_history=_earlier_turn_with_text(), deps=run_deps(seeded, scope), usage_limits=LIMITS,
                event_stream_handler=_drain if stream else None,
            )
        except LimitReached as stop:
            outcome.append(stop)
        else:
            outcome.append(result.output)

    with caplog.at_level(logging.WARNING):
        context_db.run(go)

    if not moved:
        assert outcome == ["Done."]
        [request] = census.requests
        body = json.loads(request.body)
        calls, results = _wire_pairs(body)
        assert calls == [call_id for call_id, _ in results] == list(EARLIER), (calls, results)
        turn = next(
            m["content"] for m in body["messages"]
            if not isinstance(m["content"], str) and any(b["type"] == "tool_result" for b in m["content"])
        )
        assert [block["type"] for block in turn] == ["tool_result", "tool_result", "text"], turn
        assert _warnings(caplog, SPLIT) == []
        return
    [stop] = outcome
    assert isinstance(stop, LimitReached) and stop.reason is LimitReason.CONTEXT, stop
    assert census.requests == [], "a request with the user text before its results was sent"
    assert context_db.reservations(seeded) == [], "a request with the user text before its results was admitted"
    [warning] = _warnings(caplog, SPLIT)
    assert all(call_id in warning for call_id in EARLIER), warning


# --------------------------------------------------------------------------------------------
# Its place, enforced
# --------------------------------------------------------------------------------------------


class _AfterThePairs(AbstractCapability[Any]):
    """A client capability that claims a place after the pair-integrity validator: between it and the request
    tail, so its own `wrap_model_request` would change a request the validator has already passed."""

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="innermost", wrapped_by=(PairIntegrity,), wraps=(RequestTail, ToolExposure))


@pytest.mark.postgres
@pytest.mark.parametrize("when", ["build", "run-start"])
def test_validator_last_in_order_is_enforced(context_db: BudgetDb, example_tools: None, when: str) -> None:
    """At build, `build_engine` refuses a client capability that sorts after the validator (`SpecRejected`); at run
    start, `Composer.check` (runtime's `AgentCheck`, G12) refuses an engine where one was put after the validator
    after assembly (`GovernanceBypass`). The refusal is the validator's rule alone: the tail, the tool
    exposure and the model guard still hold their places."""
    census = CensusTransport("anthropic", [])

    async def go(engine: Any) -> None:
        if when == "build":
            with pytest.raises(SpecRejected) as rejected:
                build_engine(name="after-pairs", model=_governed(engine, census), kernel=KernelToolCapability(ToolRegistry()),
                             instructions="x", capabilities=[_AfterThePairs()])
            assert rejected.value.report["refusals"] == [PAIRS_REFUSAL], rejected.value.report  # type: ignore[index]
            return
        made = _composer(engine, census, _deploy())
        assembled = await made.assemble(await made.register(example(name="pairs-order")))
        made.check(assembled.engine)  # the control: as assembled, it holds
        top = assembled.engine.root_capability.capabilities
        names = [type(cap).__name__ for cap in top]
        assert names[-4:] == ["PairIntegrity", "RequestTail", "ToolExposure", "ModelGuard"], names
        top.insert(len(top) - 3, _AfterThePairs())
        with pytest.raises(GovernanceBypass) as bypass:
            made.check(assembled.engine)
        assert str(bypass.value) == PAIRS_REFUSAL, bypass.value

    context_db.run(go)
    assert census.requests == []


# --------------------------------------------------------------------------------------------
# Fit: the gateway stops what cannot fit, after the validator
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
@pytest.mark.parametrize("split", [False, True], ids=["whole", "split"])
@pytest.mark.law("L3")
def test_unfittable_history_stops_with_context_and_no_request(
    context_db: BudgetDb, example_tools: None, caplog: pytest.LogCaptureFixture, split: bool, stream: bool
) -> None:
    """Protected history beyond the window stops the run: through the composed
    engine on a 64,000-token window (the smallest compose accepts, `window-floor`), 80,000 tokens of recent whole pairs
    stop with `LimitReached(context)` at the gateway's fit check (02.53, design section 7.2 step 1 L594), before
    admission: no request on the census, no reservation, and the gateway's warning. With one pair split, the
    validator stops it first: its warning and none of the gateway's, so the gate never counted the request."""
    # 04.75 now shortens eligible old results. Keep the same 80K-token fuse
    # attack in the protected recent turns, preserving every no-send assertion.
    history = _long_history(turns=2, size=160_000)
    if split:
        history = _without_one_call(history)
    seeded = context_db.seed_run()
    census = CensusTransport("anthropic", [Text("never sent")])
    outcome: list[Any] = []

    async def go(engine: Any) -> None:
        made = _composer(engine, census, _deploy(window=64_000))
        assembled = await made.assemble(await made.register(example(name="pairs-fit")))
        try:
            await assembled.engine.run(
                PROMPT, message_history=history, deps=run_deps(seeded, assembled.ceiling), usage_limits=LIMITS,
                event_stream_handler=_drain if stream else None,
            )
        except LimitReached as stop:
            outcome.append(stop)

    with caplog.at_level(logging.WARNING):
        context_db.run(go)

    [stop] = outcome
    assert stop.reason is LimitReason.CONTEXT, stop
    assert census.requests == [], "a request was sent"
    assert context_db.reservations(seeded) == [], "a request was admitted"
    if split:
        [warning] = _warnings(caplog, SPLIT)
        assert "toolu_long_0" in warning, warning
        assert _warnings(caplog, DOES_NOT_FIT) == [], "the gateway counted a request the validator should have stopped"
    else:
        assert _warnings(caplog, SPLIT) == []
        [warning] = _warnings(caplog, DOES_NOT_FIT)
        assert "window=64000" in warning, warning


# --------------------------------------------------------------------------------------------
# Spill: a spilled result keeps its call
# --------------------------------------------------------------------------------------------


def _filler(chars: int) -> str:
    row = "row of filler text for the pair tests\n"
    return (row * (chars // len(row) + 1))[:chars]


@pytest.mark.postgres
@pytest.mark.parametrize("spill", ["result", "step"])
@pytest.mark.law("L3")
def test_spilled_result_keeps_its_pair(pairs_runtime_db: RuntimeDb, tmp_path: Path, spill: str) -> None:
    """`result`: one call whose result (48,000 characters, about 12,000 tokens) is over its tool's 10,000 is
    spilled as it returns (dispatch step 8, `capability.py:_present`). `step`: three calls of 32,000 characters
    each (8,000 tokens, under the tool's limit) take 24,000 tokens together, over the step's 30% of a 64,000-token
    window (19,200), so the largest is spilled after the step (`capability.py:_fit_the_step`, which replaces the
    part's content in the request). Either way the request after the calls answers every call once, in order, and
    the spilled ones with their `<persisted-output>` block; the stored messages pair; and the run completes."""
    if spill == "result":
        turns = [Turn(calls=(Call(LOOK, {"key": "big"}),)), Turn(text="done")]
        sizes = {"big": 48_000}
        rig = Rig(pairs_runtime_db, turns)
    else:
        turns = [Turn(calls=tuple(Call(LOOK, {"key": key}) for key in ("a", "b", "c"))), Turn(text="done")]
        sizes = {"a": 32_000, "b": 32_000, "c": 32_000}
        rig = Rig(pairs_runtime_db, turns, window=64_000)

    async def look(prepared: PreparedAction) -> str:
        return _filler(sizes[str(prepared.args["key"])])

    rig.probe.on_look = look
    store = FilesystemArtifactStore(tmp_path / "store", client_id=rig.client_id, referenced=_all_referenced)
    outcome = rig.execute(artifacts=store)

    assert outcome.error is None, outcome.error
    run_id = outcome.lease.run_id
    assert pairs_runtime_db.run_row(run_id)["status"] == "completed"
    bodies = rig.census.bodies()
    assert len(bodies) == 2, "the calls, then the answer"
    calls, results = _wire_pairs(bodies[1])
    assert calls == [call_id for call_id, _ in results] and len(calls) == len(sizes), (calls, results)
    spilled = [call_id for call_id, text in results if text.startswith(PERSISTED_OUTPUT_TAG)]
    assert spilled, "nothing was spilled"
    stored = rig.stored(run_id)
    assert split_pairs(stored) == []
    stored_spilled = [
        part.tool_call_id for message in stored for part in message.parts
        if isinstance(part, ToolReturnPart) and str(part.content).startswith(PERSISTED_OUTPUT_TAG)
    ]
    assert stored_spilled == spilled, "the stored history is not what was sent"


async def _all_referenced(names: list[str]) -> set[str]:
    return set(names)


# --------------------------------------------------------------------------------------------
# Stored messages never change
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("split", [False, True], ids=["whole", "split"])
def test_stored_messages_unchanged_by_validator(context_db: BudgetDb, example_tools: None, split: bool) -> None:
    """The validator reads the request and hands it on as it is. Through the composed
    engine, the caller's history objects and the history the run stores (`capture_run_messages`, the run's own
    list) are, byte for byte, the history handed in: when it is whole (the run completes and sends it) and when one
    result is missing (the run stops; nothing repaired, nothing sent)."""
    history = _earlier_turn()
    if split:
        history = _drop_one_result(history)
    before = _dump(history)
    seeded = context_db.seed_run()
    census = CensusTransport("anthropic", [Text("Done.")])
    seen: dict[str, Any] = {}

    async def go(engine: Any) -> None:
        made = _composer(engine, census, _deploy())
        assembled = await made.assemble(await made.register(example(name="pairs-stored")))
        with capture_run_messages() as messages:
            try:
                await assembled.engine.run(
                    PROMPT, message_history=history, deps=run_deps(seeded, assembled.ceiling), usage_limits=LIMITS,
                )
            except LimitReached as stop:
                seen["stop"] = stop
        seen["messages"] = list(messages)

    context_db.run(go)

    assert _dump(history) == before, "the caller's history was changed"
    assert _dump(seen["messages"][: len(history)]) == before, "the run's stored history is not the one handed in"
    if split:
        assert seen["stop"].reason is LimitReason.CONTEXT
        assert census.requests == []
        return
    assert "stop" not in seen
    [request] = census.requests
    calls, results = _wire_pairs(json.loads(request.body))
    assert calls == [call_id for call_id, _ in results] == list(EARLIER)
