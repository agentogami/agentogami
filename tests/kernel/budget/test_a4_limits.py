"""T02.66, A4 on the real kernel (gateway-budget.md section 5 row 02.66 and section 6 A4; design section 13.2 L1367, section
9.2-9.3, section 7.7; I8 and I12). Part 1: the limits that stop a run with no further request
(`budget`, `active_time`, `deadline`, `context`) and the hold, cancel and database cases. Part 2 (02.66b): the two step
limits (`model_requests`, `tool_calls`), which end on the step-limit summary (02.65). `denials` is 02.73's.

`tests/conformance/test_a4_limits_and_cancellation.py` stays the red board's strict xfail: the reference kernel it
needs is 02.01's. Here each A4 sentence runs on the real kernel (`execute_harness.Rig`: the composer, runtime, budget,
gateway and the census transport) on Postgres, with a fake model and the rig's fake clock.

- `test_a4_limit_stops_with_reason_and_partial[budget, active_time, deadline, context, model_requests, tool_calls]`: a
  tiny allowance for that one limit, and a model scripted to keep calling a tool. The run ends `limit_reached(<reason>)`
  with a non-empty partial output (never an empty stop), every call it began answered, and no request after the stop:
  the census holds the requests the run was admitted for, with the next answer queued and nobody asking for it. The
  four limits of part 1 stop on the refusal of the next request, with the text the model wrote before it as the output;
  the two step limits stop on the summary request (tools off, the last one the census holds), whose text is the output.
  The run's usage shows what the brake saw: the settled spend, and the root-run row's counts of requests and calls.
- `test_the_run_result_names_the_model_request_limit_and_the_requests_observed` (in `test_legacy_ports.py`): the
  run-level turns case (GC2): the result names the reason, and the root-run row the allowance and the count observed.
- `test_a4_cancel_holds_inflight_model_usage`: a cancel during a slow stream ends the run `cancelled`; the cut
  stream's attempt keeps its whole bound held on every scope row it recorded (its usage is unknown), the call
  that had finished is settled at its own cost, and `result` and `inspect` show the held amount. Ports the three cases
  of `tests/test_fr_or1_cancel_in_budget_stop.py` (the legacy loop's cancel inside the budget stop): see the test.
- `test_a4_cancel_stops_new_model_and_tool_admissions`: once the cancel flag commits, no model attempt and no tool call
  is admitted, in a stream and in a read.
- `test_a4_db_down_blocks_model_admission`: the database is cut just before the gateway's admission: no HTTP request,
  and the run does not complete; `StateUnavailable` is not classified, settled or retried (I12).

The red board's file already has a function named `test_a4_cancel_stops_new_admissions`, so the one here is
`test_a4_cancel_stops_new_model_and_tool_admissions`: every test name is unique across `tests/`.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402,F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LIMITS, LOOK, Call, Rig, Turn  # noqa: E402
from runtime_harness import GATE_TIMEOUT_S, NOW, Ports, RuntimeDb, make_runtime, migrated_runtime_db, new_id, principal  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncEngine  # noqa: E402
from test_runtime_cancel import (  # noqa: E402
    LOOKED,
    SAID,
    Blocked,
    HangingCensus,
    assert_ended_cancelled,
    executing,
    finished,
    on_the_rig,
)
from test_runtime_fail_closed import recover, through  # noqa: E402

from agentogami.contracts import (  # noqa: E402
    BudgetScopeKey,
    Cost,
    LimitReason,
    RunIdentity,
    RunStatus,
    Scope,
    StateUnavailable,
    UsageSummary,
)
from agentogami.kernel.budget import Budget, PeriodAllowances  # noqa: E402
from agentogami.kernel.runtime import OPERATOR_SCOPE, RunLease, Runtime  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census import ModelCensus, model_census  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402
from agentogami.testing.faults import PgOutage  # noqa: E402

pytestmark = pytest.mark.postgres

SECTION = "Section one is written."


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new ids (the runtime
    tests' own fixture, `tests/kernel/runtime/conftest.py`: that conftest serves only its folder)."""
    yield from migrated_runtime_db(pg_schema)


