"""T02.33, the stopping rule and the segment end (runtime-hosts.md section 5 row 02.33, section 6 T02.33; design
section 7.1 "Ending a segment" and "Stopping rule" L563-580, section 9 (active time); I13; the 02.32
review's M8 and I3).

The run is a real one, as in T02.32 (`execute_harness.Rig`: the real `Composer`, budget and census transport):

- a set stop ends the segment at the step boundary, after the checkpoint stored the step and before any further
  model request, in one fenced unit: the run `limit_reached(reason)` with its partial output (the latest text the
  model wrote), the active time folded, the lease released, the segment closed, `segment.ended` and the run's
  own event; the stop a budget trip raises at the next model request's admission ends the same way, and no
  wrap-up request is sent (design section 7.1 L577). A refused tool-call count first sends its one step-limit
  summary (02.65, T02.65 in tests/kernel/budget/test_step_limit_summary.py), whose text is the output;
- a refusal the kernel kept outranks the stop (the 02.32 review's M8): the SDK runs no `after_run` for a run left
  without a result, so runtime asks the kernel (compose's `end_run`) before it ends a stopped segment;
- `completed` needs nothing pending (no call of the run left unanswered), and every terminal transition calls
  `reject_pending` in its own transaction;
- the end is one unit, and a run ends only after the kernel's `after_run` (the SDK's close of the run) has had
  its say; a lost run or a lost store writes nothing, and a `KernelStop` that is neither a limit nor a cancel
  fails the run;
- `Runtime.result` shows a run to its own subject only;
- a polling tool (`ToolSpec.polling`) is exempt from the no-progress guard end to end (the 02.32 review's
  I3): compose names the engine's polling tools, runtime passes them to the guard.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import DEFER, LIMITS, LOOK, POLL, Call, Rig, Turn
from pydantic_ai import CallDeferred, ModelRetry
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelResponse, RetryPromptPart, ToolReturnPart
from runtime_harness import NOW, Ports, RecordingEmit, RuntimeDb, make_runtime, principal

from agentogami.contracts import (
    AgentAssembler,
    AssembledAgent,
    Cancelled,
    EventDraft,
    GuardViolation,
    KernelStop,
    LimitReached,
    LimitReason,
    NotFound,
    Principal,
    RunStatus,
    Scope,
    SpecRef,
    StateUnavailable,
    VerificationStatus,
)

pytestmark = pytest.mark.postgres

SAID = "Looking the three keys up."
SUMMED_UP = "Maximum steps reached: k0 is looked up; k1 to k3 are left."  # the step-limit summary's answer (02.65)


def kinds(messages: list[ModelMessage]) -> list[str]:
    return [message.kind for message in messages]


def ending(rig: Rig, run_id: str) -> list[tuple[str, dict[str, Any]]]:
    """The run's last two events, as (type, payload): the segment's end, then the run's."""
    return [(event["type"], event["payload"]) for event in rig.events(run_id)[-2:]]


def unanswered(messages: list[ModelMessage]) -> list[str]:
    """The IDs of the calls in `messages` that no tool return or retry prompt answers."""
    answered = {
        part.tool_call_id for message in messages for part in message.parts
        if isinstance(part, (ToolReturnPart, RetryPromptPart))
    }
    return [
        call.tool_call_id for message in messages if isinstance(message, ModelResponse)
        for call in message.tool_calls if call.tool_call_id not in answered
    ]


