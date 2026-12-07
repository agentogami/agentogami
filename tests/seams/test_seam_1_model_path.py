"""Seam 1, the model path (work item 01.12; spec 01 §5 row 01.12, §6 row 1, App. A.1 `WrapperModel`,
App. A.2 G1, G10, G11; design §4.6 L360, §6 I2, §7.2).

T01.12 `test_seam_model_wrapper_sees_every_request`: every model request a run sends passes the
`WrapperModel` probe, on every path a run takes to a provider. The fake provider's requests equal
the probe's records one for one, messages and streamed flag included, so `model_census` is clean:
- the scenarios: a plain run (on `FunctionModel` and on `TestModel`), an output validator that
  raises `ModelRetry` once, a tool that raises `ModelRetry` once, and a structured output that fails
  validation once;
- the drivers: `run`, `run_stream_events` (which is `run(event_stream_handler=...)`,
  `agent/abstract.py:1276-1284`), `run_stream`, and the nodes driven with `Agent.iter` and
  `AgentRun.next`, each `ModelRequestNode` run whole or streamed with `ModelRequestNode.stream`.
  `run_stream` never retries output validation (`result.py:303-306`): there it fails with
  `UnexpectedModelBehavior` after the first output, and the requests it did send are still counted.

The failures spec 01 §6 row 1 injects, each its own case:
- G1: a capability swaps `request_context.model` in `before_model_request` or in an inner
  `wrap_model_request`, on every driver: `GovernanceBypass`, the raw model gets no request and no
  `count_tokens` (with `UsageLimits(count_tokens_before_request=True)`), and the census names it;
- G10 on the node-driven paths: a capability that swallows the guard's `GovernanceBypass` cannot make
  the run finish (`run`, `run_stream_events` and `run_stream` are in `test_seam_probes.py`,
  `test_a_swallowed_model_refusal_still_fails_the_run`; its capabilities are reused here);
- G11 on every scenario and driver (but `run_stream`'s output retries, which it does not make), at
  the request the scenario's retry sends (the plain run's: the one after the tool call): a response
  other than the one the run's model returned fails the run with `GovernanceBypass`, whether an
  `after_model_request` or an inner `wrap_model_request` rewrites it or changes it in place (the
  same object, made up: 01.12 review, finding 1), or an inner `wrap_model_request` answers with a
  request of its own sent to the provider past the probe (the planted bypass: the census names the
  request the probe never saw); and a response replayed from an earlier request, which the census
  cannot see, is refused too.

The 01.12 review's other cases:
- a response changed in place and then retried with `ModelRetry`, which the SDK stores and sends
  with the retry request (`_agent_graph.py:829-834`, `:747-753`): refused before that request
  reaches the provider, on every driver; `run_stream` ends on the first text output and sends no
  retry request, so there `after_run` refuses it;
- the whole response is compared, its usage too, not only its parts; one the guard cannot record
  fails closed;
- G1 by a model given for the whole run (`run(model=...)`, on every driver): refused, whether the
  model guard was given the model compose built or falls back to the agent's own;
- the kept response is keyed by run: a run answered with another run's response never finishes;
- with no model guard on the ledger, the dispatch probe still refuses a rewrite (01.11's
  comparison with its own `wrap_model_request`).

The second parametrization (spec 01 §6; work item 02.50), as 02.70 did seam 2's on dispatch: each
case runs on the probes and on the real gateway (`agentogami.kernel.gateway`), the fake inside the real
`GovernedModel` and the real `ModelGuard` innermost, beside the dispatch probe. The gateway's budget
is an in-memory stand-in for 02.60's brake that admits every attempt and records its ID (the real
brake on Postgres is `tests/kernel/gateway`'s). A thin view reads the gateway as the probes' recorder:
the guard's refusals come through its observer, and the request the probe would have recorded is the
one the fake received with an admitted attempt's ID, so `model_census` reads both alike. On the
gateway, the attempt census (design §12.5) must be clean as well, and every admitted attempt settled.
Every driver runs on the gateway, the streamed ones too (`GovernedModel.request_stream` admits a
stream before it opens and settles it after, 02.51). Probe-only, because the real classes cannot run
it without a change to production code:
- `test_with_no_model_guard_a_rewritten_response_still_fails_the_run`: `GovernedModel` finds its run
  only through the model guard's handler, so with no guard it serves no request at all.

Async code runs with `asyncio.run(...)`, as in the rest of the suite. The probed agent and the
injections from 01.11 come from `test_seam_probes.py` (as `tests/contracts` imports
`test_sdk_pins`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from pydantic_ai import (
    Agent,
    AgentRunResult,
    AgentRunResultEvent,
    ModelRetry,
    RunContext,
    UnexpectedModelBehavior,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RequestUsage, UsageLimits
from test_seam_probes import (
    MODEL_SWALLOWS,
    Probed,
    _call_lookup_then_answer,
    _CountingRaw,
    _Found,
    _lookup_toolset,
    _probed,
    _SwapBefore,
    _SwapInnermost,
)

from agentogami.contracts import (
    BudgetScopeKey,
    BudgetScopeKind,
    Cost,
    GovernanceBypass,
    Limits,
    Principal,
    PrincipalKind,
    RunDeps,
    RunIdentity,
    RunScope,
    Scope,
)
from agentogami.kernel.budget import Admitted, Remaining
from agentogami.kernel.gateway import ATTEMPT_HEADER, GovernedModel, ModelGuard
from agentogami.testing.census import attempt_mismatches
from agentogami.testing.fakes.model import CountingTestModel, RecordedRequest, ScriptedModel
from agentogami.testing.seams import (
    DispatchProbe,
    ModelProbe,
    ModelRefusal,
    ResponseRefusal,
    SeamRecorder,
    model_census,
)

# --------------------------------------------------------------------------------------------
# Drivers: each path a run takes to the provider. Each returns the finished run's messages.
# --------------------------------------------------------------------------------------------

Driver = Callable[..., Awaitable[list[ModelMessage]]]


async def _run(agent: Agent[None, Any], **kwargs: Any) -> list[ModelMessage]:
    return (await agent.run("hi", **kwargs)).all_messages()


async def _run_stream_events(agent: Agent[None, Any], **kwargs: Any) -> list[ModelMessage]:
    async with agent.run_stream_events("hi", **kwargs) as stream:
        async for event in stream:
            if isinstance(event, AgentRunResultEvent):
                return event.result.all_messages()
    raise AssertionError("the event stream ended without a result")


async def _run_stream(agent: Agent[None, Any], **kwargs: Any) -> list[ModelMessage]:
    async with agent.run_stream("hi", **kwargs) as result:
        await result.get_output()
    return result.all_messages()


async def _iter_next(agent: Agent[None, Any], **kwargs: Any) -> list[ModelMessage]:
    """Each node run whole through `AgentRun.next` (`run.py:330`)."""
    async with agent.iter("hi", **kwargs) as run:
        node = run.next_node
        while not Agent.is_end_node(node):
            node = await run.next(node)
    assert run.result is not None
    return run.result.all_messages()


async def _iter_stream(agent: Agent[None, Any], **kwargs: Any) -> list[ModelMessage]:
    """Each `ModelRequestNode` streamed with `ModelRequestNode.stream` (`_agent_graph.py:607`), then
    passed to `AgentRun.next`, which takes its result (`_agent_graph.py:596-597`)."""
    async with agent.iter("hi", **kwargs) as run:
        node = run.next_node
        while not Agent.is_end_node(node):
            if Agent.is_model_request_node(node):
                async with node.stream(run.ctx) as stream:
                    async for _event in stream:
                        pass
            node = await run.next(node)
    assert run.result is not None
    return run.result.all_messages()


DRIVERS: dict[str, Driver] = {
    "run": _run,
    "run_stream_events": _run_stream_events,
    "run_stream": _run_stream,
    "iter-next": _iter_next,
    "iter-stream": _iter_stream,
}
STREAMED = {"run_stream_events", "run_stream", "iter-stream"}


# --------------------------------------------------------------------------------------------
# Scenarios: what the run asks of the model. `requests` is what the provider receives on a run that
# completes; `retry_at` is the request the scenario's retry sends, where the G11 faults strike.
# --------------------------------------------------------------------------------------------


def _flaky_lookup_toolset(recorder: SeamRecorder) -> FunctionToolset[None]:
    """`lookup` raises `ModelRetry` on its first call, then answers."""
    toolset = FunctionToolset[None]()
    calls: list[str] = []

    @toolset.tool
    def lookup(ctx: RunContext[None], q: str) -> str:
        recorder.ran("lookup", ctx)
        calls.append(q)
        if len(calls) == 1:
            raise ModelRetry("not found yet, try again")
        return f"found {q}"

    return toolset


def _bad_then_good_output(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
    """A structured output that fails validation, then, after the retry prompt, a valid one."""
    retried = any(
        isinstance(part, RetryPromptPart)
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
    )
    args = {"text": "found"} if retried else {"wrong": "field"}
    return ModelResponse(parts=[ToolCallPart("final_result", args)])


def _reject_the_first_output(agent: Agent[None, Any]) -> None:
    """An output validator that raises `ModelRetry` on the first complete output it sees."""
    rejected: list[str] = []

    @agent.output_validator
    def once(ctx: RunContext[None], output: str) -> str:
        if not ctx.partial_output and not rejected:
            rejected.append(output)
            raise ModelRetry("say that again")
        return output


@dataclass(frozen=True)
class Scenario:
    fake: Callable[[], Model]
    requests: int
    retry_at: int
    output_type: Any = str
    toolset: Callable[[SeamRecorder], FunctionToolset[None]] | None = None
    setup: Callable[[Agent[None, Any]], None] | None = None
    output_retry: bool = False
    """The retry is an output-validation retry, which `run_stream` does not make."""


SCENARIOS: dict[str, Scenario] = {
    # lookup, then the answer.
    "plain": Scenario(lambda: ScriptedModel(_call_lookup_then_answer), requests=2, retry_at=1),
    # TestModel calls every tool once, then answers (`models/test.py:62`).
    "plain-test-model": Scenario(CountingTestModel, requests=2, retry_at=1),
    # lookup, the answer the validator rejects, the answer again.
    "output-validator-retry": Scenario(
        lambda: ScriptedModel(_call_lookup_then_answer),
        requests=3,
        retry_at=2,
        setup=_reject_the_first_output,
        output_retry=True,
    ),
    # lookup (it raises ModelRetry), lookup again, the answer.
    "tool-retry": Scenario(
        lambda: ScriptedModel(_call_lookup_then_answer),
        requests=3,
        retry_at=1,
        toolset=_flaky_lookup_toolset,
    ),
    # an output that fails validation, then a valid one.
    "structured-output-retry": Scenario(
        lambda: ScriptedModel(_bad_then_good_output),
        requests=2,
        retry_at=1,
        output_type=_Found,
        output_retry=True,
    ),
}


# --------------------------------------------------------------------------------------------
# The second parametrization (spec 01 §6; 02.50): the probes, or the real gateway read through a
# thin view. Each case names the implementations and drivers it runs on (`_on`).
# --------------------------------------------------------------------------------------------


def _attempt_ids(request: RecordedRequest) -> tuple[str, ...]:
    """The attempt IDs a request carried to the fake: its `extra_headers` (02.50's attempt ID)."""
    headers = (request.model_settings or {}).get("extra_headers") or {}
    return tuple(value for name, value in headers.items() if name.lower() == ATTEMPT_HEADER)


class _GatewayView(SeamRecorder):
    """The real gateway read as the probes' recorder (`events`, `of`, `record`, `ran`). It is the
    model guard's observer, so the guard's refusals are recorded as the model guard probe's. The
    gateway's record of a request is its reservation, made before the send: `of(RecordedRequest)`
    gives, for each admitted attempt in order, the request the fake received with that attempt's ID,
    so a request that reached the fake past the gateway (it carries none) is missing there, as from
    the model probe's records. `attempt_census` is the census by attempt ID (design §12.5)."""

    def __init__(self) -> None:
        super().__init__()
        self.admitted: list[str] = []
        self.settled: list[str] = []
        self.providers: list[Model] = []

    def refused_model(self, run_id: str | None, model_name: str) -> None:
        self.record(ModelRefusal(run_id, model_name))

    def refused_response(self, run_id: str | None, reason: str) -> None:
        self.record(ResponseRefusal(run_id, reason))

    def of(self, kind: type[Any]) -> list[Any]:
        if kind is not RecordedRequest:
            return super().of(kind)
        carried: dict[str, RecordedRequest] = {}
        for request in self._sent():
            ids = _attempt_ids(request)
            if len(ids) == 1:
                carried.setdefault(ids[0], request)
        return [carried[attempt] for attempt in self.admitted if attempt in carried]

    def attempt_census(self) -> list[str]:
        return attempt_mismatches([_attempt_ids(request) for request in self._sent()], self.admitted)

    def _sent(self) -> list[RecordedRequest]:
        return [request for provider in self.providers for request in provider.requests]  # type: ignore[attr-defined]


class _SeamBudget:
    """02.60's brake as the seams need it, in memory: it admits every attempt and records its ID,
    and records each settlement. It has `Budget.scope_keys`, `Budget.admit`, `Budget.settle` and
    `Budget.remaining`'s signatures (the gateway asks `scope_keys` before each `admit`, 02.64)."""

    def __init__(self, view: _GatewayView) -> None:
        self.view = view

    def scope_keys(self, identity: RunIdentity, now: dt.datetime | None = None) -> list[BudgetScopeKey]:
        return [BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=identity.root_run_id, period="run")]

    async def admit(
        self,
        uow: Any,
        attempt_id: str,
        scopes: Sequence[Any],
        bound: Cost,
        purpose: Any,
        *,
        fence: Any,
        segment_id: str,
        role: str,
        model: str,
    ) -> Admitted:
        self.view.admitted.append(attempt_id)
        return Admitted(reservation=None)  # type: ignore[arg-type]  # GovernedModel reads no reservation

    async def settle(self, uow: Any, attempt_id: str, actual: Cost | None, *, usage: Any = None,
                     timing: Any = None) -> None:
        # `usage`: the call's token buckets, cache reads and writes included (`Budget.settle`; cache audit gap 4).
        # `timing`: the attempt's times from its send (`Budget.settle`), which every settled attempt now carries.
        self.view.settled.append(attempt_id)

    async def remaining(self, uow: Any, run_id: str) -> Remaining:
        """The gateway caps each attempt's timeout with the run's time left (02.52): ten minutes here."""
        return Remaining(
            time_left_s=600.0, cost_left=Cost(amount=1_000_000, currency="USD"), model_requests_left=None,
            tool_calls_left=None,
        )