def census_of(rig: Rig, run_id: str) -> ModelCensus:
    """The run's A1 census: the rig's transport against the run's attempt records, read in the run's scope."""
    scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
    return rig.db.run(lambda engine: model_census(SqlUnitOfWorkFactory(engine), scope, run_id, rig.census))


def event_types(rig: Rig, run_id: str) -> list[str]:
    return [event["type"] for event in rig.events(run_id)]


REPORT = "write a long report, one tool call per section"
FITS_ONCE = "x" * 241_000
"""About 61,500 tokens by the gateway's estimate: with its framing allowance and the run's output limit (1,000) it fits
a 64,000-token window with about 1,400 tokens to spare, which the previews of three reads' results (spill keeps 1,500
characters at each end of a long result, 2,600 tokens together) overrun on the next request."""


SUMMARY_TEXT = "Maximum steps reached. Done: section one. Left: the rest of the report."
"""What the model answers to the step-limit summary request (02.65): the run's output when a step limit ends it."""


class Stop(NamedTuple):
    """What the run that hit one limit leaves behind, as `limit_rig` scripts it."""

    output: str  # the run's output and partial output: the last text the model wrote, or the summary's
    looked: list[str]  # the keys read: every call that began was answered, and kept
    requests: int  # model requests on the census; the last is the summary when `summary`
    summary: bool  # whether a step limit made the last request a tools-off summary (02.65)
    queued: int  # answers the script holds that nobody asked for: no request is sent after the stop
    stored: int  # messages stored for the run
    counts: tuple[int, int]  # the root-run row's (model_requests, tool_calls): what the brake saw


STOPS = {
    # The first request is admitted, its read runs, and the second request is refused: the text it wrote, no summary.
    "budget": Stop(SECTION, ["o-1"], 1, False, 1, 3, (1, 1)),
    "active_time": Stop(SECTION, ["o-1"], 1, False, 1, 3, (1, 1)),
    "deadline": Stop(SECTION, ["o-1"], 1, False, 1, 3, (1, 1)),
    "context": Stop(SECTION, ["o-1", "o-2", "o-3"], 1, False, 1, 3, (1, 3)),
    # Two requests: the read of the first runs, the second is the summary; the third answer is never asked for.
    "model_requests": Stop(SUMMARY_TEXT, ["o-1"], 2, True, 1, 4, (2, 1)),
    # One call: the first read runs, the second response's call is refused (none runs) and the third request is the
    # summary; the fourth answer is never asked for.
    "tool_calls": Stop(SUMMARY_TEXT, ["o-1"], 3, True, 1, 6, (3, 1)),
}


def limit_rig(db: RuntimeDb, reason: str) -> tuple[Rig, str]:
    """A run that writes one section and reads one key (`LOOKED`), with a tiny allowance of `reason` alone, and its
    input: the first request is admitted, the read uses the allowance up, and the second request, which the script
    holds an answer for, is the one the limit refuses. A step limit (`model_requests`, `tool_calls`) is not refused
    but summarized (02.65): the model keeps calling a tool, and the request that reaches the limit is the summary.
    The fake clock is the rig's, so no case waits."""
    keys = ("o-1", "o-2", "o-3") if reason == "context" else ("o-1",)
    script = [
        Turn(text=SECTION, calls=tuple(Call(LOOK, {"key": key}) for key in keys)),
        Turn(text="a second section nobody asked for"),
    ]
    if reason == "budget":  # the first request is admitted, and its settled cost spends the whole allowance
        rig = Rig(db, script, limits=LIMITS.model_copy(update={"spend": 1}))
    elif reason == "active_time":
        rig = Rig(db, script, limits=LIMITS.model_copy(update={"active_time_s": 1.0}))
    elif reason == "deadline":  # the run's absolute deadline, 10 s after it starts (the lease runs 30 s)
        rig = Rig(db, script, deadline=NOW + timedelta(seconds=10))
    elif reason == "model_requests":  # request 2 of 2 is the summary; a third answer calls a tool nobody asked for
        script = [script[0], Turn(text=SUMMARY_TEXT), Turn(text="a third section", calls=(Call(LOOK, {"key": "o-3"}),))]
        rig = Rig(db, script, limits=LIMITS.model_copy(update={"model_requests": 2}))
    elif reason == "tool_calls":  # one call allowed: the second response's call is refused, request 3 is the summary
        script = [
            script[0],
            Turn(text="Section two next.", calls=(Call(LOOK, {"key": "o-2"}),)),
            Turn(text=SUMMARY_TEXT),
            Turn(text="a third section", calls=(Call(LOOK, {"key": "o-4"}),)),
        ]
        rig = Rig(db, script, limits=LIMITS.model_copy(update={"tool_calls": 1}))
    else:  # `context`: the smallest window compose accepts, and a read whose result cannot fit it
        rig = Rig(db, script, window=64_000)

    async def look(prepared: Any) -> str:
        rig.clock.advance({"active_time": 2.0, "deadline": 11.0}.get(reason, 0.0))
        return "y" * 60_000 if reason == "context" else "seen o-1"

    rig.probe.on_look = look
    return rig, FITS_ONCE if reason == "context" else REPORT


