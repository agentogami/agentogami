"""T02.50: the gateway skeleton (gateway-budget.md sections 4, 5 row 02.50 and 6; design section 7.2
L589-603, section 4.3 L313, I2 L523, section 12.5 L1295; spec 01 App. A.2 G1, G11).

Every provider request goes to the census transport (`agentogami.testing.census.models`) through the
SDK client `build_model` made, on both anthropic wires: no test reaches a network. The budget is
02.60's real brake on a migrated schema (`postgres`), except where the request must be refused before
admission: there the unit-of-work factory points at a database nobody listens on, so a gateway that
tried to admit would raise `StateUnavailable` instead of the refusal the test expects.

- T02.50 `test_attempt_recorded_before_send`: the reservation is committed when the transport sees the
  request, and the request carries its attempt ID.
- T02.50 `test_no_send_when_admission_refused`: a refusal raises the kernel stop and sends nothing.
- T02.50 `test_clients_built_with_zero_retries`: both wires' SDK clients have `max_retries=0`.
- The reference transport-retries regression at the client (`test_the_sdk_client_does_not_retry_a_503`):
  the SDK client asked directly sends a 503 ONCE, because it does not retry. The regression file of
  section 6 (two requests, two reservations, 1:1: the retry is the gateway's) is 02.52's, in
  tests/regression.

The 02.50 review's fixes (each test was seen red against the fault it names):
- a cancelled request keeps its hold ('s normal stop path), and a failed settlement surfaces and
  keeps it (I12);
- the census's own branches (a repeated attempt, none, two) and its exhaustion message;
- the guard's run is reset however the handler ends; a guard made without `model=` refuses an agent
  on a raw provider model; `GovernedModel` takes a `Model`, never a string.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from gateway_harness import (
    BOUND,
    FAKE_KEY,
    WIRES,
    BudgetDb,
    bound,
    gateway,
    offline,
    price,
    run_deps,
)
from budget_harness import RecordingEmit, make_budget
from pydantic_ai import Agent, ModelAPIError, ModelHTTPError, ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RunUsage, UsageLimits
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    Cancelled,
    GovernanceBypass,
    KernelStop,
    LimitReached,
    LimitReason,
    ReservationPurpose,
    RunDeps,
    StateUnavailable,
)
from agentogami.kernel.context.tail import with_tail
from agentogami.kernel.dispatch.ledger import TokenLedger
from agentogami.kernel.gateway import ATTEMPT_HEADER, Fatal, GovernedModel, ModelGuard, Wire
from agentogami.kernel.gateway.guard import guarded_run
from agentogami.kernel.gateway.model import _first_purpose
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, run_async
from agentogami.testing.census.models import CensusTransport, Error, SentRequest, Text, attempt_mismatches

_offline = offline  # the harness's (`gateway_harness.offline`), shared with test_streaming.py


async def _reservations_seen(engine: AsyncEngine, run_id: str) -> list[dict[str, Any]]:
    """The run's reservations, read on a connection of their own: only what was committed."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT attempt_id, status, held, actual FROM reservations WHERE run_id = :r"), {"r": run_id}
        )
        return [dict(row._mapping) for row in rows]


def _body(request: SentRequest) -> dict[str, Any]:
    return json.loads(request.body)  # type: ignore[no-any-return]


# --------------------------------------------------------------------------------------------
# T02.50: record before send; no send when refused; zero-retry clients.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("wire", WIRES)
def test_attempt_recorded_before_send(gateway_db: BudgetDb, wire: Wire) -> None:
    """Design section 7.2 steps 2-3 (I2): the attempt record commits in its own unit of work before
    the request leaves; at the send, another connection already sees it held, with the attempt ID the
    request carries, and the gateway holds no transaction open across the call."""
    run = gateway_db.seed_run()
    at_send: list[list[dict[str, Any]]] = []

    async def go(engine: AsyncEngine) -> Any:
        async def answer(request: SentRequest) -> Text:
            at_send.append(await _reservations_seen(engine, run.run_id))
            return Text("hello", input_tokens=100, output_tokens=20)

        gw = gateway(wire, [answer], SqlUnitOfWorkFactory(engine))
        result = await gw.agent.run("hi", deps=run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    assert result.output == "hello"
    [request] = gw.transport.requests
    [[seen]] = at_send
    assert request.attempt_ids == (seen["attempt_id"],)
    assert (seen["status"], seen["held"], seen["actual"]) == ("held", BOUND.amount, None)
    # The role's max output, from the model's own settings (`max_completion_tokens` on the OpenAI wire,
    # pydantic_ai 1.107.1 `models/openai.py` L1015).
    assert _body(request)["max_tokens" if wire == "anthropic" else "max_completion_tokens"] == 8192


@pytest.mark.parametrize(
    ("seed", "stop"),
    [
        pytest.param({"spend": 0}, LimitReached(LimitReason.BUDGET), id="budget"),
        pytest.param({"model_requests": 0}, LimitReached(LimitReason.MODEL_REQUESTS), id="model_requests"),
        pytest.param({"cancel_requested": True}, Cancelled(), id="cancelled"),
    ],
)
def test_no_send_when_admission_refused(gateway_db: BudgetDb, seed: dict[str, Any], stop: KernelStop) -> None:
    """Design section 7.2 L596: a refused admission raises the kernel stop (`Refused.stop()`), never a
    provider error the SDK might retry, and the provider is asked nothing."""
    run = gateway_db.seed_run(**seed)

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [Text("never sent")], SqlUnitOfWorkFactory(engine))
        with pytest.raises(KernelStop) as caught:
            await gw.agent.run("hi", deps=run_deps(run))
        return gw, caught.value

    gw, raised = gateway_db.run(go)
    assert type(raised) is type(stop) and str(raised) == str(stop)
    assert gw.transport.requests == []
    assert gateway_db.reservations(run) == []
    assert gateway_db.root_row(run)["held"] == 0


