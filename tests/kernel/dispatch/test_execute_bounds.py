"""T02.74: a read's bound, the stop signal and paid reads (work item 02.74; spec 02 dispatch-policy §5
row 02.74, §6 T02.74; design §7.3 steps 5–6 and the READ column, §7.1 L574–577, §9.4 L958).

- `test_read_timeout_is_failed_read`: a READ that runs past its `ToolSpec.timeout_s` is cancelled; the
  call is a failed read (`{"error": "TimeoutError: ..."}`, `NO_EFFECT_FAILURE`) and the run goes on to
  its next model request.
- `test_a_read_that_ignores_its_cancel_is_abandoned`: on expiry the handler's task is cancelled and
  abandoned, never awaited (Hermes `run_bounded_async`): a handler that ignores its cancel for a while
  does not hold the call, and one whose cleanup raises leaves no "never retrieved" error behind.
- `test_stop_signal_refuses_new_calls`: with the run's stop signal set, every new call gets the stop
  result (Hermes's skipped-call text) before the registry, policy or a token; a call already running
  when the signal is set finishes.
- `test_a_paid_read_with_no_budget_is_denied`: a capability built without a budget cannot run a paid
  read: the call is denied, no token, the body does not run.
- Postgres, on the real brake (02.60–02.63) with a clock stopped at `NOW`:
  - `test_read_bounded_by_time_left` (a free and a paid read): `timeout_s` 30 and 0.2 s left in the
    run: a failed read at 0.2 s, and a paid one is admitted and settled all the same;
  - `test_no_time_left_starts_nothing`: nothing left: the handler does not start and the stop signal
    is set, `deadline` or `active_time`;
  - `test_a_paid_read_with_no_time_left_is_never_admitted`: dispatch's own check, with a budget whose
    `remaining` says nothing is left and whose `admit` would admit;
  - `test_paid_read_admitted_and_settled`: a paid read is admitted (purpose `tool`, held at
    `per_call`) before it runs and settled after, each in its own unit; a refused admission runs
    nothing and sets the stop signal;
  - `test_a_paid_read_that_fails_is_still_settled`, `test_a_failed_settle_keeps_the_hold`;
  - `test_a_paid_read_whose_body_asks_for_a_retry_is_settled` and
    `test_a_paid_read_keeps_its_hold_when_its_body_may_not_have_run`: which errors settle a paid read
    (`_execute`'s rule);
  - `test_a_stop_set_while_a_read_is_admitted_skips_it`: the stop is checked again after admission,
    and a paid read's fresh hold settles at 0;
  - `test_a_cancelled_run_cancels_the_read_and_propagates`.

Offline: 00.6's scripted model. The Postgres tests use the budget tests' harness
(`tests/kernel/budget/budget_harness.py`): a schema migrated to head, a seeded run with its root-run
budget row, the test fence and the recording emit.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, AgentRunResult, ModelRetry, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

_BUDGET_TESTS = str(Path(__file__).resolve().parents[1] / "budget")
if _BUDGET_TESTS not in sys.path:
    sys.path.insert(0, _BUDGET_TESTS)

from budget_harness import (  # noqa: E402
    CURRENCY,
    NOW,
    BudgetDb,
    RecordingEmit,
    SeededRun,
    make_budget,
    migrated_budget_db,
)

import agentogami.kernel.dispatch.capability as capability  # noqa: E402
from agentogami.contracts import (  # noqa: E402
    ApprovalNever,
    AuthorizedAction,
    EffectClass,
    GovernanceBypass,
    GuardViolation,
    Limits,
    OutcomeKind,
    Principal,
    RunDeps,
    RunIdentity,
    RunScope,
    StateUnavailable,
    ToolCost,
    ToolSpec,
)
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry, authorized_action  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census import Minted, Ran, ToolCensus  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402
from agentogami.testing.fakes.model import ScriptedModel  # noqa: E402

DEADLINE = datetime(2030, 1, 1, tzinfo=NOW.tzinfo)
PER_CALL = 1_500


# --------------------------------------------------------------------------------------------
# The run's deps, a READ tool and the agent compose builds (02.90): the kernel capability first, its
# guard on the toolset.
# --------------------------------------------------------------------------------------------


class _Stop:
    """A `StopSignal`, as runtime will place it in the run's deps (02.32)."""

    def __init__(self) -> None:
        self._reason: str | None = None

    def is_set(self) -> bool:
        return self._reason is not None

    def reason(self) -> str | None:
        return self._reason

    def set(self, reason: str) -> None:
        self._reason = reason


def _scope(*tools: str, deadline: datetime = DEADLINE) -> RunScope:
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000)
    return RunScope(allowed_tools=set(tools or ("lookup",)), limits=limits, depth=0, deadline=deadline)


def _deps(*tools: str) -> RunDeps:
    """A run no database knows: for the tests with no budget."""
    principal = Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes={"crm.read"})
    identity = RunIdentity(
        principal=principal, acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=7,
    )
    return RunDeps(identity=identity, scope=_scope(*tools), stop=_Stop())