@pytest.mark.parametrize("reason", list(STOPS))
@pytest.mark.law("L6")
def test_a4_limit_stops_with_reason_and_partial(runtime_db: RuntimeDb, reason: str) -> None:
    """Design section 13.2 L1367 (A4): "each limit stops the run with its reason and partial output"; section 7.1
    "Ending a segment" (a limit the next model admission refuses ends the segment `limit_reached(reason)`) and L577
    (no wrap-up request for money or time; the step limits end on the summary). A tiny allowance of one limit
    (`limit_rig`), a fake clock, a model that keeps calling a tool: the run ends `limit_reached` with that reason and
    a non-empty partial output (never an empty stop): the text the model wrote before the refusal, or, for the two
    step limits (`model_requests`, `tool_calls`), the summary's text. Every call that began was answered. No request
    after the stop (the census holds the requests the run was admitted for, the last the summary at a step limit with
    tools off, and the next answer the script holds is still queued), and no attempt that was never sent. The usage
    shows what the brake saw: the settled spend of the requests sent, and the root-run row's counts of requests and
    calls. `denials` is 02.73's: its policy does not exist yet. The summary's own wire and admission cases are
    `test_step_limit_summary.py`'s."""
    rig, report = limit_rig(runtime_db, reason)
    stop = STOPS[reason]
    outcome = rig.execute(report)

    run_id = outcome.lease.run_id
    run = runtime_db.run_row(run_id)
    assert outcome.error is None
    assert (run["status"], run["limit_reason"], run["result"]) == ("limit_reached", reason, stop.output)
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason(reason))
    assert result.output == result.partial == stop.output  # the work so far, never an empty stop
    assert stop.output
    assert sorted(key for _, key in rig.probe.looked) == stop.looked  # every call that began was answered, and kept
    assert len(rig.stored(run_id)) == stop.stored
    # No request after the stop: the census holds the requests that were admitted, the summary the last at a step
    # limit, the next answer is still queued, and every request is matched to an attempt (A1).
    assert len(rig.census.requests) == stop.requests and len(rig.census._turns) == stop.queued
    offered = ["tools" in body for body in rig.census.bodies()]
    assert offered == [True] * (stop.requests - stop.summary) + [False] * stop.summary
    census = census_of(rig, run_id)
    assert (len(census.http_requests), len(census.attempts), census.mismatches()) == (stop.requests, stop.requests, [])
    # The usage shows what the brake saw: each request settled at its own cost, and the counts it kept.
    cost = Cost(amount=stop.requests * COMPLETED_COST, currency="USD")
    assert result.usage == UsageSummary(settled=cost, held=Cost(amount=0, currency="USD"))
    [root] = runtime_db.budget_rows(run_id)
    assert (root["model_requests"], root["tool_calls"]) == stop.counts
    assert (root["settled"], root["held"]) == (cost.amount, 0)


COMPLETED_COST = 80
"""One completed `Turn` settled at the shipped file's prices: 100 input tokens at 0.4 and 20 output tokens at 2.0
micro-units a token (sonnet, `deploy/dev.yaml`; `test_provider_config.py` reads the same 80)."""
DAY = Cost(amount=9_000_000, currency="USD")