@pytest.mark.parametrize("wire", WIRES)
def test_clients_built_with_zero_retries(wire: Wire) -> None:
    """gateway-budget.md section 4: `build_model` builds the SDK client itself, with `max_retries=0`,
    and hands it to the provider; a provider left to build its own keeps the SDK's default of 2
    (pydantic_ai 1.107.1 `providers/anthropic.py:AnthropicProvider.__init__` L98-110,
    `providers/openai.py:OpenAIProvider.__init__` L82-88; `DEFAULT_MAX_RETRIES = 2` in both SDKs)."""
    gw = _offline(lambda units: _built(wire, units))
    assert gw.model.wrapped.client.max_retries == 0
    default = AnthropicProvider(api_key=FAKE_KEY) if wire == "anthropic" else OpenAIProvider(api_key=FAKE_KEY)
    assert default.client.max_retries == 2, "the precaution guards against the SDK's own default"
    assert gw.model.wrapped.settings == {"max_tokens": 8192}  # the provider model's own; the governed model holds none


async def _built(wire: Wire, units: SqlUnitOfWorkFactory) -> Any:
    return gateway(wire, [], units)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("https://anthropic.test/api/anthropic", "https://anthropic.test/api/anthropic/"),
        ("https://anthropic.test/api/anthropic/v1/", "https://anthropic.test/api/anthropic/"),
    ],
)
def test_the_anthropic_wire_drops_a_trailing_v1(given: str, expected: str) -> None:
    """Hermes `agent/anthropic_adapter.py:_base_client_kwargs` (L358-370): the SDK appends
    `/v1/messages`, so a trailing `/v1` on the base URL is dropped. The OpenAI wire keeps its `/v1`
    (`{base}/openai/v1`, scripts/models.py:anthropic_base_url)."""
    from agentogami.contracts import Secret
    from agentogami.kernel.gateway import ProviderModel, build_model

    def build(units: SqlUnitOfWorkFactory, wire: Wire, base_url: str) -> GovernedModel:
        provider = ProviderModel(wire=wire, base_url=base_url, model_name="m", api_key=Secret(FAKE_KEY),
                                 max_output_tokens=1024)
        return build_model("brain", provider, budget=None, units=units, bound=lambda *a: BOUND, cost=price)  # type: ignore[arg-type]

    async def go(units: SqlUnitOfWorkFactory) -> tuple[str, str]:
        anthropic = build(units, "anthropic", given)
        openai = build(units, "openai", "https://anthropic.test/api/openai/v1")
        return str(anthropic.wrapped.client.base_url), str(openai.wrapped.client.base_url)

    anthropic_url, openai_url = _offline(go)
    assert anthropic_url == expected
    assert openai_url == "https://anthropic.test/api/openai/v1/"


# --------------------------------------------------------------------------------------------
# Settlement (design section 7.2 step 5).
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("wire", WIRES)
def test_settled_from_reported_usage(gateway_db: BudgetDb, wire: Wire) -> None:
    """Settle runs in a new unit of work after the response, from the usage the provider reported,
    priced by the cost seam (02.55's prices; a stub here): the hold is released and the actual is
    settled on the root-run row, with `attempt.admitted` and `attempt.settled` in the outbox."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Text("hello", input_tokens=120, output_tokens=30)], SqlUnitOfWorkFactory(engine))
        await gw.agent.run("hi", deps=run_deps(run))
        return gw

    gw = gateway_db.run(go)
    actual = 120 * 2 + 30 * 5
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("settled", 0, actual)
    assert reservation["attempt_id"] == gw.transport.requests[0].attempt_ids[0]
    assert (reservation["purpose"], reservation["role"], reservation["model"]) == ("main", "brain", "census-model")
    assert gateway_db.root_row(run) == {"settled": actual, "held": 0, "model_requests": 1, "tool_calls": 0}
    assert [event["type"] for event in gateway_db.events(run)] == ["attempt.admitted", "attempt.settled"]


@pytest.mark.parametrize("wire", WIRES)
def test_a_provider_error_keeps_the_hold(gateway_db: BudgetDb, wire: Wire) -> None:
    """An exception from the provider settles `None`, so the whole bound stays held, and the
    error goes on typed (02.52): a 400 is `Fatal(bad_request)`, never retried."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(400, "scripted failure")], SqlUnitOfWorkFactory(engine))
        with pytest.raises(Fatal) as caught:
            await gw.agent.run("hi", deps=run_deps(run))
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert (error.kind, error.status) == ("bad_request", 400)
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("held", BOUND.amount, None)
    assert gateway_db.root_row(run) == {"settled": 0, "held": BOUND.amount, "model_requests": 1, "tool_calls": 0}
    assert len(gw.transport.requests) == 1


