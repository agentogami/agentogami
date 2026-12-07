"""Real lifecycle barriers for assistant acceptance (02.01b; design I9/I10).

The runtime methods are only observed/paused; each attempted write calls its
original method with the old execution's captured SDK objects and holder.

Scenario patterns: agentogami@ad72297 tests/kernel/runtime/test_runtime_fence.py,
test_runtime_cancel.py and tests/kernel/budget/test_a4_limits.py. Bounded barriers
and finally cleanup follow hermes-agent@0a374d167
tests/e2e/core/kanban/test_kanban_worker_sigkill.py:_drive (104-132) and
tests/conformance/persistence/_harness.py:kill9_and_reap; A6 keeps our existing
cross-platform kill harness. reference's owner-qualified claim pattern
backend/app/repositories/mcp_approval_repo.py:claim_pending (122-149) at
bc909070 informed the stale-holder evidence; neither benchmark store is run.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import httpx

from agentogami.contracts import Cost, ReservationPurpose, RunStatus
from agentogami.testing.census import CensusTransport, Text, model_census
from agentogami.testing.census import ToolCall
from agentogami.kernel.state import tables
from sqlalchemy import select


async def events_of(kernel: Any, run_id: str) -> list[Any]:
    async with kernel.host.engine.connect() as connection:
        return list((await connection.execute(select(tables.outbox_events).where(
            tables.outbox_events.c.run_id == run_id,
        ).order_by(tables.outbox_events.c.seq))).mappings())


async def cancel_during(harness: Any, kernel: Any, during: str) -> dict[str, Any]:
    from agentogami.testing.reference.processors import READ_HOOK
    started: list[Any] = []
    finished: list[Any] = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(action: Any) -> str:
        started.append(action.prepared.call_key)
        entered.set()
        try:
            await asyncio.wait_for(release.wait(), 20)
            return "read complete"
        finally:
            finished.append(action.prepared.call_key)

    token = READ_HOOK.set(read)
    task = None
    try:
        run_id = await harness._admit(kernel, "read then continue", (), None)
        replies = [ToolCall("context_read", {}, text="A partial report."), Text("must not be requested")]
        transport = PausedTransport(replies) if during == "model_stream" else CensusTransport("anthropic", replies)
        harness._transports[run_id] = transport
        [lease] = await kernel.runtime.claim("cancellable-holder", 1)
        task = asyncio.create_task(kernel.runtime.execute(lease))
        barrier = transport.entered if during == "model_stream" else entered
        await asyncio.wait_for(barrier.wait(), 15)
        await kernel.runtime.cancel(run_id, harness.principal)
        done, _ = await asyncio.wait({task}, timeout=15)
        assert done, "cancelled execution did not end"
        assert task.cancelled(), task.exception()
        return {"result": await kernel.runtime.result(run_id, harness.principal),
                "events": await events_of(kernel, run_id), "started": started, "finished": finished,
                "census": await model_census(kernel.host.units, lease.scope, run_id, transport)}
    finally:
        release.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        READ_HOOK.reset(token)


async def database_outage(harness: Any, kernel: Any, proxy: Any, at: str) -> dict[str, Any]:
    """Disconnect only this host's scoped PgOutage proxy; never touch Postgres."""
    from agentogami.testing.reference.processors import READ_HOOK
    from agentogami.contracts import StateUnavailable
    if at in ("read", "pre_frontier"):
        return await _frontier_outage(harness, kernel, proxy, at)
    if at not in ("start", "model", "interrupted_read"):
        raise ValueError(f"unknown database outage phase: {at}")
    observed: dict[str, Any] = {}
    if at == "start":
        proxy.cut()
        try:
            async with harness.api_client(kernel) as client:
                response = await client.post("/api/sessions/outage/runs", json={"input": "hello", "request_key": "down"})
            observed["response"] = response
        finally:
            proxy.restore()
        return observed

    run_id = await harness._admit(kernel, "read two records", (), None)
    transport = CensusTransport("anthropic", [ToolCall("context_read", {"key": "one"}, text="First section."),
                                               ToolCall("context_read", {"key": "two"}), Text("Recovered.")])
    harness._transports[run_id] = transport
    [lease] = await kernel.runtime.claim("outage-holder", 1)
    original = kernel.budget.scope_keys
    reads: list[Any] = []

    def cut_keys(*args: Any, **kwargs: Any) -> Any:
        proxy.cut()
        return original(*args, **kwargs)

    async def read(action: Any) -> str:
        reads.append(action.prepared.call_key)
        if len(reads) == 1:
            proxy.cut()
        return "read complete"

    token = READ_HOOK.set(read)
    if at == "model":
        kernel.budget.scope_keys = cut_keys
    try:
        try:
            try:
                await asyncio.wait_for(kernel.runtime.execute(lease), 20)
            except StateUnavailable as error:
                observed["error"] = error
            observed["reads_at_stop"] = list(reads)
        finally:
            proxy.restore()
            kernel.budget.scope_keys = original
        observed["result"] = await kernel.runtime.result(run_id, harness.principal)
        observed["census"] = await model_census(kernel.host.units, lease.scope, run_id, transport)
        observed["events"] = await events_of(kernel, run_id)
        harness.clock.advance(31)
        observed["recovered"] = await kernel.runtime.recover(run_id)
        if at == "interrupted_read":
            await kernel.runtime.resume(run_id, harness.principal)
            observed["resumed"] = await harness._to_the_end(kernel, run_id)
            observed["reads_after_resume"] = list(reads)
        return observed
    finally:
        READ_HOOK.reset(token)