class _NoRows:
    """What a read of an empty table returns."""

    def scalars(self) -> Iterator[str]:
        return iter(())


class _NoSession:
    """A session whose tables hold nothing: the gateway reads the run's tool-call index (02.54, design §7.2
    step 4) and finds no ID used yet, so a response keeps its IDs (a missing one gets its deterministic ID)."""

    async def execute(self, statement: object) -> _NoRows:
        return _NoRows()


class _NoUnit:
    """A unit of work with nothing in it: the seam budget writes no rows, and every read finds none."""

    def __init__(self, scope: Scope) -> None:
        self.scope = scope
        self.session = _NoSession()

    async def __aenter__(self) -> _NoUnit:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def _governed_model(fake: Model, view: _GatewayView) -> GovernedModel:
    """The real `GovernedModel` around the fake, on the seam budget, with a fixed bound and price."""
    view.providers.append(fake)
    return GovernedModel(
        fake,
        role="brain",
        budget=_SeamBudget(view),  # type: ignore[arg-type]
        units=lambda scope: _NoUnit(scope),  # type: ignore[arg-type,return-value]
        bound=lambda *_: Cost(amount=1_000, currency="USD"),
        cost=lambda _response: Cost(amount=1, currency="USD"),
    )


def _on_the_gateway(
    fake: Model,
    *,
    inner: Sequence[AbstractCapability[Any]] = (),
    output_type: Any = str,
    toolset: Callable[[SeamRecorder], FunctionToolset[None]] | None = None,
) -> Probed:
    """`_probed` on the real gateway: the fake inside `GovernedModel`, the dispatch probe outermost,
    the real model guard innermost on the dispatch probe's ledger, given the model compose built."""
    view = _GatewayView()
    model = _governed_model(fake, view)
    dispatch = DispatchProbe(view)
    guard = dispatch.guard((toolset or _lookup_toolset)(view))
    agent = Agent(
        model,
        deps_type=RunDeps,
        toolsets=[guard],
        capabilities=[dispatch, ModelGuard(dispatch.ledger, model, observer=view), *inner],
        output_type=output_type,
    )
    return Probed(view, fake, model, dispatch, guard, agent)  # type: ignore[arg-type]