@pytest.mark.parametrize("via", ["agent.run", "the-guard-handler"])
@pytest.mark.parametrize("wire", WIRES)
def test_a_cancelled_request_keeps_its_hold(gateway_db: BudgetDb, wire: Wire, via: str) -> None:
    """makes cancelling the run's task the normal stop path, and the cancel lands inside the
    provider call. No response came, so the attempt settles nothing (unknown stays unknown): the
    reservation stays held at the whole bound, and no `attempt.settled` is written. Settling a
    cancelled request at 0 would give back a hold for a request the provider may already be billing.

    Two ways to the request. `agent.run` is the whole path; but the SDK's graph runs inside anyio
    cancel scopes, which cancel again at every await after the first cancel, so there a settlement
    attempted in the `except CancelledError` would be cancelled too and the test could not tell.
    `the-guard-handler` calls the guard's `wrap_model_request` in a plain task, as the SDK does, with
    the model's `request` as the handler: a cancel is delivered once there, and a settlement written
    on the way out would show."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        reached = asyncio.Event()

        async def never_answers(request: SentRequest) -> Text:
            reached.set()
            await asyncio.Event().wait()  # the provider never answers; only the cancel ends this
            return Text("never")  # pragma: no cover

        gw = gateway(wire, [never_answers], SqlUnitOfWorkFactory(engine))
        if via == "agent.run":
            task = asyncio.ensure_future(gw.agent.run("hi", deps=run_deps(run)))
        else:
            ctx = RunContext(deps=run_deps(run), model=gw.model, usage=RunUsage(), run_id=run.run_id)
            request_context = ModelRequestContext(
                model=gw.model, messages=_prompt(), model_settings=None, model_request_parameters=ModelRequestParameters()
            )

            async def handler(rc: ModelRequestContext) -> ModelResponse:
                return await gw.model.request(rc.messages, rc.model_settings, rc.model_request_parameters)

            task = asyncio.ensure_future(
                ModelGuard(gw.ledger, gw.model).wrap_model_request(ctx, request_context=request_context, handler=handler)
            )
        await asyncio.wait_for(reached.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return gw

    gw = gateway_db.run(go)
    assert len(gw.transport.requests) == 1
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("held", BOUND.amount, None)
    assert gateway_db.root_row(run) == {"settled": 0, "held": BOUND.amount, "model_requests": 1, "tool_calls": 0}
    assert [event["type"] for event in gateway_db.events(run)] == ["attempt.admitted"]


class _StoreWentAway:
    """A unit of work on a store that went away: entering it raises `StateUnavailable` (I12)."""

    async def __aenter__(self) -> SqlUnitOfWork:
        raise StateUnavailable(commit_unknown=False)

    async def __aexit__(self, *exc: object) -> None:
        return None  # pragma: no cover


class _SettlementDown(SqlUnitOfWorkFactory):
    """The real factory for admission, the gateway's first unit of work; the store is gone for the
    second, settlement's."""

    def __init__(self, engine: AsyncEngine) -> None:
        super().__init__(engine)
        self.units_made = 0

    def __call__(self, scope: Any) -> SqlUnitOfWork:
        self.units_made += 1
        if self.units_made == 1:
            return super().__call__(scope)
        return _StoreWentAway()  # type: ignore[return-value]


@pytest.mark.parametrize("wire", WIRES)
def test_a_failed_settlement_surfaces_and_keeps_the_hold(gateway_db: BudgetDb, wire: Wire) -> None:
    """I12 (fail closed): the provider answered, but the store is gone at settlement. The error
    surfaces, the run gets no response whose cost nobody recorded, and the hold stays: it is the
    whole bound, settled by nothing, with no `attempt.settled`. The gateway does not swallow the
    failure to hand the answer back."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        units = _SettlementDown(engine)
        gw = gateway(wire, [Text("hello")], units)
        with pytest.raises(StateUnavailable) as caught:
            await gw.agent.run("hi", deps=run_deps(run))
        return gw, units, caught.value

    gw, units, error = gateway_db.run(go)
    assert error.commit_unknown is False
    assert units.units_made == 2, "admission's unit and settlement's"
    assert len(gw.transport.requests) == 1, "the provider was asked once, and answered"
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("held", BOUND.amount, None)
    assert gateway_db.root_row(run) == {"settled": 0, "held": BOUND.amount, "model_requests": 1, "tool_calls": 0}
    assert [event["type"] for event in gateway_db.events(run)] == ["attempt.admitted"]


@pytest.mark.parametrize("wire", WIRES)
def test_the_sdk_client_does_not_retry_a_503(wire: Wire) -> None:
    """The reference hidden-transport-retries regression, at the client (gateway-budget.md section 6): with
    the SDK's default client a 503 is retried inside the client, invisible to the budget. The client
    `build_model` made does not retry: asked directly, a 503 is ONE request, raised as `ModelHTTPError`,
    and the 200 scripted after it is never asked for. The gateway's own retry, a new attempt with a
    reservation of its own, is 02.52's (tests/regression/test_acme_transport_retries_visible_as_attempts.py)."""

    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway(wire, [Error(503, "overloaded"), Text("hello")], units)
        with pytest.raises(ModelHTTPError) as caught:
            await gw.model.wrapped.request(_prompt(), None, ModelRequestParameters())
        return gw, caught.value

    gw, error = _offline(go)
    assert error.status_code == 503
    assert len(gw.transport.requests) == 1


