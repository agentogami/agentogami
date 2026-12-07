"""03.20: stopping and resource exclusion through the actual act host/runtime.

Hermes cron/jobs.py's bounded cross-process lock motivates the contention checks;
its fail-open fallback is deliberately rejected. reference's locked durable intent
before execution motivates the independent-connection COMMIT observations.
"""
import asyncio
from dataclasses import replace
from unittest.mock import patch

from sqlalchemy import select

from agentogami.contracts import ToolCost, ToolOutcome
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.dispatch.admission import Admission, BUSY_WAIT_S, ResourceBusy
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.testing.census import CensusTransport, Text, ToolCall
from agentogami.testing.fakes import FakeConnector
from agentogami.testing.reference import refund_tools as refunds
from agentogami.testing.reference.writes import DESTINATION, bind


async def _rows(engine, table, run_id):
    async with engine.connect() as connection:
        return [dict(row) for row in (await connection.execute(
            select(table).where(table.c.run_id == run_id))).mappings().all()]


def _prepare(kernel, calls):
    async def begin(host):
        run_id = await kernel._admit(host, "exercise B8 writes", (), None)
        kernel._transports[run_id] = CensusTransport(
            "anthropic", [calls, Text("done")],
            stamp=lambda: kernel._stamp(host.host.engine))
        [lease] = await host.runtime.claim("b8-approval", 1)
        await host.runtime.execute(lease)
        return await host.runtime.result(run_id, kernel.principal)

    paused = kernel._drive(begin)
    assert paused.status.value == "waiting_approval"
    return paused


def _approve(kernel, paused):
    for index, approval in enumerate(paused.pending_approvals):
        kernel.decide(approval, "approved", reviewer="reviewer-1",
                      resume=index < len(paused.pending_approvals) - 1)
    return paused.run_id


def _pause(kernel, calls):
    return _approve(kernel, _prepare(kernel, calls))