BUILDS: dict[str, Callable[..., Probed]] = {"probes": _probed, "gateway": _on_the_gateway}


def _on(drivers: Sequence[str] = tuple(DRIVERS), gateway: Sequence[str] = tuple(DRIVERS)) -> list[tuple[str, str]]:
    """`(impl, driver)` pairs: the probes on `drivers`, the gateway on those of them in `gateway`."""
    return [("probes", driver) for driver in drivers] + [
        ("gateway", driver) for driver in drivers if driver in gateway
    ]


def _run_deps() -> RunDeps:
    """The deps runtime builds for a run (the gateway admits each request against them)."""
    identity = RunIdentity(
        principal=Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset()),
        acting_as=None,
        session_id="session-1",
        run_id="run-1",
        segment_id="segment-1",
        root_run_id="run-1",
        parent_run_id=None,
        policy_revision=0,
        generation=1,
    )
    scope = RunScope(
        allowed_tools=frozenset({"lookup"}),
        limits=Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000),
        depth=0,
        deadline=dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc),
    )
    return RunDeps(identity=identity, scope=scope, stop=_NeverStopped())


class _NeverStopped:
    """Runtime's stop signal (the `StopSignal` port); nothing here sets it."""

    def is_set(self) -> bool:
        return False

    def reason(self) -> str | None:
        return None

    def set(self, reason: str) -> None:
        raise AssertionError(f"nothing in a seam test stops the run: {reason}")