def _seeded_deps(run: SeededRun, *tools: str, deadline: datetime = DEADLINE) -> RunDeps:
    """The deps runtime builds for the seeded run: its identity, with the scope its tools need."""
    identity = run.identity
    principal = identity.principal.model_copy(update={"scopes": frozenset({"crm.read"})})
    return RunDeps(
        identity=identity.model_copy(update={"principal": principal}), scope=_scope(*tools, deadline=deadline),
        stop=_Stop(),
    )


class _Query(BaseModel):
    q: str


def _spec(name: str = "lookup", **changes: Any) -> ToolSpec:
    fields: dict[str, Any] = dict(
        name=name, version="1", input_model=_Query, effect=EffectClass.READ, scopes=["crm.read"], approval=ApprovalNever()
    )
    return ToolSpec(**{**fields, **changes})


Body = Callable[[str], Awaitable[Any]]


@dataclass
class Bounded:
    census: ToolCensus
    kernel: KernelToolCapability
    fake: ScriptedModel
    agent: Agent[Any, Any]

    def run(self, deps: RunDeps) -> AgentRunResult[Any]:
        return asyncio.run(asyncio.wait_for(self.agent.run("hi", deps=deps), timeout=10))


def _build(
    script: Sequence[Any],
    bodies: Mapping[str, Body],
    specs: Sequence[ToolSpec] = (),
    inner: Sequence[AbstractCapability[Any]] = (),
    **keywords: Any,
) -> Bounded:
    """One tool per entry of `bodies`, `name(q: str)`, each reporting its run to the census; a spec
    registered for each spec of `specs` (`lookup` by default). A tool with no spec is in the toolset
    and not in the registry. `inner` are capabilities inside the kernel's; `keywords` are the kernel's."""
    census = ToolCensus()
    registry = ToolRegistry()
    kernel = KernelToolCapability(registry, observer=census, **keywords)

    def tool(name: str, body: Body) -> Tool[Any]:
        async def run(ctx: RunContext[Any], q: str) -> Any:
            census.ran(name, ctx)
            return await body(q)

        return Tool(run, name=name, max_retries=1)

    tools = {name: tool(name, body) for name, body in bodies.items()}
    for spec in specs or (_spec(),):
        registry.register(spec, tools[spec.name].function)
    fake = ScriptedModel(list(script))
    agent = Agent(fake, toolsets=[kernel.guard(FunctionToolset(list(tools.values())))],
                  capabilities=[kernel, *inner], end_strategy="early")
    return Bounded(census, kernel, fake, agent)


def _call(name: str = "lookup", q: str = "x", call_id: str = "call-1") -> ToolCallPart:
    return ToolCallPart(name, {"q": q}, tool_call_id=call_id)


def _respond(*calls: ToolCallPart) -> ModelResponse:
    return ModelResponse(parts=list(calls or (_call(),)))


def _returns(messages: Sequence[ModelMessage]) -> dict[str, Any]:
    return {
        part.tool_call_id: part.content
        for m in messages if isinstance(m, ModelRequest) for part in m.parts if isinstance(part, ToolReturnPart)
    }


def _stopped(name: str, reason: str) -> str:
    """The stop result (Hermes `_append_skipped_tool_results`' text, with the stop's reason)."""
    return json.dumps(
        {"error": f"Tool execution cancelled — {name} was skipped: the run stopped ({reason})"}, ensure_ascii=False
    )


def _timed_out(name: str, bound: str) -> dict[str, str]:
    return {"error": f"TimeoutError: {name} exceeded its time limit of {bound}s and was cancelled"}


async def _found(q: str) -> str:
    return f"found {q}"


# --------------------------------------------------------------------------------------------
# The bound, with no budget: `ToolSpec.timeout_s` alone.
# --------------------------------------------------------------------------------------------


def test_read_timeout_is_failed_read() -> None:
    """§7.3 READ column: "a timeout is simply a failed read". The handler's task is cancelled at
    `timeout_s`; the call's result is the failed read's error, its audit `NO_EFFECT_FAILURE`, and the
    run goes on: the model is asked again and answers. Nothing stops the run."""
    cancelled: list[str] = []

    async def slow(q: str) -> str:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(q)
            raise
        return "late"  # pragma: no cover

    deps = _deps()
    bounded = _build([_respond(), "done"], {"lookup": slow}, [_spec(timeout_s=0.05)])
    began = time.perf_counter()
    result = bounded.run(deps)
    took = time.perf_counter() - began

    assert result.output == "done" and len(bounded.fake.requests) == 2, "the next model request was made"
    assert {k: json.loads(v) for k, v in _returns(result.all_messages()).items()} == {
        "call-1": _timed_out("lookup", "0.05")
    }
    assert cancelled == ["x"], "the handler's task was cancelled"
    assert took < 2.0
    [audit] = deps.tally.drain_audits()
    assert (audit.tool_call_id, audit.outcome) == ("call-1", OutcomeKind.NO_EFFECT_FAILURE)
    assert not deps.stop.is_set() and deps.tally.denials == 0
    assert [ran.tool_name for ran in bounded.census.of(Ran)] == ["lookup"]
    assert bounded.census.check(result.all_messages()) == []