def on_the_rig_with(rig: Rig, scenario: Callable[[Runtime, AsyncEngine], Awaitable[Any]], **wiring: Any) -> Any:
    """`on_the_rig` (`test_runtime_cancel.py`), with the wiring `Rig.wired` takes."""

    async def go(engine: AsyncEngine) -> Any:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            return await scenario(await rig.wired(engine, http_client, **wiring), engine)

    return rig.db.run(go)


def test_a4_cancel_holds_inflight_model_usage(runtime_db: RuntimeDb) -> None:
    """Design section 9.3 and ("a stream that did not finish settles nothing: its whole bound stays held"),
    section 7.7 ("in-flight model streams are cancelled, and their usage is held until it is settled"), A4: "cancel
    holds in-flight usage". Three model requests finish and are settled, and the fourth is cancelled while it streams
    (02.34's `cancel`, in the worker's own process). The run ends `cancelled` with the persisted partial output; the
    cut stream's attempt keeps its whole bound `held` with no actual, on every scope row it recorded (the run's, the
    deployment's day and the principal's day); the three finished ones are settled at their own cost, so the run's
    usage is `settled` three calls and `held` one bound, and `result` and `inspect` show the same. The census matches
    four requests to four attempts.

    Ports `tests/test_fr_or1_cancel_in_budget_stop.py` (the legacy loop's cancel at the budget stop's wrap-up and at
    the stuck-loop question; reference-app@bc909070 backend/app/services/agent_runner.py L1876-L1893, "mirror cumulative
    usage after every node ... a graceful stop or a crash mid-run billed 0"). What carries over is its contract:
    - `TestTheLoop::test_a_cancel_during_the_wrap_up_returns_the_interrupted_partial`: a cancel returns a typed,
      non-empty partial (`cancelled`, the work so far), every completed call's usage is recorded (`settled` is three
      calls, as the legacy 15 x 1/16), and the cut call is not counted (it is held, not settled). The kernel has no
      wrap-up call to cut, so the call that is cut is a work request.
    - `test_a_cancel_in_the_wrap_up_is_recorded_and_leaves_nothing_pending[client|brain]`: the run is recorded, and
      nothing is left pending: `reject_pending` ran in the cancel's unit, the run is terminal (no `pending_run_count`
      to make admission "reconcile first"), and the session starts its next run at once (I10 allows one nonterminal
      run per session).
    - Retired, in `test_legacy_ports.py`'s fate table: `test_a_cancel_while_the_user_is_asked_returns_the_interrupted_
      partial` (the stuck-loop question to the user is spec 03.03's; the kernel's no-progress guard is a stop)
      and the cancel-count restore (`_uncancel_current_task`: the kernel never swallows a `CancelledError`)."""
    
    
    completed = [Turn(text=SAID, calls=(Call(LOOK, {"key": f"o-{n}"}),)) for n in (1, 2, 3)]
    turns: list[Any] = [*completed, Turn(text="this answer never finishes")]
    rig = Rig(runtime_db, turns)
    census = rig.census = HangingCensus(turns, hang_at=3)
    allowances = PeriodAllowances(deployment_day=DAY, principal_day=DAY)

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any, str]:
        lease, task = await executing(rig, runtime)
        await asyncio.wait_for(census.opened.wait(), timeout=GATE_TIMEOUT_S)
        await runtime.cancel(lease.run_id, rig.principal())
        # 03.13 closes pending asks in the flag transaction while this worker
        # still holds the run; terminal finalization repeats the scoped check.
        assert rig.rejector.calls == [(lease.run_id, Scope(client_id=rig.client_id, tenant_id="t1"), "running")]
        ended = await finished(task)
        next_run = await runtime.start(rig.principal(), rig.session_id, "and again", new_id("key"))
        return lease, ended, next_run

    lease, outcome, next_run = on_the_rig_with(rig, scenario, budget_kwargs={"allowances": allowances})

    run_id = lease.run_id
    assert outcome == "cancelled"  # the task's CancelledError is never swallowed
    assert len(census.requests) == 4
    assert_ended_cancelled(rig, lease)  # `cancelled`, with the latest stored response's text as the partial output
    *finished_attempts, cut = runtime_db.rows("reservations", "run_id = :r ORDER BY created_at", {"r": run_id})
    assert [(row["status"], row["held"], row["actual"]) for row in finished_attempts] == [("settled", 0, COMPLETED_COST)] * 3
    assert (cut["status"], cut["actual"]) == ("held", None)  # the cut stream: its usage is unknown, so it is not settled
    assert cut["held"] == cut["bound"] > 0  # and the whole bound stays held
    assert {key["kind"] for key in cut["scopes"]} == {"root_run", "deployment", "principal"}
    scope_rows = runtime_db.rows("budget_scopes", "client_id = :c", {"c": rig.client_id})
    day_rows = [row for row in scope_rows if row["kind"] != "root_run" or row["key"] == run_id]  # not the next run's
    assert sorted(row["kind"] for row in day_rows) == ["deployment", "principal", "root_run"]
    for row in day_rows:  # on every scope row the attempt recorded: three settled calls and the cut call's bound held
        assert (row["settled"], row["held"], row["model_requests"]) == (3 * COMPLETED_COST, cut["bound"], 4), row["kind"]
    expected = UsageSummary(
        settled=Cost(amount=3 * COMPLETED_COST, currency="USD"), held=Cost(amount=cut["bound"], currency="USD")
    )
    result = rig.result(run_id)
    assert result.usage == expected
    operator = principal("ops-1", client_id=rig.client_id, scopes=frozenset({OPERATOR_SCOPE}))
    inspected = runtime_db.run(
        lambda engine: make_runtime(engine, Ports(), client_id=rig.client_id).inspect(run_id, operator)
    )
    assert inspected.usage == expected
    # The legacy "nothing left pending": reject_pending ran for the terminal transition, and the next run starts.
    assert rig.rejector.calls == [
        (run_id, Scope(client_id=rig.client_id, tenant_id="t1"), "running"),
        (run_id, Scope(client_id=rig.client_id, tenant_id="t1"), "cancelled"),
    ]
    assert runtime_db.run_row(next_run)["status"] == "admitted"
    census_run = census_of(rig, run_id)
    assert (len(census_run.http_requests), len(census_run.attempts), census_run.mismatches()) == (4, 4, [])