# --------------------------------------------------------------------------------------------
# The census (design section 12.5 L1295): each request matches exactly one reservation by attempt ID.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("wire", WIRES)
def test_the_census_is_one_to_one_on_the_non_streamed_path(gateway_db: BudgetDb, wire: Wire) -> None:
    """Two requests (an output-validation retry sends the second; 02.56 makes its purpose
    `output_retry`): each carries its own attempt ID, each matches one reservation. Equal totals do not
    count: the same number of reservations with one ID made up is two mismatches."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Text("first"), Text("second")], SqlUnitOfWorkFactory(engine))
        rejected: list[str] = []

        @gw.agent.output_validator
        def once(ctx: RunContext[Any], output: str) -> str:
            if not rejected:
                rejected.append(output)
                raise ModelRetry("say that again")
            return output

        result = await gw.agent.run("hi", deps=run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    assert result.output == "second"
    assert [r["purpose"] for r in gateway_db.reservations(run)] == ["main", "output_retry"]
    attempts = [r["attempt_id"] for r in gateway_db.reservations(run)]
    assert len(gw.transport.requests) == len(attempts) == 2
    assert gw.transport.check(attempts) == []
    made_up = [attempts[0], "attempt-made-up"]
    sent = gw.transport.requests[1].attempt_ids[0]
    assert gw.transport.check(made_up) == [
        f"request 1 carries attempt {sent}, which no reservation records",
        "reservation attempt-made-up has no request",
    ]


def test_an_empty_response_reask_is_an_output_retry(gateway_db: BudgetDb) -> None:
    """02.56 review F1: a response with no parts is re-asked by the SDK with an empty request, after it spends an
    output retry (pydantic_ai 1.107.1 `_agent_graph.py` L1166-1172: `consume_output_retry`, then
    `ModelRequest(parts=[])`). That request is the SDK re-asking the model, so its attempt is `output_retry`, not
    `main`; one `FunctionModel` (no network) answers with no parts first, then with text."""
    run = gateway_db.seed_run()

    asked: list[list[ModelMessage]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        asked.append(list(messages))
        if any(isinstance(message, ModelResponse) for message in messages):
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[])

    async def go(engine: AsyncEngine) -> Any:
        model = GovernedModel(
            FunctionModel(respond, model_name="scripted"),
            role="brain", budget=make_budget(RecordingEmit()), units=SqlUnitOfWorkFactory(engine),
            bound=bound, cost=price,
        )
        agent: Agent[RunDeps, str] = Agent(model, deps_type=RunDeps, capabilities=[ModelGuard(TokenLedger(), model)])
        return await agent.run("hi", deps=run_deps(run))

    result = gateway_db.run(go)
    assert result.output == "done"
    [_, again] = asked
    assert isinstance(again[-1], ModelRequest) and again[-1].parts == []  # the SDK's empty re-ask
    assert [r["purpose"] for r in gateway_db.reservations(run)] == ["main", "output_retry"]


_RETRY = RetryPromptPart("bad arguments", tool_name="f", tool_call_id="c1")
_RETURN = ToolReturnPart("f", "ran", tool_call_id="c2")
_TAIL = "Volatile state: stage interview, briefing draft, needs: goal."
_ASKED: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("hi")])]
_NOTHING: ModelMessage = ModelResponse(parts=[])
_SAID: ModelMessage = ModelResponse(parts=[TextPart("something")])
_NEXT = ModelRequest(parts=[UserPromptPart("and another thing")])


@pytest.mark.parametrize(
    ("messages", "purpose"),
    [
        pytest.param(_ASKED, ReservationPurpose.MAIN, id="a-new-prompt"),
        pytest.param([], ReservationPurpose.MAIN, id="no-messages"),
        pytest.param([*_ASKED, _SAID, _NEXT], ReservationPurpose.MAIN, id="a-new-prompt-after-a-text-response"),
        pytest.param([*_ASKED, ModelRequest(parts=[_RETRY])], ReservationPurpose.OUTPUT_RETRY, id="a-reask"),
        pytest.param(
            [*_ASKED, ModelRequest(parts=[_RETURN, _RETRY])],
            ReservationPurpose.OUTPUT_RETRY,
            id="a-mixed-batch-reasks-about-one-call",
        ),
        pytest.param([*_ASKED, ModelRequest(parts=[_RETURN])], ReservationPurpose.MAIN, id="tool-results-only"),
        pytest.param(
            [*_ASKED, _NOTHING, ModelRequest(parts=[])], ReservationPurpose.OUTPUT_RETRY, id="empty-request-after-empty-response"
        ),
        pytest.param(
            [*_ASKED, _SAID, ModelRequest(parts=[])], ReservationPurpose.MAIN, id="empty-request-after-a-response-with-parts"
        ),
        pytest.param([ModelRequest(parts=[])], ReservationPurpose.MAIN, id="empty-request-after-nothing"),
        pytest.param([*_ASKED, _NOTHING], ReservationPurpose.MAIN, id="a-response-is-not-a-request"),
        # What the request tail hands the gateway (`with_tail`): a user part with the volatile text at the end of
        # the last request, a re-ask or not.
        pytest.param(
            with_tail([*_ASKED, ModelRequest(parts=[_RETRY])], _TAIL),
            ReservationPurpose.OUTPUT_RETRY,
            id="a-reask-under-the-tail",
        ),
        pytest.param(
            with_tail([*_ASKED, ModelRequest(parts=[_RETURN, _RETRY])], _TAIL),
            ReservationPurpose.OUTPUT_RETRY,
            id="a-mixed-batch-under-the-tail",
        ),
        pytest.param(
            with_tail([*_ASKED, _NOTHING, ModelRequest(parts=[])], _TAIL),
            ReservationPurpose.OUTPUT_RETRY,
            id="the-empty-reask-under-the-tail",
        ),
        pytest.param(
            with_tail([*_ASKED, _SAID, _NEXT], _TAIL), ReservationPurpose.MAIN, id="a-new-prompt-under-the-tail"
        ),
        pytest.param(
            with_tail([*_ASKED, _SAID, ModelRequest(parts=[])], _TAIL),
            ReservationPurpose.MAIN,
            id="the-tail-after-a-response-with-parts",
        ),
        # An empty response of an earlier run (a run the SDK ended on the text it recovered from its history, so
        # it was completed and is history now) is no re-ask for the next run's prompt: the SDK stamps each message
        # with its run's ID.
        pytest.param(
            [ModelResponse(parts=[], run_id="earlier"), ModelRequest(parts=[UserPromptPart("next")], run_id="now")],
            ReservationPurpose.MAIN,
            id="a-new-prompt-after-an-earlier-runs-empty-response",
        ),
        pytest.param(
            [ModelResponse(parts=[], run_id="now"), ModelRequest(parts=[UserPromptPart(_TAIL)], run_id="now")],
            ReservationPurpose.OUTPUT_RETRY,
            id="the-empty-reask-of-this-run",
        ),
    ],
)
def test_first_purpose_names_the_sdks_reasks(messages: list[ModelMessage], purpose: ReservationPurpose) -> None:
    """02.56 review F1 and F2, round 2, on hand-built histories: only the SDK re-asking the model is `output_retry`,
    that is a last request carrying a `RetryPromptPart` (a batch of parallel calls, some run and some re-asked,
    included), or the request that follows a response with no parts in the same run. What else the last request
    carries does not matter: the request tail adds the client's volatile text to every request as a user part, a
    re-ask or not, so a user part says nothing about a re-ask. A new prompt after a response with parts is `main`."""
    assert _first_purpose(messages) is purpose


def test_a_new_prompt_after_a_run_the_sdk_ended_on_an_empty_response_is_main() -> None:
    """The SDK ends a run on an empty response when an earlier response of the history holds text: it takes that
    text as the answer instead of re-asking (pydantic_ai 1.107.1 `_agent_graph.py` L1156-1164,
    `_recover_text_from_message_history`, which reads the earlier runs of the history too). That run completes with
    the empty response last, and it is history for the session's next run, whose first request follows it: `main`,
    not a re-ask. Three runs of a plain agent on a `FunctionModel`, the history passed on, each first request named."""
    named: list[ReservationPurpose] = []
    replies = iter([ModelResponse(parts=[TextPart("first")]), ModelResponse(parts=[]), ModelResponse(parts=[TextPart("third")])])

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        named.append(_first_purpose(messages))
        return next(replies)

    async def go() -> list[str]:
        agent: Agent[None, str] = Agent(FunctionModel(respond, model_name="scripted"))
        one = await agent.run("one")
        two = await agent.run("two", message_history=one.all_messages())
        three = await agent.run("three", message_history=two.all_messages())
        return [one.output, two.output, three.output]

    outputs = run_async(go())
    assert outputs == ["first", "first", "third"]  # the second run was ended by the SDK on the text it recovered
    assert named == [ReservationPurpose.MAIN] * 3


@pytest.mark.parametrize(
    ("sent", "reserved", "expected"),
    [
        pytest.param([("a",), ("b",)], ["a", "b"], [], id="clean"),
        pytest.param([], [], [], id="empty-is-clean"),
        # The reference hidden-retry signature: two requests on one reservation. Totals differ here, but the
        # branch is the one that names the repeat, the second request on an attempt already claimed.
        pytest.param(
            [("a",), ("a",)],
            ["a"],
            ["request 1 repeats attempt a: a second request on one reservation"],
            id="one-attempt-sent-twice",
        ),
        pytest.param([()], [], ["request 0 carries 0 attempt IDs, not one"], id="no-attempt-id"),
        pytest.param(
            [("a", "b")],
            ["a", "b"],
            [
                "request 0 carries 2 attempt IDs, not one",
                "reservation a has no request",
                "reservation b has no request",
            ],
            id="two-attempt-ids",
        ),
    ],
)
def test_the_census_names_each_mismatch(sent: list[tuple[str, ...]], reserved: list[str], expected: list[str]) -> None:
    """`attempt_mismatches` on its own (design section 12.5 L1295), one branch per case: the repeat is
    what a hidden transport retry looks like to the census, so deleting its branch must fail here."""
    assert attempt_mismatches(sent, reserved) == expected


def test_an_exhausted_census_says_so() -> None:
    """When the scripted replies run out the transport records the request and raises
    `AssertionError("census exhausted: ...")`: its message starts with the words an A1 or A6 author
    should look for."""
    transport = CensusTransport("anthropic", [])
    request = httpx.Request("POST", "https://anthropic.test/api/anthropic/v1/messages", content=b"{}")
    with pytest.raises(AssertionError, match=r"^census exhausted: "):
        run_async(transport.handle_async_request(request))
    assert len(transport.requests) == 1


@pytest.mark.parametrize("wire", WIRES)
def test_an_exhausted_census_reaches_the_run_as_a_connection_error(wire: Wire) -> None:
    """What the `CensusTransport` docstring says: the SDK client (`max_retries=0`) and pydantic_ai
    turn the transport's `AssertionError` into `ModelAPIError("Connection error.")`, with the
    `AssertionError` at the end of the `__cause__` chain."""

    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway(wire, [], units)
        with pytest.raises(ModelAPIError, match="Connection error") as caught:
            await gw.model.wrapped.request(_prompt(), None, ModelRequestParameters())
        return gw, caught.value

    gw, error = _offline(go)
    chain: list[BaseException] = [error]
    while chain[-1].__cause__ is not None:
        chain.append(chain[-1].__cause__)
    assert isinstance(chain[-1], AssertionError) and str(chain[-1]).startswith("census exhausted: ")
    assert len(gw.transport.requests) == 1


# --------------------------------------------------------------------------------------------
# Fail closed: no run, a model in `extra_body`, a forged attempt header, the store down.
# --------------------------------------------------------------------------------------------


def _prompt() -> list[Any]:
    return [ModelRequest(parts=[UserPromptPart("hi")])]


@pytest.mark.parametrize("how", ["called-directly", "no-model-guard", "deps-not-RunDeps"])
def test_a_request_with_no_run_is_refused(how: str) -> None:
    """Design section 7.2: a request must find its run (the deps runtime built) through the model
    guard's handler, or it is refused with `GovernanceBypass` and never sent: called outside a run,
    from a run with no model guard, or from a run whose deps are not `RunDeps`."""

    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway("anthropic", [Text("never sent")], units)
        with pytest.raises(GovernanceBypass, match="no governed run"):
            if how == "called-directly":
                await gw.model.request(_prompt(), None, ModelRequestParameters())
            elif how == "no-model-guard":
                await Agent(gw.model, deps_type=type(run_deps())).run("hi", deps=run_deps())
            else:
                await Agent(gw.model, capabilities=[ModelGuard(TokenLedger(), gw.model)]).run("hi")
        return gw

    gw = _offline(go)
    assert gw.transport.requests == []


def test_a_model_in_extra_body_is_refused() -> None:
    """gateway-budget.md section 5 row 02.50: `extra_body` cannot name another model; refused before
    admission, nothing sent."""

    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway("openai", [Text("never sent")], units)
        with pytest.raises(GovernanceBypass, match="extra_body"):
            await gw.agent.run("hi", deps=run_deps(), model_settings={"extra_body": {"model": "another-model"}})
        return gw

    gw = _offline(go)
    assert gw.transport.requests == []


@pytest.mark.parametrize("wrapped", ["openai:gpt-x", "test"])
def test_a_governed_model_wraps_a_model_never_a_string(wrapped: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """`WrapperModel.__init__` calls `infer_model` (pydantic_ai 1.107.1 `models/wrapper.py:79-81`), so
    `GovernedModel("openai:gpt-x")` would build a provider outside `build_model`, with the SDK's default
    retries. Only a `Model` is wrapped. A fake key is set so the unfixed constructor builds the
    provider instead of failing on a missing one: the refusal is ours, not the SDK's."""
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    with pytest.raises(GovernanceBypass, match="not a str"):
        GovernedModel(
            wrapped,  # type: ignore[arg-type]
            role="brain",
            budget=None,  # type: ignore[arg-type]
            units=None,  # type: ignore[arg-type]
            bound=lambda *_: BOUND,
            cost=price,
        )