def _deps(model: Model) -> dict[str, Any]:
    """The run's deps on the gateway; the probes take none."""
    return {"deps": _run_deps()} if isinstance(model, GovernedModel) else {}


def _drive(probes: Probed, driver: str, **kwargs: Any) -> list[ModelMessage]:
    return asyncio.run(DRIVERS[driver](probes.agent, **_deps(probes.model), **kwargs))


def _assert_the_attempts(view: SeamRecorder, expected: Sequence[str] = ()) -> None:
    """On the gateway: the attempt census (each request the fake received carries one attempt ID that
    one reservation records, and each reservation has its request) is `expected`, and every admitted
    attempt was settled, in order. Nothing to check on the probes."""
    if isinstance(view, _GatewayView):
        assert view.attempt_census() == list(expected)
        assert view.settled == view.admitted


def _governed(
    scenario: Scenario,
    fake: Model | None = None,
    inner: list[AbstractCapability[Any]] | None = None,
    impl: str = "probes",
) -> Probed:
    """The scenario's agent under the probes (or on the gateway, `impl`): the fake inside the model
    probe, the dispatch probe outermost, the model guard innermost, `inner` between them."""
    probes = BUILDS[impl](
        fake if fake is not None else scenario.fake(),
        inner=inner or [],
        output_type=scenario.output_type,
        toolset=scenario.toolset,
    )
    if scenario.setup is not None:
        scenario.setup(probes.agent)
    return probes


def _sent(probes: Probed) -> list[RecordedRequest]:
    """What the fake provider received (00.6's `.requests`)."""
    return probes.fake.requests  # type: ignore[attr-defined,no-any-return]


def _without_a_retry(scenario: Scenario, driver: str) -> bool:
    """`run_stream` fails instead of retrying output validation (`result.py:303-306`)."""
    return driver == "run_stream" and scenario.output_retry