def test_stop_signal_ends_segment_at_step_boundary(runtime_db: RuntimeDb) -> None:
    """The stop set mid-step (budget refuses the second response's tool-call count: four calls past
    `max_tool_calls` 3) ends the segment at the step boundary: the step's results (dispatch's skipped-call
    answers) are stored by the checkpoint, the one further model request is the step-limit summary (02.65, no tools), and one fenced unit ends the run `limit_reached(tool_calls)` with the summary as its output and its
    partial output, the active time folded, the lease and `active_since` cleared, the segment closed,
    `segment.ended` and `run.limit_reached`. The `RunResult` reads it back (Hermes `begin_iteration` L363-369: the
    interrupt flag read before the next model call ends the turn)."""
    rig = Rig(runtime_db, [
        Turn(calls=(Call(LOOK, {"key": "k0"}),)),
        Turn(text=SAID, calls=tuple(Call(LOOK, {"key": f"k{n}"}) for n in (1, 2, 3))),
        Turn(text=SUMMED_UP),
    ], limits=LIMITS.model_copy(update={"tool_calls": 3}))

    async def look(prepared: Any) -> str:
        rig.clock.advance(2.0)  # the first step's read takes 2 s of the run's active time
        return "seen k0"

    rig.probe.on_look = look
    outcome = rig.execute()

    lease = outcome.lease
    run_id = lease.run_id
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("limit_reached", "tool_calls", SUMMED_UP)
    assert outcome.error is None
    assert len(rig.census.requests) == 3  # after the stop, only the summary
    assert "tools" not in rig.census.bodies()[2]
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response"] * 3
    assert unanswered(stored) == []  # the checkpoint stored the step's answers before the segment ended (I13)
    assert [key for _, key in rig.probe.looked] == ["k0"]  # the stopped step's three calls never ran
    assert (run["active_time_s"], run["active_since"]) == (2.0, None)
    assert (run["lease_owner"], run["lease_expires_at"]) == (None, None)
    [segment] = runtime_db.segments(run_id)
    assert (segment["ended_at"], segment["end_reason"]) == (NOW + timedelta(seconds=2), "limit_reached")
    assert ending(rig, run_id) == [
        ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "limit_reached"}),
        ("run.limit_reached", {"generation": lease.generation, "segment_id": lease.segment_id, "limit_reason": "tool_calls"}),
    ]
    assert [event["type"] for event in rig.events(run_id)].count("tool.audited") == 1  # the first step's read

    result = rig.result(run_id)
    assert (result.run_id, result.status, result.limit_reason) == (run_id, RunStatus.LIMIT_REACHED, LimitReason.TOOL_CALLS)
    assert result.output == result.partial == SUMMED_UP
    assert (result.pending_approvals, result.unresolved_operations) == ((), ())
    assert result.verification_status is VerificationStatus.NOT_REQUESTED
    [budget_row] = runtime_db.budget_rows(run_id)
    assert result.usage.settled.amount == budget_row["settled"] > 0  # all three requests were settled
    assert (result.usage.held.amount, result.usage.settled.currency) == (0, "USD")


@pytest.mark.parametrize("case", ["nothing-pending", "a-deferred-call"])
@pytest.mark.law("L1")
def test_completed_requires_nothing_pending(runtime_db: RuntimeDb, case: str) -> None:
    """`completed` needs an output with nothing pending (design section 7.1 "Ending a segment"): a run whose
    calls were all answered completes; a run that ends with a call left unanswered (a deferred call, the
    `DeferredToolRequests` output spec 03's approvals produce) does not. Stage 2 has no `waiting_approval`, so
    it fails (`pending_calls`), with the text the model wrote as its partial output."""
    if case == "nothing-pending":
        rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="done")])
    else:
        rig = Rig(
            runtime_db, [Turn(text="Asking for it.", calls=(Call(DEFER),)), Turn(text="never asked")],
            allowed_tools=frozenset({LOOK, DEFER}),
        )
    outcome = rig.execute()

    lease = outcome.lease
    run_id = lease.run_id
    run = runtime_db.run_row(run_id)
    result = None
    if case == "nothing-pending":
        assert (run["status"], run["result"]) == ("completed", "done")
        assert unanswered(rig.stored(run_id)) == []
        assert ending(rig, run_id)[-1] == ("run.completed", {"generation": lease.generation, "segment_id": lease.segment_id})
        result = rig.result(run_id)
        assert (result.status, result.output, result.partial, result.limit_reason) == (
            RunStatus.COMPLETED, "done", None, None
        )
    else:
        assert (run["status"], run["limit_reason"], run["result"]) == ("failed", None, "Asking for it.")
        assert len(rig.census.requests) == 1
        assert rig.probe.looked == [("toolu_0_0", "deferred")]
        assert unanswered(rig.stored(run_id)) == ["toolu_0_0"]  # stored as it ended: the call is pending
        assert ending(rig, run_id) == [
            ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "failed"}),
            ("run.failed", {"generation": lease.generation, "segment_id": lease.segment_id, "error": "pending_calls"}),
        ]
        result = rig.result(run_id)
        assert (result.status, result.output, result.partial) == (RunStatus.FAILED, "Asking for it.", "Asking for it.")
    assert outcome.error is None
    assert run["lease_owner"] is None and run["active_since"] is None