@pytest.mark.parametrize("wire", WIRES)
def test_the_attempt_header_cannot_be_overridden(gateway_db: BudgetDb, wire: Wire) -> None:
    """The attempt ID is set last, over any `extra_headers` the run or the model brings, whatever its
    case; other headers go through. On the OpenAI wire too: `OpenAIChatModel._completions_create`
    sends `extra_headers` (pydantic_ai 1.107.1 `models/openai.py` L1001-1002, L1034)."""
    run = gateway_db.seed_run()
    forged = {"X-Agentogami-Attempt-Id": "forged", ATTEMPT_HEADER: "forged-too", "x-trace": "kept"}

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Text("hello")], SqlUnitOfWorkFactory(engine))
        await gw.agent.run("hi", deps=run_deps(run), model_settings={"extra_headers": forged})
        return gw

    gw = gateway_db.run(go)
    [request] = gw.transport.requests
    [reservation] = gateway_db.reservations(run)
    assert request.attempt_ids == (reservation["attempt_id"],)
    assert request.header("x-trace") == ("kept",)
    assert forged == {"X-Agentogami-Attempt-Id": "forged", ATTEMPT_HEADER: "forged-too", "x-trace": "kept"}


def test_state_unavailable_at_admission_sends_nothing() -> None:
    """I12: with the store unreachable, admission raises `StateUnavailable` and nothing is sent."""

    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway("anthropic", [Text("never sent")], units)
        with pytest.raises(StateUnavailable) as caught:
            await gw.agent.run("hi", deps=run_deps())
        return gw, caught.value

    gw, error = _offline(go)
    assert error.commit_unknown is False
    assert gw.transport.requests == []