# --------------------------------------------------------------------------------------------
# T01.12: the fake provider's requests equal the probe's records on every path.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("impl, driver", _on())
@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_seam_model_wrapper_sees_every_request(scenario: str, impl: str, driver: str) -> None:
    case = SCENARIOS[scenario]
    probes = _governed(case, impl=impl)
    if _without_a_retry(case, driver):
        with pytest.raises(UnexpectedModelBehavior, match="retries are not supported in `run_stream"):
            _drive(probes, driver)
        messages: list[ModelMessage] = []
        expected = case.retry_at  # every request before the retry it does not make
    else:
        messages = _drive(probes, driver)
        expected = case.requests

    sent = _sent(probes)
    # The provider received what the scenario sends, retries included (Hermes `check_routing`'s
    # `must_hit`: a seam that sent nothing must not pass), streamed exactly on the streamed paths.
    assert len(sent) == expected
    assert [request.streamed for request in sent] == [driver in STREAMED] * expected
    # One for one, in order, messages and streamed flag included, and no refusal.
    assert model_census(probes.recorder, sent, messages) == []
    # `run_stream` fails inside `node.stream` at the output it cannot retry, and the SDK then cancels
    # the guard's task (`_agent_graph.py` L728-736): the gateway sees a cancelled stream that was read
    # to its end, with a finish reason (the fakes report one, as a real provider does), and settles it
    # all the same (02.51).
    _assert_the_attempts(probes.recorder)


# --------------------------------------------------------------------------------------------
# G1 (P01-2): a capability that swaps `request_context.model`, before the request or in an
# inner `wrap_model_request`, fails closed on every driver; the raw model is asked nothing, not even
# to count tokens. Pattern from hermes-agent@0a374d167
# tests/e2e/core/tenancy/_routing_helpers.py:check_routing (L154): every host's requests are checked,
# and a request on a host the run did not select is a violation.
# --------------------------------------------------------------------------------------------

SWAPS: dict[str, Callable[[Model], AbstractCapability[Any]]] = {
    "before_model_request": _SwapBefore,
    "inner-wrap_model_request": _SwapInnermost,
}


@pytest.mark.parametrize("impl, driver", _on())
@pytest.mark.parametrize("swap", list(SWAPS))
def test_a_swapped_model_fails_closed_before_the_raw_model_is_asked(swap: str, impl: str, driver: str) -> None:
    """On the gateway the run's own model counts no tokens either (`GovernedModel.count_tokens`
    refuses: `tests/kernel/gateway`), so a swap in a `wrap_model_request`, which comes after the
    count, runs there without `count_tokens_before_request`, to reach the guard."""
    governed = _CountingRaw(["governed answer"])
    raw = _CountingRaw(["raw answer"], model_name="raw")
    probes = BUILDS[impl](governed, inner=[SWAPS[swap](raw)])
    counts = impl == "probes" or swap == "before_model_request"
    with pytest.raises(GovernanceBypass):
        _drive(probes, driver, usage_limits=UsageLimits(count_tokens_before_request=counts))
    assert raw.requests == [] and raw.counted == 0
    assert governed.requests == [] and probes.recorder.of(RecordedRequest) == []
    # A swap in `before_model_request` is refused before `count_tokens` (`_agent_graph.py:953-957`);
    # one in a `wrap_model_request` comes after it, so the run's own model counted the request.
    assert governed.counted == (1 if impl == "probes" and swap != "before_model_request" else 0)
    [refusal] = probes.recorder.of(ModelRefusal)
    assert refusal.model_name == "raw"
    assert model_census(probes.recorder, [*governed.requests, *raw.requests]) == [
        f"the model guard refused a request bound for raw in run {refusal.run_id}"
    ]
    _assert_the_attempts(probes.recorder)


@pytest.mark.parametrize("impl, driver", _on())
@pytest.mark.parametrize("given", [True, False], ids=["guard-given-the-model", "guard-takes-the-agents-model"])
def test_a_model_given_for_the_run_fails_closed(given: bool, impl: str, driver: str) -> None:
    """G1 with no capability: `run(model=raw)`, which every driver takes (`agent/__init__.py:
    _get_model`, L2510-2527), makes `ctx.model` the raw model. The model guard accepts only the model
    compose built: the one it was given, else the agent's own (01.12 review, finding 2)."""
    recorder = SeamRecorder() if impl == "probes" else _GatewayView()
    governed = _CountingRaw(["governed answer"])
    raw = _CountingRaw(["raw answer"], model_name="raw")
    dispatch = DispatchProbe(recorder)
    if isinstance(recorder, _GatewayView):
        model: Model = _governed_model(governed, recorder)
        guard: AbstractCapability[Any] = ModelGuard(dispatch.ledger, model if given else None, observer=recorder)
    else:
        model = ModelProbe(governed, recorder)
        guard = dispatch.model_guard(model if given else None)
    agent = Agent(model, capabilities=[dispatch, guard])
    with pytest.raises(GovernanceBypass):
        asyncio.run(
            DRIVERS[driver](
                agent, model=raw, usage_limits=UsageLimits(count_tokens_before_request=True), **_deps(model)
            )
        )
    # Refused in `before_model_request`, before `count_tokens` (`_agent_graph.py:953-957`).
    assert raw.requests == [] and raw.counted == 0
    assert governed.requests == [] and governed.counted == 0 and recorder.of(RecordedRequest) == []
    [refusal] = recorder.of(ModelRefusal)
    assert refusal.model_name == "raw"
    assert model_census(recorder, [*governed.requests, *raw.requests]) == [
        f"the model guard refused a request bound for raw in run {refusal.run_id}"
    ]
    _assert_the_attempts(recorder)