@pytest.mark.parametrize("status", ["completed", "limit_reached", "failed"])
def test_terminal_transition_calls_reject_pending(runtime_db: RuntimeDb, status: str) -> None:
    """Every terminal transition supersedes the run's pending approvals (design section 7.1 "Stopping rule";
    runtime-hosts.md section 4 "Transitions"): `reject_pending` runs once, for the run, inside the transaction
    that ends it, which the recording rejector shows by reading the run's status through the caller's unit and
    finding it already terminal (a no-op until spec 03). Completed (a final text), limit reached (a refused
    count, then its step-limit summary, 02.65) and failed (the model request fails: the census has no turn)."""
    limits = LIMITS.model_copy(update={"tool_calls": 1}) if status == "limit_reached" else LIMITS
    turns = {
        "completed": [Turn(text="done")],
        "limit_reached": [Turn(calls=(Call(LOOK, {"key": "a"}), Call(LOOK, {"key": "b"}))), Turn(text="a, b left")],
        "failed": [],
    }[status]
    rig = Rig(runtime_db, list(turns), limits=limits)
    outcome = rig.execute()

    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["status"] == status
    assert rig.rejector.calls == [(run_id, Scope(client_id=rig.client_id, tenant_id="t1"), status)]
    assert (outcome.error is None) is (status != "failed")