# --------------------------------------------------------------------------------------------
# What would reach the provider outside admission is refused (gateway-budget.md section 5 row 02.50).
# --------------------------------------------------------------------------------------------


async def _stream(gw: Any) -> None:
    async with gw.model.request_stream(_prompt(), None, ModelRequestParameters()):
        pass  # pragma: no cover


REACHES_OUTSIDE_ADMISSION: dict[str, Callable[[Any], Any]] = {
    "count_tokens": lambda gw: gw.model.count_tokens(_prompt(), None, ModelRequestParameters()),
    "compact_messages": lambda gw: gw.model.compact_messages(
        ModelRequestContext(model=gw.model, messages=_prompt(), model_settings=None,
                            model_request_parameters=ModelRequestParameters())
    ),
    "request_stream": _stream,
    "count_tokens_before_request": lambda gw: gw.agent.run(
        "hi", deps=run_deps(), usage_limits=UsageLimits(count_tokens_before_request=True)
    ),
}


@pytest.mark.parametrize("path", list(REACHES_OUTSIDE_ADMISSION))
def test_count_tokens_compact_and_stream_refuse(path: str) -> None:
    """`count_tokens` and `compact_messages` would reach the provider outside admission, from a
    governed run too; a stream opened outside a model guard's handler finds no run and is refused,
    never sent unadmitted. A governed run's stream is admitted from 02.51 (test_streaming.py)."""

    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway("anthropic", [Text("never sent")], units)
        with pytest.raises(GovernanceBypass):
            await REACHES_OUTSIDE_ADMISSION[path](gw)
        return gw

    gw = _offline(go)
    assert gw.transport.requests == []