async def _frontier_outage(harness: Any, kernel: Any, proxy: Any, at: str) -> dict[str, Any]:
    """Observe the real frontier, then disconnect before dispatch's scoped lookup.

    Like the existing stale-holder barrier, the wrapper always calls the original
    lifecycle method. It never supplies a tool result, lookup or admission decision.
    The pre-frontier leg covers state-events section 6 separately.
    """
    from agentogami.contracts import StateUnavailable
    from agentogami.testing.census.tools import Minted, Redeemed
    from agentogami.testing.reference.processors import READ_HOOK

    reads: list[Any] = []
    observed: dict[str, Any] = {"admission_reached": False, "database_unavailable": False}
    runtime = kernel.runtime
    target = runtime.default
    original_frontier = target._frontier
    admissions: list[Any] = []

    async def read(action: Any) -> str:
        reads.append(action.prepared.call_key)
        harness.census.ran("context_read", action)
        return "read complete"

    async def stored(run_id: str) -> dict[str, Any]:
        async with kernel.host.engine.connect() as connection:
            calls = list((await connection.execute(select(tables.message_tool_calls).where(
                tables.message_tool_calls.c.run_id == run_id,
            ))).mappings())
            responses = list((await connection.execute(select(tables.messages).where(
                tables.messages.c.run_id == run_id,
                tables.messages.c.payload["kind"].astext == "response",
            ))).mappings())
        return {"calls_at_stop": [(row["tool_name"], row["tool_call_id"]) for row in calls],
                "call_message_idx": calls[0]["message_idx"] if calls else None,
                "responses_at_stop": responses}

    async def frontier(step: Any, agent_run: Any, response: Any, deps: Any) -> None:
        # This capability is the actual SDK run's outermost governed dispatch.
        capability = agent_run.ctx.deps.root_capability.capabilities[0]
        original_admit = capability._admit
        original_lookup = capability.replay_lookup
        assert original_lookup is not None

        class ObservedLookup:
            async def lookup(self, scope: Any, call_key: Any) -> Any:
                # 03.02's authentic scoped lookup precedes READ admission. Keep
                # its inputs and error unchanged, including the exact stopped call.
                observed["replay_lookup_call_key"] = call_key
                observed["replay_lookup_scope"] = (scope.client_id, scope.tenant_id)
                observed["replay_lookup_after_frontier"] = observed["frontier_committed"]
                try:
                    return await original_lookup.lookup(scope, call_key)
                except StateUnavailable as error:
                    observed["replay_lookup_error"] = error
                    raise

        async def admit(*args: Any, **kwargs: Any) -> Any:
            observed["admission_reached"] = True
            return await original_admit(*args, **kwargs)

        capability._admit = admit
        capability.replay_lookup = ObservedLookup()
        admissions.append((capability, original_admit, original_lookup))
        observed["call_id"] = response.tool_calls[0].tool_call_id
        if at == "read":
            await original_frontier(step, agent_run, response, deps)
        snapshot = await stored(step.lease.run_id)
        observed.update(snapshot)
        observed["frontier_committed"] = bool(snapshot["responses_at_stop"] and snapshot["calls_at_stop"])
        proxy.cut()
        # A fresh real unit proves the database is unavailable at this boundary.
        try:
            async with kernel.host.units(step.lease.scope) as uow:
                await uow.session.execute(select(1))
        except StateUnavailable:
            observed["database_unavailable"] = True
        if at == "pre_frontier":
            await original_frontier(step, agent_run, response, deps)

    token = READ_HOOK.set(read)
    try:
        # Same catalog, tool, SDK and dispatch path, without the fault: the body
        # and both token boundaries must really execute before testing refusal.
        healthy_id = await harness._admit(kernel, "healthy read", (), None)
        harness._transports[healthy_id] = CensusTransport("anthropic", [ToolCall("context_read", {}), Text("Healthy.")])
        [healthy_lease] = await runtime.claim("healthy-read-holder", 1)
        census_start = len(harness.census.events)
        await asyncio.wait_for(runtime.execute(healthy_lease), 20)
        observed["healthy"] = await runtime.result(healthy_id, harness.principal)
        observed["healthy_reads"] = list(reads)
        healthy_events = harness.census.events[census_start:]
        observed["healthy_minted"] = [event for event in healthy_events if isinstance(event, Minted)]
        observed["healthy_redeemed"] = [event for event in healthy_events if isinstance(event, Redeemed)]
        reads.clear()

        run_id = await harness._admit(kernel, "read after frontier", (), None)
        replies = [ToolCall("context_read", {}, text="First section.")]
        if at == "pre_frontier":
            replies.append(ToolCall("context_read", {}))
        transport = CensusTransport("anthropic", [*replies, Text("Recovered.")])
        harness._transports[run_id] = transport
        [lease] = await runtime.claim("frontier-outage-holder", 1)
        assert await runtime._for_run(run_id, lease.scope) is target
        census_start = len(harness.census.events)
        target._frontier = frontier
        try:
            try:
                await asyncio.wait_for(runtime.execute(lease), 20)
            except StateUnavailable as error:
                observed["error"] = error
            observed["reads_at_stop"] = list(reads)
            fault_events = harness.census.events[census_start:]
            observed["minted_at_stop"] = [event for event in fault_events if isinstance(event, Minted)]
            observed["redeemed_at_stop"] = [event for event in fault_events if isinstance(event, Redeemed)]
        finally:
            proxy.restore()
            target._frontier = original_frontier
            for capability, original_admit, original_lookup in admissions:
                capability._admit = original_admit
                capability.replay_lookup = original_lookup
        # Query again after restoration: these are committed rows, not just SDK
        # objects observed by the wrapper before the fault.
        observed.update(await stored(run_id))
        observed["result"] = await runtime.result(run_id, harness.principal)
        observed["census"] = await model_census(kernel.host.units, lease.scope, run_id, transport)
        observed["events"] = await events_of(kernel, run_id)
        harness.clock.advance(31)
        observed["recovered"] = await runtime.recover(run_id)
        await runtime.resume(run_id, harness.principal)
        observed["resumed"] = await harness._to_the_end(kernel, run_id)
        observed["reads_after_resume"] = list(reads)
        return observed
    finally:
        proxy.restore()
        target._frontier = original_frontier
        for capability, original_admit, original_lookup in admissions:
            capability._admit = original_admit
            capability.replay_lookup = original_lookup
        READ_HOOK.reset(token)