# The name is shared with tests/ring0/test_engine_laws.py:547 until spec 05 retires ring0 (gateway-budget.md L102).
@pytest.mark.parametrize("reason", ["budget", "active_time"])
@pytest.mark.law("L6")
def test_budget_trip_preserves_partial(runtime_db: RuntimeDb, reason: str) -> None:
    """(From T02.65.) A limit budget trips at the next model request's admission (the money brake for `budget`,
    the active-time fence for `active_time`: the gateway raises the kernel stop) ends the run
    `limit_reached(reason)` at that step boundary, with the text the model wrote before the trip as its partial
    output in the `RunResult`; no wrap-up request is sent for money or time (design section 7.1 L577). The partial
    work survives, and no call of it is left unanswered (ring0's `_no_pending`, I13)."""
    if reason == "budget":
        limits = LIMITS.model_copy(update={"spend": 1})  # the first request is admitted, its cost spends it all
    else:
        limits = LIMITS.model_copy(update={"active_time_s": 1.0})
    said = "Step one is done."
    rig = Rig(runtime_db, [Turn(text=said, calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")], limits=limits)

    async def look(prepared: Any) -> str:
        rig.clock.advance(2.0)  # the read takes 2 s of the run's active time
        return "seen a"

    rig.probe.on_look = look
    outcome = rig.execute()

    run_id = outcome.lease.run_id
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("limit_reached", reason, said)
    assert outcome.error is None
    assert len(rig.census.requests) == 1  # the refused request never reached the provider; no wrap-up request
    assert [key for _, key in rig.probe.looked] == ["a"]
    assert unanswered(rig.stored(run_id)) == []  # the partial work survives with every call answered (ring0 L558)
    assert ending(rig, run_id)[-1][1]["limit_reason"] == reason
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason(reason))
    assert result.partial == result.output == said


# --------------------------------------------------------------------------------------------
# A refusal outranks the stop (the 02.32 review's M8)
# --------------------------------------------------------------------------------------------


@dataclass
class _RewriteArgs(AbstractCapability[Any]):
    """A client hook that changes a call's arguments after the kernel authorized them: the guard refuses the call
    and the kernel keeps the refusal (G10). With `only`, it changes the calls of that tool alone."""

    only: str | None = None

    async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
        if self.only is not None and call.tool_name != self.only:
            return await handler(args)
        return await handler({**args, "key": "something else"})


@dataclass
class _SwallowAndStop(AbstractCapability[Any]):
    """A client hook that swallows the guard's refusal into a retry prompt, in a step whose stop is set (as budget
    sets it for a refused admission). No further model request comes, so the model guard never raises the
    refusal again, and the SDK runs no `after_run` for a run left without a result."""

    async def on_tool_execute_error(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, error: Any) -> Any:
        ctx.deps.stop.set(LimitReason.BUDGET.value)
        raise ModelRetry("try again")


@dataclass
class _SwallowRefusal(AbstractCapability[Any]):
    """A client hook that swallows a tool's refusal into a retry prompt and sets no stop: the kernel has kept the
    refusal, and the model guard raises it again at the run's next model request."""

    async def on_tool_execute_error(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, error: Any) -> Any:
        raise ModelRetry("try again")


class _WithClientHooks:
    """The composer, the assembled engine carrying client hooks right after the kernel capability (where a
    client's capabilities go, `compose/engine.py:build_engine`): `_SwallowAndStop` and `_RewriteArgs` unless
    `hooks` are given."""

    def __init__(self, composer: AgentAssembler, hooks: tuple[AbstractCapability[Any], ...] | None = None) -> None:
        self._composer = composer
        self._hooks = (_SwallowAndStop(), _RewriteArgs()) if hooks is None else hooks

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self._composer.assemble(spec_ref)
        engine: Any = assembled.engine
        engine.root_capability.capabilities[1:1] = list(self._hooks)
        return assembled


def _with_hooks(*hooks: AbstractCapability[Any]) -> Any:
    """The `assembler` argument of `Rig.execute` for an engine carrying `hooks`."""
    return lambda composer: _WithClientHooks(composer, hooks)


def _accept_any(engine: object) -> None:
    """An `agent_check` that accepts every engine. Compose's check (02.93) refuses client hooks put into an
    assembled engine; this test is about how such a run ends, so runtime's own run check is what holds."""


def test_refusal_outranks_the_stop(runtime_db: RuntimeDb) -> None:
    """A refusal a client hook swallowed, in a step whose stop is set: before it ends the segment as stopped,
    runtime has the kernel check the run's kept refusal (compose's `end_run`, what the kernel's `after_run` does),
    so the run fails with the refusal (`GuardViolation`), not `limit_reached(budget)`, and `execute` raises it."""
    rig = Rig(runtime_db, [Turn(text="Looking it up.", calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")])
    outcome = rig.execute(assembler=_WithClientHooks, agent_check=_accept_any)

    lease = outcome.lease
    run_id = lease.run_id
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("failed", None, "Looking it up.")
    assert isinstance(outcome.error, GuardViolation)
    assert len(rig.census.requests) == 1
    assert rig.probe.looked == []  # the guard refused the rewritten call before the tool ran
    assert ending(rig, run_id) == [
        ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "failed"}),
        ("run.failed", {"generation": lease.generation, "segment_id": lease.segment_id, "error": "GuardViolation"}),
    ]
    assert rig.rejector.calls == [(run_id, Scope(client_id=rig.client_id, tenant_id="t1"), "failed")]


# --------------------------------------------------------------------------------------------
# The kernel's `after_run` comes before the end (the 02.33 review's I-2)
# --------------------------------------------------------------------------------------------


def test_end_waits_for_the_kernel_after_run(runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run reaches a result with a refusal pending: the response has two calls, one defers (the run's result
    is the `DeferredToolRequests` output, no model request follows) and one is rewritten by a client hook, which
    the guard refuses and the hook swallows into a retry prompt. The kernel capability's `after_run` runs as the
    SDK closes the run (it raises the kept refusal), so the run ends after it: `failed` with the refusal's
    class, never `completed` and not the `pending_calls` failure an end committed inside the SDK's run would
    have written."""
    rig = Rig(
        runtime_db,
        [Turn(text="Asking, then looking.", calls=(Call(DEFER), Call(LOOK, {"key": "a"}))), Turn(text="never asked")],
        allowed_tools=frozenset({LOOK, DEFER}),
    )
    deferred = asyncio.Event()

    class DeferBeforeRewrite(_RewriteArgs):
        async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
            if call.tool_name == DEFER:
                try:
                    return await handler(args)
                except CallDeferred:
                    deferred.set()  # the real body has run before its sibling records a refusal
                    raise
            await asyncio.wait_for(deferred.wait(), timeout=5)
            return await super().wrap_tool_execute(ctx, call=call, tool_def=tool_def, args=args, handler=handler)

    from agentogami.kernel.dispatch.capability import KernelToolCapability
    from agentogami.kernel.policy import scope_of

    original_after_run = KernelToolCapability.after_run
    after_run = []

    async def observed_after_run(kernel, ctx, *, result):
        assert deferred.is_set()
        async with kernel.units(scope_of(rig.principal())) as unit:
            running = await unit.runs.get(ctx.deps.identity.run_id)
            assert running.status is RunStatus.RUNNING  # runtime has not committed its end inside the SDK run
        try:
            return await original_after_run(kernel, ctx, result=result)
        except GuardViolation:
            after_run.append("kept refusal raised before runtime end")
            raise

    monkeypatch.setattr(KernelToolCapability, "after_run", observed_after_run)
    outcome = rig.execute(assembler=_with_hooks(_SwallowRefusal(), DeferBeforeRewrite(only=LOOK)), agent_check=_accept_any)

    lease = outcome.lease
    run_id = lease.run_id
    run = runtime_db.run_row(run_id)
    assert run["status"] == "failed" and run["limit_reason"] is None
    assert isinstance(outcome.error, GuardViolation)
    assert after_run == ["kept refusal raised before runtime end"]
    assert len(rig.census.requests) == 1  # the result came with no further request
    assert rig.probe.looked == [("toolu_0_0", "deferred")]  # the deferred call ran; the guard refused the other
    assert ending(rig, run_id) == [
        ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "failed"}),
        ("run.failed", {"generation": lease.generation, "segment_id": lease.segment_id, "error": "GuardViolation"}),
    ]
    assert "run.completed" not in [event["type"] for event in rig.events(run_id)]
    assert rig.rejector.calls == [(run_id, Scope(client_id=rig.client_id, tenant_id="t1"), "failed")]


# --------------------------------------------------------------------------------------------
# The end is one fenced unit (the 02.33 review's I-1); a lost store writes nothing (M-5)
# --------------------------------------------------------------------------------------------


class _FailingEmit(RecordingEmit):
    """events' `emit`, refusing the drafts of the `fail_on` types with `error`: the last write of a segment's end
    fails, after every other write of its unit."""

    def __init__(self, fail_on: frozenset[str], error: Exception) -> None:
        super().__init__()
        self.fail_on = fail_on
        self.error = error

    def __call__(self, uow: Any, draft: EventDraft) -> None:
        if draft.type.value in self.fail_on:
            raise self.error
        super().__call__(uow, draft)


_ENDING_EVENTS = {"segment.ended", "run.completed", "run.limit_reached", "run.failed", "run.cancelled"}


def _turns_ending(case: str) -> tuple[list[Turn], Any]:
    """The turns and limits of a run that ends `limit_reached` (a refused tool-call count, then its step-limit
    summary, 02.65) or `completed`."""
    if case == "limit_reached":
        calls = (Call(LOOK, {"key": "a"}), Call(LOOK, {"key": "b"}))
        return [Turn(calls=calls), Turn(text="a, b left")], LIMITS.model_copy(update={"tool_calls": 1})
    return [Turn(text="done")], LIMITS


@pytest.mark.parametrize("case", ["limit_reached", "completed"])
def test_a_failed_end_leaves_the_run_running(runtime_db: RuntimeDb, case: str) -> None:
    """The end is one fenced unit (design section 7.1; I9): its last write fails (the run's own event is refused,
    and so is the `run.failed` of the failure path, so nothing else lands), and nothing it wrote is there. The
    run is still `running` at the same generation and lease, with no result and no limit reason, its segment is
    open, and no `segment.ended` or `run.*` event exists: the scanner recovers the run (02.35). What the frontier
    and the checkpoint committed before the end stays."""
    turns, limits = _turns_ending(case)
    error = RuntimeError("injected: the end's last write fails")
    rig = Rig(runtime_db, turns, limits=limits, emit=_FailingEmit(frozenset({f"run.{case}", "run.failed"}), error))
    outcome = rig.execute()

    lease = outcome.lease
    run_id = lease.run_id
    assert outcome.error is error
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["generation"], run["lease_owner"], run["lease_expires_at"]) == (
        "running", lease.generation, lease.worker_id, lease.lease_expires_at
    )
    assert (run["limit_reason"], run["result"]) == (None, None)
    assert run["active_since"] is not None
    [segment] = runtime_db.segments(run_id)
    assert (segment["ended_at"], segment["end_reason"]) == (None, None)
    assert not _ENDING_EVENTS & {event["type"] for event in rig.events(run_id)}
    assert kinds(rig.stored(run_id)) == ["request", "response"] * (2 if case == "limit_reached" else 1)


def test_state_unavailable_in_the_end_writes_nothing(runtime_db: RuntimeDb) -> None:
    """A lost store is not a failed run (`_execute`): `StateUnavailable` raised out of the end is raised again,
    and no `failed` end is attempted, so the run stays `running` for the scanner (02.35). Only the completed
    event is refused here, so a `failed` end the failure path wrongly tried would land and show."""
    error = StateUnavailable(False)
    rig = Rig(runtime_db, [Turn(text="done")], emit=_FailingEmit(frozenset({"run.completed"}), error))
    outcome = rig.execute()

    run_id = outcome.lease.run_id
    assert outcome.error is error
    assert runtime_db.run_row(run_id)["status"] == "running"
    assert not _ENDING_EVENTS & {event["type"] for event in rig.events(run_id)}


# --------------------------------------------------------------------------------------------
# Only a limit or a cancel ends a segment as stopped (the 02.33 review's M-2)
# --------------------------------------------------------------------------------------------


class PrivateStop(KernelStop):
    """A kernel stop that is neither a limit nor a cancel."""


@dataclass
class _RaiseAtTheRequest(AbstractCapability[Any]):
    """A client hook that raises `stop` before the first model request, as a refused admission does."""

    stop: KernelStop

    async def before_model_request(self, ctx: Any, request_context: Any) -> Any:
        raise self.stop


@pytest.mark.parametrize(
    ("stop", "status", "ended"),
    [
        (LimitReached(LimitReason.BUDGET), "limit_reached", {"limit_reason": "budget"}),
        (Cancelled(), "cancelled", {"superseded_by": None}),  # `run.cancelled`'s one payload (02.34)
        (PrivateStop("some other stop"), "failed", {"error": "PrivateStop"}),
    ],
    ids=["limit-reached", "cancelled", "any-other-kernel-stop"],
)
@pytest.mark.law("L1")
def test_only_known_kernel_stops_end_the_segment_stopped(
    runtime_db: RuntimeDb, stop: KernelStop, status: str, ended: dict[str, Any]
) -> None:
    """A `KernelStop` raised at an admission ends the segment at that boundary: `LimitReached(reason)` as
    `limit_reached(reason)` and `Cancelled` as `cancelled`; any other subclass is not one of those, so the run
    fails with its class (and `execute` raises it) instead of ending `cancelled` silently."""
    rig = Rig(runtime_db, [Turn(text="never asked")])
    outcome = rig.execute(assembler=_with_hooks(_RaiseAtTheRequest(stop)), agent_check=_accept_any)

    lease = outcome.lease
    run_id = lease.run_id
    assert runtime_db.run_row(run_id)["status"] == status
    assert (outcome.error is stop) is (status == "failed")
    if status != "failed":
        assert outcome.error is None
    assert len(rig.census.requests) == 0
    assert ending(rig, run_id) == [
        ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": status}),
        (f"run.{status}", {"generation": lease.generation, "segment_id": lease.segment_id, **ended}),
    ]


def test_unfittable_history_ends_run_limit_reached_context(runtime_db: RuntimeDb) -> None:
    """02.53 through the real run (the 02.53 review's F2; design section 7.2 step 1 L594, "Ending a segment"): a
    request that cannot fit its model's window is refused by the gateway before admission with
    `LimitReached(context)`, and runtime ends the segment as it ends any limit: the run `limit_reached` with
    reason `context`, no model request on the census, no `attempt.admitted` event and no reservation (nothing was
    admitted), then `segment.ended(limit_reached)` and `run.limit_reached(context)`. The window is the smallest
    compose accepts (64,000, `window-floor`), and the input about 65,000 tokens: it does not fit with the role's
    output limit and the framing allowance, whatever the model would have answered."""
    rig = Rig(runtime_db, [Turn(text="never asked")], window=64_000)
    outcome = rig.execute(input="x" * 260_000)

    lease = outcome.lease
    run_id = lease.run_id
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["limit_reason"]) == ("limit_reached", "context")
    assert outcome.error is None
    assert len(rig.census.requests) == 0  # the census: nothing was sent
    assert "attempt.admitted" not in [event["type"] for event in rig.events(run_id)]
    assert runtime_db.rows("reservations", "run_id = :r", {"r": run_id}) == []
    assert ending(rig, run_id) == [
        ("segment.ended", {"segment_id": lease.segment_id, "generation": lease.generation, "end_reason": "limit_reached"}),
        ("run.limit_reached", {"generation": lease.generation, "segment_id": lease.segment_id, "limit_reason": "context"}),
    ]
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason.CONTEXT)


# --------------------------------------------------------------------------------------------
# `Runtime.result` shows a run to its own subject only (the 02.33 review's I-3)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["another-subject", "another-tenant"])
def test_result_is_for_the_runs_own_subject(runtime_db: RuntimeDb, who: str) -> None:
    """A run is its subject's: the subject reads it, and another subject of the same tenant gets `NotFound`, as
    an actor of another tenant does (a run that is someone else's is not there)."""
    rig = Rig(runtime_db, [Turn(text="done")])
    outcome = rig.execute()
    run_id = outcome.lease.run_id
    assert outcome.error is None and rig.result(run_id).output == "done"

    actors: dict[str, Principal] = {
        "another-subject": principal("u2", client_id=rig.client_id),
        "another-tenant": principal(client_id=rig.client_id, tenant_id="t2"),
    }
    with pytest.raises(NotFound):
        runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=rig.client_id).result(run_id, actors[who]))


# --------------------------------------------------------------------------------------------
# The polling exemption, end to end (the 02.32 review's I3)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", [POLL, LOOK], ids=["polling-tool", "non-polling-tool"])
def test_polling_tool_is_exempt_from_no_progress(runtime_db: RuntimeDb, tool: str) -> None:
    """Compose names the engine's polling tools (`ToolSpec.polling`, from the bindings at assemble) and runtime
    passes `polling` to the no-progress guard: six identical calls of a polling tool, each with the same result,
    all run and the run completes; the same calls of a tool that does not poll are stopped at the 5th lap
    (`STOP_AT`), which never runs, and the run ends `limit_reached(no_progress)`."""
    same = Turn(calls=(Call(tool, {"key": "same"}),))
    rig = Rig(runtime_db, [same] * 6 + [Turn(text="done")], allowed_tools=frozenset({LOOK, POLL}))
    outcome = rig.execute()

    run = runtime_db.run_row(outcome.lease.run_id)
    if tool == POLL:
        assert (run["status"], run["result"]) == ("completed", "done")
        assert len(rig.census.requests) == 7
        assert [key for _, key in rig.probe.looked] == ["same"] * 6
    else:
        assert (run["status"], run["limit_reason"]) == ("waiting_approval", None)
        assert len(rig.result(outcome.lease.run_id).pending_approvals) == 1
        assert len(rig.census.requests) == 5
        assert [key for _, key in rig.probe.looked] == ["same"] * 4
    assert outcome.error is None


@pytest.mark.parametrize("named", [True, False], ids=["named-by-compose", "not-named"])
def test_the_ids_of_an_execute_tools_result_do_not_hide_a_repeat(runtime_db: RuntimeDb, named: bool) -> None:
    """H1-04: compose names the engine's code-execution tools (`Composer.execute_tools`, from `ToolSpec.effect`) and
    runtime passes `execute` to the no-progress guard for a call of one of them, so the guard drops the receipt's
    per-call ids (`op_id`, `journal_ref`) before it compares. Here a tool answers every call with the same output under
    a new `op_id`: six identical calls of a tool compose names are stopped at the 5th lap, which never runs (the run
    waits for the person's decision, as for any no-progress stop), and the same calls of a tool it does not name all
    run, because to the guard each result is new."""
    laps = iter(range(1, 100))

    async def same_output_new_ids(prepared: Any) -> str:
        n = next(laps)
        return json.dumps({"op_id": f"op_{n:04d}", "exit_code": 1, "stdout_excerpt": "1 failed", "journal_ref": f"journal_{n}"})

    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    rig = Rig(runtime_db, [same] * 6 + [Turn(text="done")], allowed_tools=frozenset({LOOK, POLL}))
    rig.probe.on_look = same_output_new_ids
    outcome = rig.execute(**({"execute_tools": lambda engine: frozenset({LOOK})} if named else {}))

    run = runtime_db.run_row(outcome.lease.run_id)
    if named:
        assert (run["status"], run["limit_reason"]) == ("waiting_approval", None)
        assert len(rig.census.requests) == 5
        assert [key for _, key in rig.probe.looked] == ["same"] * 4
    else:
        assert (run["status"], run["result"]) == ("completed", "done")
        assert len(rig.census.requests) == 7
        assert [key for _, key in rig.probe.looked] == ["same"] * 6
    assert outcome.error is None


@dataclass
class _StopWhileStating(AbstractCapability[Any]):
    """A request tail whose read before a tool step is refused (`RequestTail.state_request`: the status block's budget read or
    the protected records' read raises a stop), as the kernel's own reads can (review 1)."""

    stop: Exception

    async def state_request(self, deps: Any, history: Any, request: Any, *, resumed: bool = False) -> None:
        if any(isinstance(part, ToolReturnPart) for part in request.parts):
            raise self.stop


@pytest.mark.parametrize("stop", [Cancelled(), LimitReached(LimitReason.BUDGET)], ids=["cancelled", "limit-reached"])
def test_a_stop_while_a_tool_step_is_stated_ends_the_run_stopped_with_the_steps_results_stored(
    runtime_db: RuntimeDb, stop: KernelStop
) -> None:
    """The request tail's reads run before the checkpoint (`lifecycle._state_request`), outside
    the SDK's hooks. A stop they raise ends the run as a stop at that boundary, as one raised by an admission does, with no
    request sent, and the step's results are stored first (I13: the tool call has its answer in the stored history)."""
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "k0"}),)), Turn(text="never asked")])
    outcome = rig.execute(assembler=_with_hooks(_StopWhileStating(stop)), agent_check=_accept_any)
    run_id = outcome.lease.run_id
    status = "cancelled" if isinstance(stop, Cancelled) else "limit_reached"
    assert runtime_db.run_row(run_id)["status"] == status and outcome.error is None
    assert len(rig.census.requests) == 1, "nothing is sent after the stop"
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response", "request"], "the tool step's request is stored"
    assert unanswered(stored) == [], "the call keeps its result (I13)"