def check_write_stop(kernel, mode):
    """UNKNOWN stops queued writes/summary; a limit waits for receipt COMMIT."""
    assert mode in {"unknown", "active_time", "summary"}
    if mode != "unknown":
        kernel._limit = "model_requests" if mode == "summary" else "active_time"
    destination = FakeConnector("WRITE_UNSAFE")
    entered = queued = engine = run_id = None
    before_commit = []
    original_dispatch = KernelToolCapability._durable
    original_exit = SqlUnitOfWork.__aexit__

    async def dispatch(capability, ctx, call, *args):
        if call.args_as_dict()["order_id"] == "o-2":
            await asyncio.wait_for(entered.wait(), 10)
            queued.set()
        return await original_dispatch(capability, ctx, call, *args)

    async def body(action, context):
        transport = DESTINATION.get()
        receipt = await (destination if transport is None else transport).send(
            dict(action.prepared.args), key=action.idempotency_key)
        entered.set()
        if mode != "summary":
            await asyncio.wait_for(queued.wait(), 10)
        if mode == "active_time":
            kernel.clock.advance(2)
            return ToolOutcome.success(receipt=receipt, model_result="committed write")
        raise TimeoutError("destination applied; response lost")

    async def commit(uow, kind, error, traceback):
        if kind is None and run_id is not None and not before_commit:
            finalized = (await uow.session.execute(select(tables.operations.c.op_id).where(
                tables.operations.c.run_id == run_id,
                tables.operations.c.status.in_(("unknown", "succeeded"))))).first()
            if finalized:
                operations = await _rows(engine, tables.operations, run_id)
                events = await _rows(engine, tables.outbox_events, run_id)
                assert sum(op["status"] == "admitted" for op in operations) == 1
                assert not any(event["type"] in {
                    "operation.outcome", "run.limit_reached", "run.failed", "run.completed"
                } for event in events)
                before_commit.append(True)
        return await original_exit(uow, kind, error, traceback)

    binding = refunds.refund_order
    declaration = binding.spec.model_copy(update={"cost": ToolCost(per_call=19)})
    [fixture] = binding.fixtures
    replacement = binding.model_copy(update={
        "fn": body, "spec": declaration,
        "fixtures": (replace(fixture, spec=declaration, callback=body, bind=bind),)})
    try:
        with patch.object(refunds, "refund_order", replacement), \
                patch.object(KernelToolCapability, "_durable", dispatch), \
                patch.object(SqlUnitOfWork, "__aexit__", commit):
            calls = ToolCall("refund_order", {"order_id": "o-1"}, also=(
                () if mode == "summary" else (("refund_order", {"order_id": "o-2"}),)))
            run_id = _pause(kernel, calls)

            async def execute(host):
                nonlocal entered, queued, engine
                entered, queued = asyncio.Event(), asyncio.Event()
                engine = host.host.engine
                await host.runtime.resume(run_id, kernel.principal)
                [lease] = await host.runtime.claim("b8-stop", 1)
                await host.runtime.execute(lease)
                return await host.runtime.result(run_id, kernel.principal)

            result = kernel._drive(execute)
        assert before_commit == [True]
        assert destination.effect_count() == 1
        assert len(kernel._transports[run_id].requests) == 1, "UNKNOWN must not buy a summary"
        operations = kernel._on_store(lambda store: _rows(store, tables.operations, run_id))
        events = kernel._on_store(lambda store: _rows(store, tables.outbox_events, run_id))
        reservations = kernel._on_store(lambda store: _rows(store, tables.reservations, run_id))
        first = next(op for op in operations if op["args"]["order_id"] == "o-1")
        if mode != "summary":
            assert next(op for op in operations if op["args"]["order_id"] == "o-2")["status"] == "rejected"
        assert sum(event["type"] == "operation.attempt" for event in events) == 1
        outcome = next(event for event in events if event["type"] == "operation.outcome")
        [reservation] = [row for row in reservations if row["purpose"] == "tool"]
        if mode == "active_time":
            assert result.status.value == "limit_reached"
            assert first["status"] == "succeeded"
            assert first["receipt"]
            assert reservation["status"] == "settled" and reservation["actual"] == 19
            stopped = next(event for event in events if event["type"] == "run.limit_reached")
            assert outcome["seq"] < stopped["seq"]
            assert not {"admitted", "unknown"} & {op["status"] for op in operations}
        else:
            assert result.status.value == "needs_reconciliation"
            assert first["status"] == "unknown"
            assert first["op_id"] in result.unresolved_operations
            assert reservation["status"] == "held" and reservation["actual"] is None
            assert not any(event["type"] in {"run.limit_reached", "run.failed", "run.completed"} for event in events)
    finally:
        kernel.close()