def test_a_read_that_ignores_its_cancel_is_abandoned(caplog: pytest.LogCaptureFixture) -> None:
    """Hermes `agent/deadline.py:run_bounded_async` (L229–295): on expiry the task is cancelled and
    abandoned, never awaited ("cancellation-shielded scopes are exactly the paths that wedge"). A
    handler that swallows its cancel and goes on for a second does not hold the call: the call ends at
    its bound. A handler whose cleanup raises after the cancel has its error retrieved by the
    abandoned task's done-callback, so asyncio logs no "exception was never retrieved"."""
    swallowed: list[str] = []

    async def stubborn(q: str) -> str:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            swallowed.append(q)
            await asyncio.sleep(1.0)  # ignores the cancel for a while
        return "late"

    bounded = _build([_respond(), "done"], {"lookup": stubborn}, [_spec(timeout_s=0.05)])
    began = time.perf_counter()
    result = bounded.run(_deps())
    took = time.perf_counter() - began
    assert swallowed == ["x"]
    assert took < 0.8, f"the call waited for a handler that ignored its cancel ({took:.2f}s)"
    assert json.loads(_returns(result.all_messages())["call-1"]) == _timed_out("lookup", "0.05")

    async def raises_on_cancel(q: str) -> str:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise RuntimeError("the cleanup failed") from None
        return "late"  # pragma: no cover

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        bounded = _build([_respond(), "done"], {"lookup": raises_on_cancel}, [_spec(timeout_s=0.05)])
        assert bounded.run(_deps()).output == "done"
        gc.collect()
    assert not [r for r in caplog.records if "never retrieved" in r.getMessage()]


def test_a_paid_read_with_no_budget_is_denied() -> None:
    """A capability built without `budget` and `units` has nothing to admit a paid read with: a free
    read still runs, bounded by its `timeout_s`, but a paid one is denied with dispatch's fixed
    sentence, before a token is minted, and its body does not run."""
    ran: list[str] = []

    async def body(q: str) -> str:
        ran.append(q)
        return f"found {q}"

    deps = _deps()
    bounded = _build([_respond(), "done"], {"lookup": body}, [_paid()])
    result = bounded.run(deps)
    assert result.output == "done"
    assert json.loads(_returns(result.all_messages())["call-1"]) == {"error": "This tool cannot run in this assistant."}
    assert ran == [] and bounded.census.of(Minted) == [] and bounded.census.of(Ran) == []
    assert deps.tally.drain_audits() == () and not deps.stop.is_set()
    assert bounded.census.check(result.all_messages()) == []


# --------------------------------------------------------------------------------------------
# The stop signal.
# --------------------------------------------------------------------------------------------


def test_stop_signal_refuses_new_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """§7.1 L574–577: once the stop signal is set, dispatch refuses every new call and returns the
    reason as its result. The check comes before the registry: a tool with no spec gets the stop
    result too, not the unknown-tool denial. No policy call, no denial count, no token, no audit.
    A call already running when the signal is set finishes with its own result."""
    asked: list[str] = []
    evaluate = capability._evaluate

    def spy(*args: Any, **kwargs: Any) -> Any:
        asked.append(kwargs["tool"].name)
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(capability, "_evaluate", spy)
    ran: list[str] = []

    async def body(q: str) -> str:
        ran.append(q)
        return f"found {q}"

    # The signal set before a batch: every call of the batch gets the stop result.
    deps = _deps("lookup", "unlisted")
    deps.stop.set("deadline")
    bounded = _build(
        [_respond(_call(call_id="call-1"), _call("unlisted", call_id="call-2")), "done"],
        {"lookup": body, "unlisted": body},
    )
    result = bounded.run(deps)
    assert result.output == "done"
    assert _returns(result.all_messages()) == {
        "call-1": _stopped("lookup", "deadline"),
        "call-2": _stopped("unlisted", "deadline"),
    }
    assert ran == [] and asked == []
    assert bounded.census.of(Minted) == [] and bounded.census.of(Ran) == []
    assert deps.tally.denials == 0 and deps.tally.drain_audits() == ()
    assert bounded.census.check(result.all_messages()) == []

    # The signal set while a call runs: that call finishes; the next is refused.
    deps = _deps()

    async def stops_the_run(q: str) -> str:
        deps.stop.set("budget")
        await asyncio.sleep(0)
        return f"found {q}"

    bounded = _build([_respond(_call(call_id="call-1")), _respond(_call(q="y", call_id="call-2")), "done"],
                     {"lookup": stops_the_run})
    result = bounded.run(deps)
    assert _returns(result.all_messages()) == {"call-1": "found x", "call-2": _stopped("lookup", "budget")}
    assert [m.tool_call_id for m in bounded.census.of(Minted)] == ["call-1"]
    assert [a.outcome for a in deps.tally.drain_audits()] == [OutcomeKind.SUCCESS]
    assert asked == ["lookup"] and deps.tally.denials == 0