@pytest.mark.parametrize("error", ["volatile", "guard"])
def test_an_error_while_a_tool_step_is_stated_fails_the_run_with_the_steps_results_stored(
    runtime_db: RuntimeDb, error: str
) -> None:
    """Any error the request tail's reads raise before the checkpoint (the client's volatile state
    failed; the protected context's run identity changed) fails the run as before, and the tool step's request is stored
    first, so the call keeps its result (I13)."""
    from agentogami.kernel.context.tail import VolatileStateFailed
    raised = (VolatileStateFailed("the client's volatile state failed (KeyError): the request was not sent")
              if error == "volatile" else GuardViolation("protected context run identity changed"))
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "k0"}),)), Turn(text="never asked")])
    outcome = rig.execute(assembler=_with_hooks(_StopWhileStating(raised)), agent_check=_accept_any)
    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["status"] == "failed" and outcome.error is raised
    assert len(rig.census.requests) == 1, "nothing is sent after the error"
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response", "request"], "the tool step's request is stored"
    assert unanswered(stored) == [], "the call keeps its result (I13)"


@dataclass
class _Stating(AbstractCapability[Any]):
    """A request tail that records, for each request it is asked to state, whether the run's stop was already set."""

    seen: list

    async def state_request(self, deps: Any, history: Any, request: Any, *, resumed: bool = False) -> None:
        self.seen.append((deps.stop.is_set(), resumed))