def check_resource_contention(kernel, mode):
    """Different runs share the PostgreSQL resource guard, not a run-local lock."""
    assert mode in {"released", "busy", "unknown", "different_key"}
    destination = FakeConnector("WRITE_UNSAFE")
    first_id = second_id = engine = entered = release = contended = None
    order, waits = [], []
    original_transaction = Admission._transaction

    async def transaction(admission, deps, prepared, spec, bound, check_live):
        try:
            return await original_transaction(admission, deps, prepared, spec, bound, check_live)
        except ResourceBusy:
            if deps.identity.run_id == second_id:
                waits.append(bound)
                contended.set()
            raise

    async def body(action, context):
        run_id = action.prepared.call_key[0]
        if run_id == second_id:
            [first] = await _rows(engine, tables.operations, first_id)
            assert first["status"] == ("admitted" if mode == "different_key" else "succeeded")
            if mode != "different_key":
                events = await _rows(engine, tables.outbox_events, first_id)
                assert sum(event["type"] == "operation.outcome" for event in events) == 1
        order.append((run_id, "begin"))
        transport = DESTINATION.get()
        receipt = await (destination if transport is None else transport).send(
            dict(action.prepared.args), key=action.idempotency_key)
        if run_id == first_id:
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
            if mode == "unknown":
                order.append((run_id, "end"))
                raise TimeoutError("destination applied; response lost")
        order.append((run_id, "end"))
        return ToolOutcome.success(receipt=receipt, model_result="committed")

    binding = refunds.refund_order
    [fixture] = binding.fixtures
    replacement = binding.model_copy(update={"fn": body,
        "fixtures": (replace(fixture, callback=body, bind=bind),)})
    try:
        with patch.object(refunds, "refund_order", replacement), \
                patch.object(Admission, "_transaction", transaction):
            first_paused = _prepare(kernel, ToolCall("refund_order", {"order_id": "o-1"}))
            second_paused = _prepare(kernel, ToolCall("refund_order", {
                "order_id": "o-2" if mode == "different_key" else "o-1"}))
            first_id = _approve(kernel, first_paused)
            second_id = _approve(kernel, second_paused)

            async def execute(host):
                nonlocal engine, entered, release, contended
                engine = host.host.engine
                entered, release, contended = asyncio.Event(), asyncio.Event(), asyncio.Event()
                for run_id in (first_id, second_id):
                    await host.runtime.resume(run_id, kernel.principal)
                leases = {lease.run_id: lease for lease in await host.runtime.claim("b8-resource", 2)}
                assert set(leases) == {first_id, second_id}
                first = asyncio.create_task(host.runtime.execute(leases[first_id]))
                second = None
                try:
                    await asyncio.wait_for(entered.wait(), 10)
                    [row] = await _rows(engine, tables.operations, first_id)
                    assert row["status"] == "admitted", "body requires durable admission"
                    started = asyncio.get_running_loop().time()
                    second = asyncio.create_task(host.runtime.execute(leases[second_id]))
                    if mode != "different_key":
                        await asyncio.wait_for(contended.wait(), 10)
                        assert destination.effect_count() == 1
                    if mode in {"released", "unknown"}:
                        release.set()
                    await asyncio.wait_for(asyncio.shield(second), BUSY_WAIT_S + 10)
                    elapsed = asyncio.get_running_loop().time() - started
                    if mode == "busy":
                        assert elapsed < BUSY_WAIT_S + 5, "resource wait must stay bounded"
                    release.set()
                    await asyncio.wait_for(asyncio.shield(first), 10)
                finally:
                    release.set()
                    await asyncio.gather(first, *(() if second is None else (second,)), return_exceptions=True)
                return [await host.runtime.result(run_id, kernel.principal) for run_id in (first_id, second_id)]

            results = kernel._drive(execute)
        [first] = kernel._on_store(lambda store: _rows(store, tables.operations, first_id))
        [second] = kernel._on_store(lambda store: _rows(store, tables.operations, second_id))
        assert first["resource_key"] == "order:o-1"
        assert first["run_id"] != second["run_id"]
        if mode in {"released", "different_key"}:
            assert first["status"] == second["status"] == "succeeded"
            assert destination.effect_count() == 2
            assert all(result.status.value == "completed" for result in results)
            if mode == "released":
                assert order.index((first_id, "end")) < order.index((second_id, "begin"))
            else:
                assert order.index((second_id, "end")) < order.index((first_id, "end"))
                assert not waits, "unrelated resource must not wait on this run"
        else:
            assert second["status"] == "rejected" and second["receipt"] is None
            assert destination.effect_count() == 1
            assert second["reason"] == ("resource is busy; retry later" if mode == "busy"
                                         else "resource is blocked pending reconciliation")
            events = kernel._on_store(lambda store: _rows(store, tables.outbox_events, second_id))
            assert not any(event["type"] == "operation.attempt" for event in events)
            if mode == "unknown":
                assert first["status"] == "unknown"
                assert results[0].status.value == "needs_reconciliation"
                assert results[0].unresolved_operations == (first["op_id"],)
            else:
                assert first["status"] == "succeeded"
        if mode != "different_key":
            assert waits and all(0 < wait <= BUSY_WAIT_S for wait in waits)
    finally:
        kernel.close()


def check_keyless_write(kernel):
    """Use the same composition validation exposed by agentogami check."""
    from agentogami.hosts.check import check_agent

    binding = refunds.refund_order
    invalid = binding.model_copy(update={"spec": binding.spec.model_copy(update={"resolve_resource": None})})
    try:
        with patch.object(refunds, "refund_order", invalid):
            client = kernel._reference_client()
            report = check_agent(client.spec, client.deploy)
        assert not report.ok
        assert any(problem.rule == "write-resource-key" and problem.where == "tools.refund_order"
                   for problem in report.validation.refusals)
    finally:
        kernel.close()