async def exporter_outage(harness: Any, kernel: Any, read_call: Any) -> dict[str, Any]:
    from agentogami.testing.fakes.exporter import FaultExporter
    exporter = FaultExporter("raise", "hang")
    original, timeout = kernel.relay._exporter, kernel.relay._export_timeout_s
    kernel.relay._exporter, kernel.relay._export_timeout_s = exporter, 0.05
    try:
        run_id = await harness._admit(kernel, "read the record", (read_call,), None)
        result = await harness._to_the_end(kernel, run_id)
        # Force both faults on real stored batches, independently of the relay's
        # periodic schedule. Its advisory lock serializes this with the host task.
        async def faults() -> None:
            while len(exporter.attempts) < 2 or exporter.hanging:
                await kernel.relay.run_once()
                await asyncio.sleep(0)
        await asyncio.wait_for(faults(), 15)
        before = await events_of(kernel, run_id)
        exporter.recover()

        async def delivered() -> None:
            while len(exporter.delivered_for(run_id)) < len(before):
                await kernel.relay.run_once()
                await asyncio.sleep(0)
        await asyncio.wait_for(delivered(), 15)
        return {"result": result, "before": before, "after": await events_of(kernel, run_id),
                "modes": [mode for mode, batch in exporter.attempts],
                "delivered": exporter.delivered_for(run_id)}
    finally:
        kernel.relay._exporter, kernel.relay._export_timeout_s = original, timeout