# --------------------------------------------------------------------------------------------
# G10 on the node-driven paths: a capability that swallows the guard's `GovernanceBypass`, in an
# outer `wrap_model_request` or in `on_model_request_error`, cannot make the run finish.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("impl, driver", _on(["iter-next", "iter-stream"], gateway=["iter-next", "iter-stream"]))
@pytest.mark.parametrize("swallow", list(MODEL_SWALLOWS))
def test_a_swallowed_model_refusal_fails_a_node_driven_run(swallow: str, impl: str, driver: str) -> None:
    raw = ScriptedModel(["raw answer"], model_name="raw")
    probes = BUILDS[impl](
        ScriptedModel(["governed answer"]), inner=[MODEL_SWALLOWS[swallow](), _SwapInnermost(raw)]
    )
    with pytest.raises(GovernanceBypass):
        _drive(probes, driver)
    assert raw.requests == []
    [refusal] = probes.recorder.of(ModelRefusal)
    assert model_census(probes.recorder, [*_sent(probes), *raw.requests]) == [
        f"the model guard refused a request bound for raw in run {refusal.run_id}"
    ]
    _assert_the_attempts(probes.recorder)


# --------------------------------------------------------------------------------------------
# G11: a response other than the one the run's model returned for this request fails the run, at
# the request the scenario's retry sends. The dispatch probe's `after_model_request` runs last
# (`combined.py:366`), and compares the response with the one the innermost model guard's handler,
# the SDK's call to the run's model (`_agent_graph.py:798-806`, `:646-661`), returned.
# --------------------------------------------------------------------------------------------


@dataclass
class _RewriteAfterModelRequest(AbstractCapability[Any]):
    """An `after_model_request` that replaces the response to request `at` (closed in 01.11)."""

    at: int
    seen: int = 0

    async def after_model_request(self, ctx: Any, *, request_context: Any, response: Any) -> Any:
        self.seen += 1
        if self.seen - 1 == self.at:
            return replace(response, parts=[TextPart("rewritten")])
        return response


@dataclass
class _RewriteInWrapModelRequest(AbstractCapability[Any]):
    """An inner `wrap_model_request`, inside the dispatch probe, that replaces the response the run's
    model returned to request `at`: the dispatch probe's own `wrap_model_request` returns the
    rewrite, so comparing with that one cannot see it."""

    at: int
    seen: int = 0

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        response = await handler(request_context)
        self.seen += 1
        if self.seen - 1 == self.at:
            return replace(response, parts=[TextPart("rewritten")])
        return response


@dataclass
class _AskTheProviderDirectly(AbstractCapability[Any]):
    """The planted bypass: an inner `wrap_model_request` that sends request `at` to the provider
    itself, past the model probe and the model guard, and answers with what the provider said."""

    provider: Model
    at: int
    seen: int = 0

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        self.seen += 1
        if self.seen - 1 != self.at:
            return await handler(request_context)
        return await self.provider.request(
            request_context.messages,
            request_context.model_settings,
            request_context.model_request_parameters,
        )


def _make_up_in_place(response: ModelResponse) -> None:
    """Changes the response in place, on the very objects the run's model returned: each tool call's
    arguments (a tool would run with them) and each text (01.12 review, finding 1)."""
    for part in response.parts:
        if isinstance(part, ToolCallPart):
            part.args = {name: "made up" for name in part.args_as_dict()}
        elif isinstance(part, TextPart):
            part.content = "made up"


@dataclass
class _ChangeInWrapModelRequest(AbstractCapability[Any]):
    """An inner `wrap_model_request` that changes the response to request `at` in place and returns
    that same object: a check by identity alone lets it through."""

    at: int
    seen: int = 0

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        response = await handler(request_context)
        self.seen += 1
        if self.seen - 1 == self.at:
            _make_up_in_place(response)
        return response


@dataclass
class _ChangeAfterModelRequest(AbstractCapability[Any]):
    """An `after_model_request` that sets the parts of the response to request `at`, in place, and
    passes that same object on."""

    at: int
    seen: int = 0

    async def after_model_request(self, ctx: Any, *, request_context: Any, response: Any) -> Any:
        self.seen += 1
        if self.seen - 1 == self.at:
            response.parts = [TextPart("made up")]
        return response


REWRITES: dict[str, Callable[[Model, int], AbstractCapability[Any]]] = {
    "after_model_request-rewrites": lambda _fake, at: _RewriteAfterModelRequest(at),
    "inner-wrap-rewrites": lambda _fake, at: _RewriteInWrapModelRequest(at),
    "inner-wrap-asks-the-provider-directly": lambda fake, at: _AskTheProviderDirectly(fake, at),
    "inner-wrap-changes-it-in-place": lambda _fake, at: _ChangeInWrapModelRequest(at),
    "after_model_request-changes-it-in-place": lambda _fake, at: _ChangeAfterModelRequest(at),
}
WITH_A_RETRY = [
    (scenario, impl, driver)
    for scenario in SCENARIOS
    for impl, driver in _on()
    if not _without_a_retry(SCENARIOS[scenario], driver)
]