# --------------------------------------------------------------------------------------------
# The model guard (spec 01 App. A.2 G1, G11), ported from agentogami/testing/seams/model.py.
# --------------------------------------------------------------------------------------------


class _Refusals:
    """A `ModelGuardObserver` that keeps what the guard refused."""

    def __init__(self) -> None:
        self.models: list[tuple[str | None, str]] = []
        self.responses: list[tuple[str | None, str]] = []

    def refused_model(self, run_id: str | None, model_name: str) -> None:
        self.models.append((run_id, model_name))

    def refused_response(self, run_id: str | None, reason: str) -> None:
        self.responses.append((run_id, reason))


class _SwapBefore(AbstractCapability[Any]):
    def __init__(self, model: Any) -> None:
        self.model = model

    async def before_model_request(self, ctx: Any, request_context: Any) -> Any:
        request_context.model = self.model
        return request_context


@pytest.mark.parametrize("how", ["run(model=raw provider model)", "run(model=another GovernedModel)", "swapped before the request"])
def test_the_guard_refuses_another_model(how: str) -> None:
    """G1: the guard compares the request's model, by identity, with the `GovernedModel` compose
    built, never with `ctx.model`, which `run(model=...)` sets. The raw provider model past the
    gateway and another governed model are both refused, before admission; nothing is sent, and the
    refusal stays in the ledger for the run (G10)."""

    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway("anthropic", [Text("never sent")], units)
        other = gateway("anthropic", [Text("never sent")], units)
        refusals = _Refusals()
        swapped = other.model if "another" in how else gw.model.wrapped
        capabilities: list[Any] = [ModelGuard(gw.ledger, gw.model, observer=refusals)]
        if how.startswith("swapped"):
            capabilities.insert(0, _SwapBefore(swapped))
        agent = Agent(gw.model, deps_type=type(run_deps()), capabilities=capabilities)
        kwargs = {} if how.startswith("swapped") else {"model": swapped}
        with pytest.raises(GovernanceBypass, match="not the run's model"):
            await agent.run("hi", deps=run_deps(), **kwargs)
        return gw, other, refusals

    gw, other, refusals = _offline(go)
    assert gw.transport.requests == [] and other.transport.requests == []
    assert gw.ledger.model_guarded
    [(run_id, model_name)] = refusals.models
    assert model_name == "census-model"
    with pytest.raises(GovernanceBypass):
        gw.ledger.check(run_id)