@pytest.mark.parametrize("during", ["model_stream", "read"])
def test_a4_cancel_stops_new_model_and_tool_admissions(runtime_db: RuntimeDb, during: str) -> None:
    """Design section 7.7 ("admission checks the flag, so nothing new is admitted"), A4: "cancel stops new
    admissions". A cancel (02.34's, in the worker's own process) while the first model request streams, or while the
    first read runs: once the flag commits, no model attempt and no tool call is admitted. Every `attempt.admitted`
    event is older than `run.cancel_requested`; the census holds as many requests as attempts (one) and nothing
    after; the root-run row counts the tool calls that were admitted before the flag (none while the first stream
    runs; the one read in the other case) and no more; and what was admitted is finished: the cut stream's attempt is
    held, never left half-settled, and the read has its audit. Spec 03's `operation.admitted` event does not exist
    yet: a read's admission is dispatch's, counted in `tool_calls` and visible as the call that ran."""
    turns: list[Any] = [LOOKED, Turn(text="never asked")]
    rig = Rig(runtime_db, turns)
    census = rig.census
    blocked = Blocked()
    if during == "model_stream":
        census = rig.census = HangingCensus(turns, hang_at=0)
    else:
        rig.probe.on_look = blocked

    async def scenario(runtime: Runtime, engine: AsyncEngine) -> tuple[RunLease, Any]:
        lease, task = await executing(rig, runtime)
        if during == "model_stream":
            await asyncio.wait_for(census.opened.wait(), timeout=GATE_TIMEOUT_S)  # type: ignore[attr-defined]
        else:
            await asyncio.wait_for(blocked.looking.wait(), timeout=GATE_TIMEOUT_S)
        await runtime.cancel(lease.run_id, rig.principal())
        return lease, await finished(task)

    lease, outcome = on_the_rig(rig, scenario)

    run_id = lease.run_id
    assert outcome == "cancelled"
    events = rig.events(run_id)
    cancelled_at = next(event["seq"] for event in events if event["type"] == "run.cancel_requested")
    admitted = [event["seq"] for event in events if event["type"] == "attempt.admitted"]
    assert len(admitted) == 1 and all(seq < cancelled_at for seq in admitted)  # nothing admitted once the flag commits
    assert len(census.requests) == 1  # and no second request on the wire
    census_run = census_of(rig, run_id)
    assert (len(census_run.http_requests), len(census_run.attempts), census_run.mismatches()) == (1, 1, [])
    admitted_reads = 0 if during == "model_stream" else 1
    assert [key for _, key in rig.probe.looked] == (["o-1"] if admitted_reads else [])
    assert rig.counted(run_id) == admitted_reads
    audited = [event["payload"]["tool_call_id"] for event in events if event["type"] == "tool.audited"]
    assert audited == (["toolu_0_0"] if admitted_reads else [])  # what was admitted is finished: the read has its audit
    [attempt] = runtime_db.rows("reservations", "run_id = :r", {"r": run_id})
    if during == "model_stream":
        assert (attempt["status"], attempt["held"], attempt["actual"]) == ("held", attempt["bound"], None)
    else:
        assert (attempt["status"], attempt["held"], attempt["actual"]) == ("settled", 0, COMPLETED_COST)
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["cancel_requested"]) == ("cancelled", True)