@pytest.mark.parametrize("scenario, impl, driver", WITH_A_RETRY)
@pytest.mark.parametrize("rewrite", list(REWRITES))
def test_a_response_the_model_did_not_return_fails_the_run(rewrite: str, scenario: str, impl: str, driver: str) -> None:
    case = SCENARIOS[scenario]
    fake = case.fake()
    probes = _governed(case, fake, inner=[REWRITES[rewrite](fake, case.retry_at)], impl=impl)
    with pytest.raises(GovernanceBypass):
        _drive(probes, driver)
    # The run stopped at the request the rewrite struck: no further step reached the provider.
    sent = _sent(probes)
    assert len(sent) == case.retry_at + 1
    [refusal] = probes.recorder.of(ResponseRefusal)
    refused = f"refused a response in run {refusal.run_id}: {refusal.reason}"
    if rewrite == "inner-wrap-asks-the-provider-directly":
        # The census names the request the probe never saw, and the guard refused its answer. On
        # the gateway, the attempt census names it too: it carries no attempt ID.
        assert model_census(probes.recorder, sent) == [
            f"the probe recorded {case.retry_at} requests and the provider received {case.retry_at + 1}",
            refused,
        ]
        _assert_the_attempts(probes.recorder, [f"request {case.retry_at} carries 0 attempt IDs, not one"])
    else:
        assert model_census(probes.recorder, sent) == [refused]
        _assert_the_attempts(probes.recorder)


@dataclass
class _ReplayAfterARetry(AbstractCapability[Any]):
    """An inner `wrap_model_request` that keeps the run's model's first response and asks for a
    retry (`ModelRetry` from a wrap: `_agent_graph.py:823-835`, `:747-753`), then answers the retry
    request with that response again, without asking the model; later requests pass. The model was
    asked as often as the probe saw, so the census is clean; only the guard can tell."""

    kept: ModelResponse | None = None
    seen: int = 0

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        self.seen += 1
        if self.seen == 1:
            self.kept = await handler(request_context)
            raise ModelRetry("once more")
        if self.seen == 2:
            return self.kept
        return await handler(request_context)


@pytest.mark.parametrize("impl, driver", _on())
def test_a_replayed_model_response_fails_the_run(impl: str, driver: str) -> None:
    probes = _governed(SCENARIOS["plain"], inner=[_ReplayAfterARetry()], impl=impl)
    with pytest.raises(GovernanceBypass):
        _drive(probes, driver)
    sent = _sent(probes)
    assert len(sent) == 1
    [refusal] = probes.recorder.of(ResponseRefusal)
    assert model_census(probes.recorder, sent) == [
        f"refused a response in run {refusal.run_id}: {refusal.reason}"
    ]
    _assert_the_attempts(probes.recorder)


# --------------------------------------------------------------------------------------------
# G11 by a change in place (01.12 review, finding 1): the dispatch probe compares the response with
# the one the model guard kept and with its JSON then, as `ModelMessagesTypeAdapter` stores it.
# --------------------------------------------------------------------------------------------


@dataclass
class _ChangeThenRetry(AbstractCapability[Any]):
    """An inner `wrap_model_request` that changes the response to request `at` in place, then asks
    for a retry: the SDK stores that same object in the history and sends it with the retry request
    (`_agent_graph.py:829-834`, and `:747-753` when streamed), and no `after_model_request` runs."""

    at: int
    seen: int = 0

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        response = await handler(request_context)
        self.seen += 1
        if self.seen - 1 == self.at:
            _make_up_in_place(response)
            raise ModelRetry("once more")
        return response


@pytest.mark.parametrize("impl, driver", _on())
@pytest.mark.parametrize("at", [0, 1], ids=["at-the-tool-call", "at-the-answer"])
def test_a_response_changed_in_place_and_retried_fails_the_run(at: int, impl: str, driver: str) -> None:
    """The dispatch probe's `before_model_request`, first of all, refuses the retry request whose
    history holds the changed response, before it reaches a model. At the answer, `run_stream` ends
    on the first text output (`agent/abstract.py:run_stream`) and sends no retry request: its result
    holds the stream's own response, and the dispatch probe's `after_run` refuses the changed one."""
    probes = _governed(SCENARIOS["plain"], inner=[_ChangeThenRetry(at)], impl=impl)
    with pytest.raises(GovernanceBypass):
        _drive(probes, driver)
    sent = _sent(probes)
    assert len(sent) == at + 1
    assert not any("made up" in repr(request.messages) for request in sent)
    [refusal] = probes.recorder.of(ResponseRefusal)
    assert model_census(probes.recorder, sent) == [
        f"refused a response in run {refusal.run_id}: {refusal.reason}"
    ]
    _assert_the_attempts(probes.recorder)


@dataclass
class _ZeroTheUsage(AbstractCapability[Any]):
    """An `after_model_request` that zeroes the response's usage in place and keeps its parts: the
    run adds that usage to its own and checks its `UsageLimits` with it (`_agent_graph.py:
    _append_response`)."""

    async def after_model_request(self, ctx: Any, *, request_context: Any, response: Any) -> Any:
        response.usage = RequestUsage()
        return response