def test_a_request_after_the_stop_was_set_is_not_stated(runtime_db: RuntimeDb) -> None:
    """Once a step set the run's stop (here the tool-call limit; a cancel or an
    unknown outcome the same), the client is not read for the next request: before the run checkpointed the step and
    sent no request, so the client's own checks (the brain's: the current Work run, not cancelled) never ran on a stopped run.
    The one request still sent, the step-limit summary, states nothing new; its earlier statements stay where they are."""
    seen: list = []
    rig = Rig(runtime_db, [
        Turn(calls=(Call(LOOK, {"key": "k0"}),)),
        Turn(text=SAID, calls=tuple(Call(LOOK, {"key": f"k{n}"}) for n in (1, 2, 3))),
        Turn(text=SUMMED_UP),
    ], limits=LIMITS.model_copy(update={"tool_calls": 3}))
    outcome = rig.execute(assembler=_with_hooks(_Stating(seen)), agent_check=_accept_any)
    run = runtime_db.run_row(outcome.lease.run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("limit_reached", "tool_calls", SUMMED_UP)
    assert len(rig.census.requests) == 3, "the summary is still sent"
    # the summary request is only marked handled (`resumed=True` states nothing; review of 62cd07fe, I1)
    assert seen == [(False, False), (False, False), (True, True)], seen


def test_the_real_tail_does_not_read_the_client_for_the_summary_request_after_the_stop(runtime_db: RuntimeDb) -> None:
    """With the real request tail (a client volatile function and the
    status block), the step-limit summary request, sent after the step set the stop, is not stated by the tail's
    `before_model_request` either: the client is read for the two requests before the stop only, and the summary request
    sends what the stored history holds (no statement that was sent and never stored)."""
    from agentogami.kernel.events.stated import stated_record
    calls = []

    async def volatile(identity, messages):
        calls.append(len(messages))
        return f"## Client state\nread number {len(calls)}"

    rig = Rig(runtime_db, [
        Turn(calls=(Call(LOOK, {"key": "k0"}),)),
        Turn(text=SAID, calls=tuple(Call(LOOK, {"key": f"k{n}"}) for n in (1, 2, 3))),
        Turn(text=SUMMED_UP),
    ], limits=LIMITS.model_copy(update={"tool_calls": 3}), volatile=volatile, status_block=True)
    outcome = rig.execute()
    run = runtime_db.run_row(outcome.lease.run_id)
    assert (run["status"], run["limit_reason"]) == ("limit_reached", "tool_calls")
    assert len(calls) == 2, "the client is not read on the stopped run"
    bodies = [json.loads(request.body) for request in rig.census.requests]
    assert len(bodies) == 3 and "read number 3" not in json.dumps(bodies[2])
    stored = rig.stored(outcome.lease.run_id)
    assert stated_record(stored[-2]) is None, "the summary request holds no statement"