class CutBeforeAdmission(Budget):
    """The budget, with the database cut the first time the gateway asks for the scope keys of an admission: that is
    its first step (`GovernedModel._admit`), before the admission's unit of work opens. `asked` counts the times it was
    asked, so a retried admission shows."""

    def __init__(self, *args: Any, proxy: PgOutage, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.proxy = proxy
        self.asked = 0

    def scope_keys(self, identity: RunIdentity, now: Any = None) -> list[BudgetScopeKey]:
        self.asked += 1
        self.proxy.cut()
        return super().scope_keys(identity, now)


def test_a4_db_down_blocks_model_admission(runtime_db: RuntimeDb) -> None:
    """Design I12 (an unreachable store fails closed), section 7.2 step 2 (admission commits before the send) and A4:
    "database down blocks admission". The database goes away just before the gateway admits the run's first model
    request (`CutBeforeAdmission`, on the `PgOutage` proxy). The census: no HTTP request. The run does not complete: the
    worker stops with `StateUnavailable(commit_unknown=False)`, the run stays `running` with its lease and no end event
    (no `failed` end: the write could not be made). The error is not classified, settled or retried: it reaches
    `execute` as itself (not as `Transient` or `Fatal`), the gateway asked for the scope keys of one admission only (a
    retry would ask again), and no reservation, `attempt.admitted` or `attempt.settled` event was written. Once the
    proxy is back, the scanner marks the run `interrupted`, and no money is held."""
    with PgOutage(runtime_db.schema.url) as proxy:
        rig = Rig(through(runtime_db, proxy), [Turn(text="never sent")])
        outcome = rig.execute(budget_type=CutBeforeAdmission, budget_kwargs={"proxy": proxy})

        run_id, error = outcome.lease.run_id, outcome.error
        assert isinstance(error, StateUnavailable) and error.commit_unknown is False  # not classified: the error itself
        assert rig.budget is not None and rig.budget.asked == 1  # type: ignore[attr-defined]  # not retried
        assert rig.census.requests == []  # no database, no request
        proxy.restore()
        run = runtime_db.run_row(run_id)
        assert (run["status"], run["lease_owner"], run["result"]) == ("running", "worker-a", None)  # did not complete
        types = event_types(rig, run_id)
        assert types == ["run.admitted", "run.claimed", "segment.started"]  # no attempt, no settlement, no end
        assert runtime_db.rows("reservations", "run_id = :r", {"r": run_id}) == []
        [usage] = runtime_db.budget_rows(run_id)
        assert (usage["held"], usage["settled"], usage["model_requests"]) == (0, 0, 0)
        census_run = census_of(rig, run_id)
        assert (len(census_run.http_requests), len(census_run.attempts), census_run.mismatches()) == (0, 0, [])
        assert recover(runtime_db, rig, run_id) is RunStatus.INTERRUPTED