def test_the_guard_keeps_the_models_own_response(gateway_db: BudgetDb) -> None:
    """G11: the guard keeps the response the run's model returned, with its JSON then, in the ledger
    dispatch compares with (02.70's `after_model_request`)."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [Text("hello")], SqlUnitOfWorkFactory(engine))
        result = await gw.agent.run("hi", deps=run_deps(run))
        return gw, result

    gw, result = gateway_db.run(go)
    kept = gw.ledger.take_response(result.run_id)
    response = result.all_messages()[-1]
    assert isinstance(response, ModelResponse) and kept is not None
    assert kept.value is response and kept.json


@pytest.mark.parametrize("outcome", ["returns", "raises", "is cancelled"])
def test_the_guards_run_is_reset_however_the_handler_ends(outcome: str) -> None:
    """The guard sets the run around `handler(...)` and nowhere else (`guard.py:_guarding`): once the
    handler has returned, raised or been cancelled, `guarded_run()` is None again, so a later request
    on the same task cannot borrow this run's deps. The guard is called directly, as the SDK does, in
    a task of its own, and the context is read in that task: a variable left set would not show in
    the test's own context."""
    model = TestModel()
    guard = ModelGuard(TokenLedger(), model)
    ctx = RunContext(deps=None, model=model, usage=RunUsage(), run_id="run-guard")
    request_context = ModelRequestContext(
        model=model, messages=_prompt(), model_settings=None, model_request_parameters=ModelRequestParameters()
    )
    inside: list[Any] = []
    after: list[Any] = []

    async def go() -> None:
        entered = asyncio.Event()

        async def handler(_request_context: ModelRequestContext) -> ModelResponse:
            inside.append(guarded_run())
            entered.set()
            if outcome == "raises":
                raise RuntimeError("the provider failed")
            if outcome == "is cancelled":
                await asyncio.Event().wait()
            return ModelResponse(parts=[TextPart("answer")])

        async def drive() -> ModelResponse:
            try:
                return await guard.wrap_model_request(ctx, request_context=request_context, handler=handler)
            finally:
                after.append(guarded_run())

        task = asyncio.ensure_future(drive())
        if outcome == "is cancelled":
            await asyncio.wait_for(entered.wait(), timeout=10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "raises":
            with pytest.raises(RuntimeError, match="the provider failed"):
                await task
        else:
            assert (await task).parts == [TextPart("answer")]

    run_async(go())
    assert len(inside) == 1 and inside[0] is ctx, "the handler saw the run the guard set"
    assert after == [None], "the guard reset the run on the way out"
    assert guarded_run() is None


def test_a_guard_without_a_model_refuses_an_agent_on_a_raw_provider_model() -> None:
    """A guard made without `model=` trusts the agent's own model (`ctx.agent.model`). That is safe only
    when the agent's model is the `GovernedModel` compose built: an agent on a raw provider model
    (here `TestModel` and `FunctionModel`) is refused with `GovernanceBypass`, before anything is sent
    (G1), and the refusal stays in the ledger for the run (G10)."""
    asked: list[str] = []

    def function_answer(messages: list[Any], info: AgentInfo) -> ModelResponse:
        asked.append("FunctionModel")  # pragma: no cover
        return ModelResponse(parts=[TextPart("sent")])  # pragma: no cover

    test_model = TestModel()
    raw_models: list[Model] = [test_model, FunctionModel(function_answer)]

    async def go() -> Any:
        found = []
        for raw in raw_models:
            ledger, refusals = TokenLedger(), _Refusals()
            agent = Agent(raw, capabilities=[ModelGuard(ledger, observer=refusals)])
            with pytest.raises(GovernanceBypass, match="not a GovernedModel"):
                await agent.run("hi")
            found.append((ledger, refusals))
        return found

    for ledger, refusals in run_async(go()):
        [(run_id, _model_name)] = refusals.models
        with pytest.raises(GovernanceBypass, match="not a GovernedModel"):
            ledger.check(run_id)
    assert asked == [] and test_model.last_model_request_parameters is None


def test_a_guard_without_a_model_serves_an_agent_on_a_governed_model(gateway_db: BudgetDb) -> None:
    """The control for the refusal above: the same guard, made without `model=`, takes the agent's
    own model when it is a `GovernedModel`, and the run is served."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [Text("hello")], SqlUnitOfWorkFactory(engine))
        agent = Agent(gw.model, deps_type=type(run_deps()), capabilities=[ModelGuard(gw.ledger)])
        return gw, await agent.run("hi", deps=run_deps(run))

    gw, result = gateway_db.run(go)
    assert result.output == "hello" and len(gw.transport.requests) == 1