# --------------------------------------------------------------------------------------------
# Postgres: the time left and paid reads, on the real brake.
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def bounds_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this module, migrated to head. Tests share it by using new runs."""
    yield from migrated_budget_db(pg_schema)


class _StoreWentAway:
    """A unit of work on a store that went away: entering it raises `StateUnavailable` (I12)."""

    async def __aenter__(self) -> SqlUnitOfWork:
        raise StateUnavailable(commit_unknown=False)

    async def __aexit__(self, *exc: object) -> None:
        return None  # pragma: no cover


class _Units(SqlUnitOfWorkFactory):
    """State's factory, counting the units of work it makes (`units_made`). From unit `down_from` on,
    the store is gone; unit `gated` waits at its entry until `gate` is set, after setting `reached`,
    and sets `left` once it has committed."""

    def __init__(self, engine: AsyncEngine, *, down_from: int | None = None, gated: int | None = None) -> None:
        super().__init__(engine)
        self.units_made = 0
        self.down_from = down_from
        self.gated = gated
        self.reached = asyncio.Event()
        self.gate = asyncio.Event()
        self.left = asyncio.Event()

    def __call__(self, scope: Any) -> SqlUnitOfWork:
        self.units_made += 1
        if self.down_from is not None and self.units_made >= self.down_from:
            return _StoreWentAway()  # type: ignore[return-value]
        unit = super().__call__(scope)
        return _Gated(unit, self) if self.units_made == self.gated else unit  # type: ignore[return-value]


class _Gated:
    def __init__(self, unit: SqlUnitOfWork, units: _Units) -> None:
        self._unit = unit
        self._units = units

    async def __aenter__(self) -> SqlUnitOfWork:
        self._units.reached.set()
        await self._units.gate.wait()
        return await self._unit.__aenter__()

    async def __aexit__(self, *exc: Any) -> Any:
        try:
            return await self._unit.__aexit__(*exc)
        finally:
            self._units.left.set()


def _paid(name: str = "lookup", **changes: Any) -> ToolSpec:
    return _spec(name, cost=ToolCost(per_call=PER_CALL), **changes)


class _ProbeBudget:
    """The real brake behind dispatch's `BudgetPort`, with what a test scripts: `time_left_s` replaces
    the time `remaining` reports (a brake whose answers disagree with dispatch's own check), and
    `on_remaining` and `on_admit` run at the end of that call (what a parallel call does while this
    one is admitted, such as setting the run's stop signal). `admits` counts the admissions asked."""

    def __init__(
        self,
        real: Any,
        *,
        time_left_s: float | None = None,
        on_remaining: Callable[[], None] | None = None,
        on_admit: Callable[[], None] | None = None,
    ) -> None:
        self._real = real
        self._time_left_s = time_left_s
        self._on_remaining = on_remaining
        self._on_admit = on_admit
        self.admits = 0

    def scope_keys(self, identity: Any) -> Any:
        return self._real.scope_keys(identity)

    async def remaining(self, uow: Any, run_id: str) -> Any:
        left = await self._real.remaining(uow, run_id)
        if self._time_left_s is not None:
            left = replace(left, time_left_s=self._time_left_s)
        if self._on_remaining is not None:
            self._on_remaining()
        return left

    async def admit(self, uow: Any, *args: Any, **kwargs: Any) -> Any:
        self.admits += 1
        decision = await self._real.admit(uow, *args, **kwargs)
        if self._on_admit is not None:
            self._on_admit()
        return decision

    async def settle(self, uow: Any, attempt_id: str, actual: Any) -> Any:
        return await self._real.settle(uow, attempt_id, actual)


def _on_the_brake(
    units: SqlUnitOfWorkFactory, recorder: RecordingEmit | None = None, **probe: Any
) -> dict[str, Any]:
    """The capability's keywords: the real brake, with its clock stopped at `NOW`, and the units. With
    `probe` (see `_ProbeBudget`) the brake is behind a probe, which is `["budget"]`."""
    budget: Any = make_budget(recorder or RecordingEmit())
    if probe:
        budget = _ProbeBudget(budget, **probe)
    return {"budget": budget, "units": units, "clock": lambda: NOW}


async def _holds(engine: AsyncEngine, run_id: str) -> list[tuple[Any, ...]]:
    """The run's reservations as another connection sees them: purpose, status, bound, held."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT purpose, status, bound, held FROM reservations WHERE run_id = :r"), {"r": run_id}
        )
        return [tuple(row) for row in rows.all()]


def _settled(db: BudgetDb, run: SeededRun) -> list[tuple[Any, ...]]:
    return sorted(
        (r["purpose"], r["status"], r["currency"], r["bound"], r["held"], r["actual"]) for r in db.reservations(run)
    )


@pytest.mark.postgres
@pytest.mark.parametrize("paid", [False, True], ids=["free", "paid"])
def test_read_bounded_by_time_left(bounds_db: BudgetDb, paid: bool) -> None:
    """The bound is min(`timeout_s`, the run's `time_left_s`), read from budget's `remaining` before
    the handler runs. 0.2 s of active time left (600 s allowed, 599.8 s used at the stopped clock) and
    `timeout_s` 30: the read is a failed read at about 0.2 s, and the run goes on.
    A free read reads the time left in a unit of its own and writes nothing: no reservation, no event.
    A paid read is bounded the same way, in the unit that admits it (design §7.3 step 5: its bound is
    the time left too, not `timeout_s` alone), and is settled at `per_call` all the same: it was
    invoked (§9.4 L958)."""
    run = bounds_db.seed_run(active_since=NOW - timedelta(seconds=599.8))
    deps = _seeded_deps(run)
    recorder = RecordingEmit()
    spec = _paid(timeout_s=30.0) if paid else _spec(timeout_s=30.0)
    spans: list[float] = []

    async def slow(q: str) -> str:
        began = time.perf_counter()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            spans.append(time.perf_counter() - began)
            raise
        return "late"  # pragma: no cover

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units, Bounded]:
        units = _Units(engine)
        bounded = _build([_respond(), "done"], {"lookup": slow}, [spec], **_on_the_brake(units, recorder))
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units, bounded

    result, units, bounded = bounds_db.run(go)
    assert result.output == "done" and len(bounded.fake.requests) == 2
    assert json.loads(_returns(result.all_messages())["call-1"]) == _timed_out("lookup", "0.2")
    [span] = spans
    assert 0.15 <= span < 0.6, span
    assert [a.outcome for a in deps.tally.drain_audits()] == [OutcomeKind.NO_EFFECT_FAILURE]
    if paid:
        assert units.units_made == 2, "the admission, which read the time left, and the settlement"
        assert _settled(bounds_db, run) == [("tool", "settled", CURRENCY, PER_CALL, 0, PER_CALL)]
        assert recorder.types() == ["attempt.admitted", "attempt.settled"]
    else:
        assert units.units_made == 1, "the time left, in a unit of its own"
        assert bounds_db.reservations(run) == [] and bounds_db.events(run) == []
    assert not deps.stop.is_set()


@pytest.mark.postgres
def test_no_time_left_starts_nothing(bounds_db: BudgetDb) -> None:
    """With no time left the handler does not start: no token, no audit, no denial, no reservation.
    The call gets the stop result and the stop signal is set with the reason the fence would give,
    the deadline first (budget `admit`: cancel, then the deadline, then active time): `active_time`
    when the allowance is used, `deadline` when the deadline has passed. A paid read is not
    admitted. The next call of the run is refused by the stop signal."""
    cases = [
        ("active_time", _spec(), bounds_db.seed_run(active_since=NOW - timedelta(seconds=600)), DEADLINE),
        ("deadline", _spec(), bounds_db.seed_run(deadline=NOW), NOW),
        ("active_time", _paid(), bounds_db.seed_run(active_since=NOW - timedelta(seconds=650)), DEADLINE),
    ]
    for reason, spec, run, deadline in cases:
        deps = _seeded_deps(run, deadline=deadline)
        ran: list[str] = []

        async def body(q: str) -> str:
            ran.append(q)
            return f"found {q}"

        async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units, Bounded]:
            units = _Units(engine)
            bounded = _build([_respond(), _respond(_call(call_id="call-2")), "done"], {"lookup": body}, [spec],
                             **_on_the_brake(units))
            return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units, bounded

        result, units, bounded = bounds_db.run(go)
        assert deps.stop.reason() == reason, spec.cost
        assert _returns(result.all_messages()) == {
            "call-1": _stopped("lookup", reason), "call-2": _stopped("lookup", reason)
        }
        assert ran == [] and bounded.census.of(Minted) == []
        assert deps.tally.drain_audits() == () and deps.tally.denials == 0
        assert units.units_made == 1, "the second call never reached budget"
        assert bounds_db.reservations(run) == [] and bounds_db.events(run) == []


@pytest.mark.postgres
def test_a_paid_read_with_no_time_left_is_never_admitted(bounds_db: BudgetDb) -> None:
    """Dispatch's own check of the time left (§7.3 step 5), which budget's fence does not stand in
    for: `remaining` says nothing is left while the run has plenty (so `admit`, were it asked, would
    admit). The paid read is not admitted: `admit` is never called, nothing is held, the body does not
    run, and the run's stop signal is set. A paid read bounded by `timeout_s` alone, or one that
    skips the check, would be admitted and run."""
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)
    ran: list[str] = []

    async def body(q: str) -> str:
        ran.append(q)
        return f"found {q}"

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units, Bounded, Any]:
        units = _Units(engine)
        keywords = _on_the_brake(units, time_left_s=0.0)
        bounded = _build([_respond(), "done"], {"lookup": body}, [_paid()], **keywords)
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units, bounded, keywords["budget"]

    result, units, bounded, budget = bounds_db.run(go)
    assert deps.stop.reason() == "active_time"
    assert _returns(result.all_messages()) == {"call-1": _stopped("lookup", "active_time")}
    assert budget.admits == 0 and units.units_made == 1
    assert ran == [] and bounded.census.of(Minted) == [] and deps.tally.drain_audits() == ()
    assert bounds_db.reservations(run) == [] and bounds_db.events(run) == []


@pytest.mark.postgres
def test_paid_read_admitted_and_settled(bounds_db: BudgetDb) -> None:
    """§7.3 step 5 ("Paid read: a budget attempt record first") and §9.4 L958: a READ with a
    `ToolCost` is admitted before it runs, as the gateway admits a model attempt: purpose `tool`, the
    bound `per_call` in the budget's currency, a fresh attempt ID, held while the handler runs; the
    `AuthorizedAction` names the attempt (`reservation_id`). After the handler it is settled at
    `per_call` in a unit of its own (the lock rule of budget's `settle`). A refused admission runs
    nothing, holds nothing, and sets the stop signal with its reason."""
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)
    recorder = RecordingEmit()
    seen: dict[str, Any] = {}

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units, Bounded]:
        units = _Units(engine)

        async def body(q: str) -> str:
            seen["units"] = units.units_made
            seen["holds"] = await _holds(engine, run.run_id)
            seen["action"] = authorized_action()
            return f"found {q}"

        bounded = _build([_respond(), "done"], {"lookup": body}, [_paid()], **_on_the_brake(units, recorder))
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units, bounded

    result, units, bounded = bounds_db.run(go)
    assert _returns(result.all_messages()) == {"call-1": "found x"}
    assert seen["units"] == 1, "admitted in a unit of its own, committed before the handler ran"
    assert seen["holds"] == [("tool", "held", PER_CALL, PER_CALL)]
    assert units.units_made == 2, "admission's unit and settlement's"
    assert _settled(bounds_db, run) == [("tool", "settled", CURRENCY, PER_CALL, 0, PER_CALL)]
    [reservation] = bounds_db.reservations(run)
    action: AuthorizedAction = seen["action"]
    assert action.reservation_id == reservation["attempt_id"] and len(reservation["attempt_id"]) == 32
    assert reservation["segment_id"] == run.segment_id
    assert bounds_db.root_row(run) == {"settled": PER_CALL, "held": 0, "model_requests": 0, "tool_calls": 0}
    assert recorder.types() == ["attempt.admitted", "attempt.settled"]
    assert [a.outcome for a in deps.tally.drain_audits()] == [OutcomeKind.SUCCESS]
    assert not deps.stop.is_set()

    # Refused: the allowance is spent. Nothing runs, nothing is held, and the run stops.
    run = bounds_db.seed_run(spend=0)
    deps = _seeded_deps(run)
    ran: list[str] = []

    async def body(q: str) -> str:
        ran.append(q)
        return f"found {q}"

    async def refused(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units, Bounded]:
        units = _Units(engine)
        bounded = _build([_respond(), "done"], {"lookup": body}, [_paid()], **_on_the_brake(units))
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units, bounded

    result, units, bounded = bounds_db.run(refused)
    assert deps.stop.reason() == "budget"
    assert _returns(result.all_messages()) == {"call-1": _stopped("lookup", "budget")}
    assert ran == [] and bounded.census.of(Minted) == [] and deps.tally.drain_audits() == ()
    assert units.units_made == 1 and bounds_db.reservations(run) == [] and bounds_db.events(run) == []


@pytest.mark.postgres
def test_a_paid_read_that_fails_is_still_settled(bounds_db: BudgetDb) -> None:
    """§9.4: a paid tool is charged for every invocation. A paid read whose body raises, and one cut
    at its `timeout_s`, were invoked: each is a failed read, settled at `per_call` all the same."""
    run = bounds_db.seed_run()
    deps = _seeded_deps(run, "broken", "slow")

    async def broken(q: str) -> str:
        raise RuntimeError("the index is down")

    async def slow(q: str) -> str:
        await asyncio.sleep(10)
        return "late"  # pragma: no cover

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units]:
        units = _Units(engine)
        bounded = _build(
            [_respond(_call("broken", call_id="call-1"), _call("slow", call_id="call-2")), "done"],
            {"broken": broken, "slow": slow},
            [_paid("broken"), _paid("slow", timeout_s=0.05)],
            **_on_the_brake(units),
        )
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units

    result, units = bounds_db.run(go)
    returns = {k: json.loads(v) for k, v in _returns(result.all_messages()).items()}
    assert returns == {"call-1": {"error": "RuntimeError: the index is down"}, "call-2": _timed_out("slow", "0.05")}
    assert units.units_made == 4, "two admissions and two settlements, each in its own unit"
    assert _settled(bounds_db, run) == [("tool", "settled", CURRENCY, PER_CALL, 0, PER_CALL)] * 2
    assert sorted(a.outcome for a in deps.tally.drain_audits()) == [OutcomeKind.NO_EFFECT_FAILURE] * 2


@pytest.mark.postgres
def test_a_failed_settle_keeps_the_hold(bounds_db: BudgetDb, caplog: pytest.LogCaptureFixture) -> None:
    """02.64's rule: nothing but a settlement releases a hold. When settlement's unit fails (the store
    went away), the whole bound stays held and the failure is logged at WARNING with its error class
    only; the read's result stands and the run goes on."""
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units]:
        units = _Units(engine, down_from=2)
        bounded = _build([_respond(), "done"], {"lookup": _found}, [_paid()], **_on_the_brake(units))
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units

    with caplog.at_level(logging.WARNING, logger=capability.__name__):
        result, units = bounds_db.run(go)
    assert _returns(result.all_messages()) == {"call-1": "found x"} and result.output == "done"
    assert units.units_made == 2
    assert _settled(bounds_db, run) == [("tool", "held", CURRENCY, PER_CALL, PER_CALL, None)]
    [attempt_id] = [r["attempt_id"] for r in bounds_db.reservations(run)]
    [record] = [r for r in caplog.records if attempt_id in r.getMessage()]
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert record.getMessage() == (
        f"settling attempt {attempt_id} of the paid read 'lookup' failed (StateUnavailable); its hold stays"
    )


@pytest.mark.postgres
@pytest.mark.parametrize("spent", [False, True], ids=["retry_prompt", "retries_spent"])
def test_a_paid_read_whose_body_asks_for_a_retry_is_settled(bounds_db: BudgetDb, spent: bool) -> None:
    """`_execute`'s rule, the settled side: a paid read whose body ran is settled at `per_call` (§9.4
    L958: a tool is charged for every invocation). A body's `ModelRetry` is turned by the SDK into
    `ToolRetryError` where the body is called (`tool_manager.py:_raw_execute`), and into
    `UnexpectedModelBehavior` once the tool's retries are spent; each reaches dispatch as that, and
    only the body can raise them there. The read is settled once (one `attempt.settled`) and the
    error goes on as raised: the model gets its retry prompt, or the run ends."""
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)
    recorder = RecordingEmit()
    held: list[_Units] = []

    async def asks(q: str) -> str:
        raise ModelRetry("try again")

    async def go(engine: AsyncEngine) -> AgentRunResult[Any]:
        units = _Units(engine)
        held.append(units)
        script = [_respond(), _respond(_call(call_id="call-2")), "done"] if spent else [_respond(), "done"]
        bounded = _build(script, {"lookup": asks}, [_paid()], **_on_the_brake(units, recorder))
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10)

    if spent:
        with pytest.raises(UnexpectedModelBehavior, match="exceeded max retries"):
            bounds_db.run(go)
        attempts = 2
    else:
        assert bounds_db.run(go).output == "done"
        attempts = 1
    assert held[0].units_made == 2 * attempts, "each attempt: its admission and its settlement"
    assert _settled(bounds_db, run) == [("tool", "settled", CURRENCY, PER_CALL, 0, PER_CALL)] * attempts
    assert recorder.types() == ["attempt.admitted", "attempt.settled"] * attempts
    assert bounds_db.root_row(run)["held"] == 0 and not deps.stop.is_set()


@dataclass
class _RefusesBeforeTheBody(AbstractCapability[Any]):
    """An inner capability that answers every call with a retry prompt before the tool's body is
    reached: dispatch sees a bare `ModelRetry`."""

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        raise ModelRetry("not now")


_KEEPS_THE_HOLD = {
    "bare_model_retry": ([_RefusesBeforeTheBody()], None),
    "guard_violation": ([], GuardViolation("a token was refused")),
    "governance_bypass": ([], GovernanceBypass("a model was swapped")),
}


@pytest.mark.postgres
@pytest.mark.parametrize("case", list(_KEEPS_THE_HOLD))
def test_a_paid_read_keeps_its_hold_when_its_body_may_not_have_run(bounds_db: BudgetDb, case: str) -> None:
    """`_execute`'s rule, the other side: nothing is settled where the body may not have run, or the
    outcome is unknown. A bare `ModelRetry` is an inner capability's (the SDK wraps a body's as
    `ToolRetryError`), which may have refused before the body ran; `GuardViolation` and
    `GovernanceBypass` are the kernel's own errors, which decide the run. The reservation stays `held`
    (02.64: nothing but a settlement releases a hold), with no settlement attempted.
    `CancelledError`, the run's cancel, is the same and is tested in
    `test_a_cancelled_run_cancels_the_read_and_propagates`."""
    inner, error = _KEEPS_THE_HOLD[case]
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)
    recorder = RecordingEmit()
    ran: list[str] = []
    held: list[_Units] = []

    async def body(q: str) -> str:
        ran.append(q)
        if error is not None:
            raise error
        return f"found {q}"

    async def go(engine: AsyncEngine) -> AgentRunResult[Any]:
        units = _Units(engine)
        held.append(units)
        bounded = _build([_respond(), "done"], {"lookup": body}, [_paid()], inner, **_on_the_brake(units, recorder))
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10)

    if error is None:
        assert bounds_db.run(go).output == "done"
        assert ran == [], "the inner capability refused before the body"
    else:
        with pytest.raises(type(error)):
            bounds_db.run(go)
        assert ran == ["x"]
    assert held[0].units_made == 1, "the admission only: no settlement was attempted"
    assert _settled(bounds_db, run) == [("tool", "held", CURRENCY, PER_CALL, PER_CALL, None)]
    assert recorder.types() == ["attempt.admitted"]