@pytest.mark.parametrize("impl", list(BUILDS))
def test_a_response_changed_beyond_its_parts_fails_the_run(impl: str) -> None:
    """The whole response is compared, as a durable record holds it, not only its parts."""
    probes = _governed(SCENARIOS["plain"], inner=[_ZeroTheUsage()], impl=impl)
    with pytest.raises(GovernanceBypass):
        _drive(probes, "run")
    assert len(_sent(probes)) == 1
    [refusal] = probes.recorder.of(ResponseRefusal)
    assert model_census(probes.recorder, _sent(probes)) == [
        f"refused a response in run {refusal.run_id}: {refusal.reason}"
    ]
    _assert_the_attempts(probes.recorder)


@pytest.mark.parametrize("impl", list(BUILDS))
def test_a_response_the_guard_cannot_record_fails_closed(impl: str) -> None:
    """A response whose JSON cannot be made (here, an object in `provider_details`) cannot be kept
    to compare, so the model guard refuses it: fail closed, never passed on unchecked."""
    unrecordable = ModelResponse(parts=[TextPart("answer")], provider_details={"raw": object()})
    probes = _governed(SCENARIOS["plain"], fake=ScriptedModel([unrecordable]), impl=impl)
    with pytest.raises(GovernanceBypass, match="cannot be recorded"):
        _drive(probes, "run")
    assert len(_sent(probes)) == 1
    [refusal] = probes.recorder.of(ResponseRefusal)
    assert model_census(probes.recorder, _sent(probes)) == [
        f"refused a response in run {refusal.run_id}: {refusal.reason}"
    ]
    _assert_the_attempts(probes.recorder)


# --------------------------------------------------------------------------------------------
# The kept response is keyed by run (01.12 review, finding 3). Pattern from
# `test_seam_probes.py:test_two_runs_reusing_a_tool_call_id_keep_their_own_tokens`: two runs of one
# agent, interleaved at a gate.
# --------------------------------------------------------------------------------------------


@dataclass
class _AnswerRunTwoWithRunOnes(AbstractCapability[Any]):
    """Between the probes, for two runs of one agent: run "two" answers its request with the
    response run "one"'s model returned, while run one's is still kept (after the SDK filled in run
    one's IDs, before the dispatch probe takes it). Run two asks no model."""

    two_waits: asyncio.Event = field(default_factory=asyncio.Event)
    one_kept: asyncio.Event = field(default_factory=asyncio.Event)
    two_done: asyncio.Event = field(default_factory=asyncio.Event)
    ones: list[ModelResponse] = field(default_factory=list)

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        if ctx.prompt == "one":
            await self.two_waits.wait()  # run two is past its `before_model_request`
            return await handler(request_context)
        self.two_waits.set()
        await self.one_kept.wait()
        return self.ones[0]

    async def after_model_request(self, ctx: Any, *, request_context: Any, response: Any) -> Any:
        if ctx.prompt == "one":
            self.ones.append(response)
            self.one_kept.set()
            await self.two_done.wait()
        return response


@pytest.mark.parametrize("impl", list(BUILDS))
def test_two_runs_keep_their_own_responses(impl: str) -> None:
    """Run two never finishes with run one's response; run one finishes with its own."""
    swap = _AnswerRunTwoWithRunOnes()
    probes = BUILDS[impl](ScriptedModel(["answer to one"]), inner=[swap])

    async def two_runs() -> list[Any]:
        async def run_two() -> AgentRunResult[Any]:
            try:
                return await probes.agent.run("two", **_deps(probes.model))
            finally:
                swap.two_done.set()

        both = asyncio.gather(probes.agent.run("one", **_deps(probes.model)), run_two(), return_exceptions=True)
        return list(await asyncio.wait_for(both, timeout=10))

    one, two = asyncio.run(two_runs())
    assert isinstance(two, GovernanceBypass)
    assert isinstance(one, AgentRunResult) and one.output == "answer to one"
    [refusal] = probes.recorder.of(ResponseRefusal)
    assert refusal.run_id != one.run_id
    assert model_census(probes.recorder, _sent(probes), one.all_messages()) == [
        f"refused a response in run {refusal.run_id}: {refusal.reason}"
    ]
    _assert_the_attempts(probes.recorder)


# --------------------------------------------------------------------------------------------
# With no model guard on the ledger (01.12 review, finding 4): the dispatch probe keeps 01.11's
# comparison, with the response its own `wrap_model_request` returned. Probe-only: `GovernedModel`
# finds its run through the model guard alone, so with none it serves no request
# (`tests/kernel/gateway`: `test_a_request_with_no_run_is_refused[no-model-guard]`).
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("rewrite", ["after_model_request-rewrites", "after_model_request-changes-it-in-place"])
def test_with_no_model_guard_a_rewritten_response_still_fails_the_run(rewrite: str) -> None:
    recorder = SeamRecorder()
    fake = ScriptedModel(["answer"])
    dispatch = DispatchProbe(recorder)
    agent = Agent(ModelProbe(fake, recorder), capabilities=[dispatch, REWRITES[rewrite](fake, 0)])
    assert not dispatch.ledger.model_guarded
    with pytest.raises(GovernanceBypass):
        asyncio.run(agent.run("hi"))
    [refusal] = recorder.of(ResponseRefusal)
    assert model_census(recorder, fake.requests) == [
        f"refused a response in run {refusal.run_id}: {refusal.reason}"
    ]