class PausedBody(httpx.AsyncByteStream):
    def __init__(self, body: httpx.AsyncByteStream, entered: asyncio.Event, release: asyncio.Event) -> None:
        self.body, self.entered, self.release = body, entered, release

    async def __aiter__(self):
        n = 0
        async for data in self.body:
            yield data
            n += 1
            if n == 4:
                self.entered.set()
                await asyncio.wait_for(self.release.wait(), 20)

    async def aclose(self) -> None:
        await self.body.aclose()


class PausedTransport(CensusTransport):
    def __init__(self, replies: list[Any]) -> None:
        super().__init__("anthropic", replies)
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        response.stream = PausedBody(response.stream, self.entered, self.release)
        return response


async def stale_holder(harness: Any, kernel: Any) -> dict[str, Any]:
    """A stream in flight loses its lease; every real old-holder write is tried.

    Ordering: checkpoint commits -> model admitted -> stream parks -> lease
    expires -> recover increments generation -> resume and new claim -> old
    response settles -> old frontier/checkpoint/admit/end are fenced.
    """
    run_id = await harness._admit(kernel, "hold the model stream", (), None)
    transport = PausedTransport([Text("a real delayed response " * 12)])
    harness._transports[run_id] = transport
    runtime = kernel.runtime
    [old] = await runtime.claim("old-holder", 1)
    target = runtime.default
    assert await runtime._for_run(run_id, old.scope) is target
    original_checkpoint, original_frontier = target._checkpoint, target._frontier
    checkpoint: list[Any] = []
    frontier: list[Any] = []
    reached, release = asyncio.Event(), asyncio.Event()

    async def capture_checkpoint(*args: Any, **kwargs: Any) -> Any:
        result = await original_checkpoint(*args, **kwargs)
        checkpoint[:] = args
        return result

    async def capture_frontier(*args: Any, **kwargs: Any) -> Any:
        frontier[:] = args
        reached.set()
        await asyncio.wait_for(release.wait(), 20)
        return await original_frontier(*args, **kwargs)

    target._checkpoint, target._frontier = capture_checkpoint, capture_frontier
    task = asyncio.create_task(runtime.execute(old))
    observed: dict[str, Any] = {"run_id": run_id, "old": old}
    try:
        await asyncio.wait_for(transport.entered.wait(), 15)
        before = await model_census(kernel.host.units, old.scope, run_id, transport)
        observed["held_before"] = before.attempts[0].held
        harness.clock.advance(31)
        observed["recovered"] = await runtime.recover(run_id)
        await runtime.resume(run_id, harness.principal)
        [new] = await runtime.claim("new-holder", 1)
        observed["new"] = new
        transport.release.set()
        await asyncio.wait_for(reached.wait(), 15)
        step, agent_run, response, deps = frontier

        async def admit() -> None:
            async with kernel.host.units(old.scope) as uow:
                await kernel.budget.admit(uow, f"forbidden-{uuid4().hex}",
                                          kernel.budget.scope_keys(deps.identity),
                                          Cost(amount=1, currency=kernel.spec.budget.currency),
                                          ReservationPurpose.MAIN, fence=old.fence, segment_id=old.segment_id)

        for name, operation in (
            ("persist_frontier", lambda: original_frontier(*frontier)),
            ("admit_attempt", admit),
            ("checkpoint", lambda: original_checkpoint(*checkpoint)),
            ("complete", lambda: runtime._end(step, RunStatus.COMPLETED, "stale completion")),
        ):
            try:
                await operation()
            except Exception as error:
                observed[name] = error
        observed["census"] = await model_census(kernel.host.units, old.scope, run_id, transport)
        observed["status"] = (await runtime.inspect(run_id, harness.operator)).run.status
        return observed
    finally:
        release.set()
        transport.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        target._checkpoint, target._frontier = original_checkpoint, original_frontier