@pytest.mark.postgres
@pytest.mark.parametrize("paid", [False, True], ids=["free", "paid"])
def test_a_stop_set_while_a_read_is_admitted_skips_it(bounds_db: BudgetDb, paid: bool) -> None:
    """§7.1 L574–577: every new admission is refused once the stop is set. A parallel call can set it
    while this call is being admitted (the budget's `remaining` for a free read, its `admit` for a paid
    one), so the stop is checked again right after admission: the call gets the skipped-call result, no
    token is minted and the body does not run. A paid read's fresh hold was admitted and never invoked:
    it is settled at 0, in a unit of its own, so nothing stays held."""
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)
    recorder = RecordingEmit()
    ran: list[str] = []

    async def body(q: str) -> str:
        ran.append(q)
        return f"found {q}"

    def parallel_call_stops_the_run() -> None:
        deps.stop.set("budget")

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Units, Bounded]:
        units = _Units(engine)
        probe = {"on_admit" if paid else "on_remaining": parallel_call_stops_the_run}
        keywords = _on_the_brake(units, recorder, **probe)
        bounded = _build([_respond(), "done"], {"lookup": body}, [_paid() if paid else _spec()], **keywords)
        return await asyncio.wait_for(bounded.agent.run("hi", deps=deps), 10), units, bounded

    result, units, bounded = bounds_db.run(go)
    assert result.output == "done"
    assert _returns(result.all_messages()) == {"call-1": _stopped("lookup", "budget")}
    assert ran == [] and bounded.census.of(Minted) == [] and bounded.census.of(Ran) == []
    assert deps.tally.drain_audits() == () and deps.tally.denials == 0
    assert deps.stop.reason() == "budget"
    if paid:
        assert units.units_made == 2, "the admission, and the settlement at 0"
        assert _settled(bounds_db, run) == [("tool", "settled", CURRENCY, PER_CALL, 0, 0)]
        assert recorder.types() == ["attempt.admitted", "attempt.settled"]
        assert bounds_db.root_row(run) == {"settled": 0, "held": 0, "model_requests": 0, "tool_calls": 0}
    else:
        assert units.units_made == 1
        assert bounds_db.reservations(run) == [] and bounds_db.events(run) == []


@pytest.mark.postgres
def test_a_cancelled_run_cancels_the_read_and_propagates(bounds_db: BudgetDb) -> None:
    """A stopped run's task is cancelled, and the cancel reaches the caller unchanged; it is not
    a failed read. The read's task is cancelled with it (abandoned, as on expiry).

    Which hold stays: the paid read cancelled while its handler runs was invoked and its outcome is
    unknown, so its hold stays `held` (02.64, unknown usage keeps the hold) and no
    settlement is attempted. A paid read whose handler had returned is settled: the settlement is
    shielded (`asyncio.shield`), so the run's cancel, arriving while it settles, does not stop it."""
    # Cancelled while the handler runs: the hold stays.
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)
    cancelled: list[str] = []

    async def during_the_read(engine: AsyncEngine) -> _Units:
        units = _Units(engine)
        started = asyncio.Event()

        async def body(q: str) -> str:
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.append(q)
                raise
            return "late"  # pragma: no cover

        bounded = _build([_respond(), "done"], {"lookup": body}, [_paid()], **_on_the_brake(units))
        task = asyncio.ensure_future(bounded.agent.run("hi", deps=deps))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(50):
            if cancelled:
                break
            await asyncio.sleep(0.01)
        return units

    units = bounds_db.run(during_the_read)
    assert cancelled == ["x"], "the read's task was cancelled with the run"
    assert units.units_made == 1, "no settlement was attempted"
    assert _settled(bounds_db, run) == [("tool", "held", CURRENCY, PER_CALL, PER_CALL, None)]
    assert [e["type"] for e in bounds_db.events(run)] == ["attempt.admitted"]

    # Cancelled while it settles: the settlement completes.
    run = bounds_db.seed_run()
    deps = _seeded_deps(run)

    async def during_the_settlement(engine: AsyncEngine) -> _Units:
        units = _Units(engine, gated=2)
        bounded = _build([_respond(), "done"], {"lookup": _found}, [_paid()], **_on_the_brake(units))
        task = asyncio.ensure_future(bounded.agent.run("hi", deps=deps))
        await asyncio.wait_for(units.reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        units.gate.set()
        try:
            await asyncio.wait_for(units.left.wait(), 5)
        except asyncio.TimeoutError:  # the builtin's alias from 3.11 only
            raise AssertionError("the run's cancel stopped the settlement") from None
        return units

    units = bounds_db.run(during_the_settlement)
    assert units.units_made == 2
    assert _settled(bounds_db, run) == [("tool", "settled", CURRENCY, PER_CALL, 0, PER_CALL)]
