"""04.63 native F3 groundwork, through the existing private fixture ports only."""
import asyncio
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest

from agentogami.contracts import AgentSpec, LookupFound, Scope
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.worker import Worker
from agentogami.kernel.budget.children import ChildAdmission
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, delegate_binding
from agentogami.testing.census import Ran, ToolCensus
from agentogami.testing.census import Redeemed
from agentogami.testing.census.children import ChildOperationAttempt, child_census
from agentogami.kernel.state import tables
from sqlalchemy import delete, insert, select, update
from agentogami.testing.delegate_lost_response import DelegateLostResponseProbe
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import Authority

pytestmark = pytest.mark.postgres


class ObservedWorker(Worker):
    max_parallel = 0

    def _launch(self, lease, *, slot=None):
        super()._launch(lease, slot=slot)
        self.max_parallel = max(self.max_parallel, len(self._slot_owners))


async def native_loss(db, engine, *, after_terminal=None, attack=None, stop=None,
                      child_agent=None, child_tool="probe.look", timeout_s=None, observer=None):
    ref = None
    observer = observer or ToolCensus()

    async def parent_turn(sent):
        return Turn(calls=(Call("delegate", {"spec_ref": ref.model_dump(mode="json"),
            "input": "fresh native child task"}, id="native-child"),))

    rig = Rig(db, [parent_turn, Turn(calls=(Call(child_tool, {"key": "fact"}, id="native-read"),)),
        Turn(text="exact original child answer; claimed cost 999999 dollars"), Turn(text="parent done")],
        allowed_tools=frozenset({"delegate", child_tool}), observer=observer,
        scopes=frozenset({"tools.write" if child_tool == "probe.write" else "tools.read"}))
    authority = Authority(rig)

    async def observed_read(prepared):
        observer.record(Ran("probe.look", *prepared.call_key))
        return "actual child fact"

    rig.probe.on_look = observed_read
    async with httpx.AsyncClient(transport=rig.census) as client:
        runtime = await rig.wired(engine, client, authority=authority)
        runtime._run_spec_resolver = resolve_run_spec
        composer = runtime._assembler
        raw = (child_agent or spec()).model_dump(mode="json")
        raw.update(name="native-loss-child", version="2.0.0")
        ref = await composer.register(AgentSpec.model_validate(raw))
        if child_agent is not None:
            built_child = await composer.assemble(ref)

            class PinnedAssemblies:
                async def assemble(self, requested):
                    return built_child if requested == ref else await composer.assemble(requested)

            runtime._assembler = PinnedAssemblies()
        if stop == "remote_cancel":
            remote = await rig.wired(engine, client, authority=authority)

            async def after_terminal(deps, child, receipt):
                await remote.cancel(deps.identity.run_id, rig.principal())

        probe = DelegateLostResponseProbe(runtime, observer, after_terminal=after_terminal)

        def factory():
            def scope_for(deps, ref, action):
                return deps.scope.narrow(tools={child_tool}, depth=deps.scope.depth+1,
                    limits=deps.scope.limits.model_copy(update={"spend": 2_000_000}))

            async def policy(uow, parent, deps, action, ref):
                return ChildAdmission(scope_for(deps, ref, action), 1)

            declaration, tool = delegate_binding(starter=probe.start, lookup=probe.lookup,
                child_scope=scope_for, waiter=probe.wait)
            if timeout_s is not None:
                declaration = declaration.model_copy(update={"timeout_s": timeout_s})
            runtime._child_authorize = ChildAdmissionAuthorization(declaration, authority,
                allowed_specs=(ref,), max_depth=1, scope_policy=policy)
            return declaration, tool

        composer._delegate = factory
        root = await runtime.start(rig.principal(), rig.session_id, "private parent task", "native-lost-ack")
        worker = ObservedWorker(runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.05, drain_s=0)
        worker.start()
        try:
            async def completed():
                while ((await runtime.result(root, rig.principal())).status.value not in {
                           "completed", "failed", "needs_reconciliation", "cancelled", "limit_reached"}
                       or worker.running):
                    await asyncio.sleep(.02)
            await asyncio.wait_for(completed(), 15)
        finally:
            await worker.stop()
        if stop == "remote_cancel":
            from agentogami.kernel.dispatch.reconciliation import OperationRecovery
            recovery = OperationRecovery(runtime._units, rig.client_id,
                authority=composer._authority, bind=composer.recovery_binding,
                fence=runtime._fence_recovered, deps=runtime._recovery_deps,
                budget=rig.budget, spec_ref=runtime._spec_ref, clock=rig.clock,
                _run_spec_resolver=runtime._resolve_run_spec)
            await Scanner(runtime, reconcile=recovery.reconcile_admitted).scan_once()
        else:
            await Scanner(runtime).scan_once()
        probe.max_parallel = worker.max_parallel
        probe.terminal_lookup = await runtime._lookup_child(rig.client_id, probe.calls[0][1])
        if attack:
            [lookup] = [event for event in observer.events
                        if isinstance(event, ChildOperationAttempt) and event.purpose == "lookup"]
            if attack == "missing_lookup":
                observer.events.remove(lookup)
            elif attack == "extra_redemption":
                [redemption] = [event for event in observer.of(Redeemed) if event.token == lookup.token]
                observer.record(redemption)
            elif attack == "foreign_token":
                observer.events[observer.events.index(lookup)] = replace(lookup, token="foreign-token")
            elif attack == "future_generation":
                observer.events[observer.events.index(lookup)] = replace(lookup, generation=99)
                async with engine.begin() as connection:
                    await connection.execute(update(tables.outbox_events).where(
                        tables.outbox_events.c.attempt_id == lookup.attempt_id).values(
                            payload={"tool": "delegate", "generation": 99, "purpose": "lookup"}))
            else:
                assert attack == "duplicate_write_attempt"
                async with engine.begin() as connection:
                    await connection.execute(update(tables.outbox_events).where(
                        tables.outbox_events.c.attempt_id == lookup.attempt_id).values(
                            payload={"tool": "delegate", "generation": 1, "purpose": "tool"}))
        scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
        report = await child_census(runtime._units, scope, root, rig.census, observer)
        return probe, report, rig


def test_delegate_native_lost_ack_recovers_original_child_without_another_start(runtime_db):
    probe, report, rig = runtime_db.run(lambda engine: native_loss(runtime_db, engine))
    assert [kind for kind, key in probe.calls] == ["send", "lookup"]
    [witness] = probe.witnesses
    [child] = probe.children
    assert witness["child_run_id"] == child
    assert witness["output"] == "exact original child answer; claimed cost 999999 dollars"
    assert probe.lookup_answers == [LookupFound(receipt=witness)]
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": report.root_run_id})
    assert operation["status"] == "succeeded"
    assert operation["receipt"] == {"version": 1, "destination": witness, "model_result": witness, "omitted": {}}
    assert len({key for kind, key in probe.calls}) == 1
    assert probe.max_parallel == 1
    children = runtime_db.rows("runs", "parent_run_id=:r", {"r": report.root_run_id})
    assert [row["run_id"] for row in children] == [child]
    requests = runtime_db.rows("run_requests", "run_id=:r", {"r": child})
    assert len(requests) == 1
    assert sum(event["type"] == "run.admitted" for event in runtime_db.events(child)) == 1
    assert report.mismatches() == []
    assert report.model.summary() == "HTTP requests 4, reservations 4, mismatches 0"
    assert report.invocations == {"delegate": 1, "probe.look": 1}
    assert report.root_spend == sum(attempt.actual.amount for attempt in report.model.attempts)
    assert report.root_held == report.child_held[child] == 0
    assert report.allocations[child] == ("settled", 0, 0)
    assert report.root_spend < 1_000_000


def test_delegate_native_census_rejects_every_unmatched_persisted_attempt(runtime_db):
    async def check(engine):
        probe, original, rig = await native_loss(runtime_db, engine)
        assert original.mismatches() == []
        scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
        async with engine.connect() as connection:
            saved = dict((await connection.execute(select(tables.outbox_events).where(
                tables.outbox_events.c.run_id == original.root_run_id,
                tables.outbox_events.c.type == "operation.attempt").limit(1))).mappings().one())
        # Fresh IDs ensure the negative control is not merely a duplicate.
        # The last variant names a real operation owned by a different run.
        for op_id, run_id in (("absent-operation", original.root_run_id),
                              (None, original.root_run_id),
                              (saved["op_id"], probe.children[0])):
            row = dict(saved, event_id="orphan_"+uuid4().hex,
                       attempt_id="orphan_"+uuid4().hex, op_id=op_id,
                       run_id=run_id, seq=saved["seq"]+1000)
            async with engine.begin() as connection:
                await connection.execute(insert(tables.outbox_events).values(**row))
            report = await child_census(probe.runtime._units, scope, original.root_run_id,
                                       rig.census, probe.observer)
            assert any(row["attempt_id"] in item for item in report.tool_mismatches), (
                "unmatched persisted operation.attempt was accepted as clean", op_id, run_id,
                report.tool_mismatches)
            async with engine.begin() as connection:
                await connection.execute(delete(tables.outbox_events).where(
                    tables.outbox_events.c.event_id == row["event_id"]))
            restored = await child_census(probe.runtime._units, scope, original.root_run_id,
                                         rig.census, probe.observer)
            assert restored.mismatches() == []
    runtime_db.run(check)


@pytest.mark.parametrize("attack", ["missing_lookup", "extra_redemption", "foreign_token",
                                  "duplicate_write_attempt", "future_generation"])
def test_delegate_native_attempt_census_rejects_missing_or_unbound_lookup(runtime_db, attack):
    probe, report, rig = runtime_db.run(lambda engine: native_loss(runtime_db, engine, attack=attack))
    assert any("operation attempt trace" in item for item in report.tool_mismatches), report.tool_mismatches


def test_delegate_native_remote_cancel_reconciles_truth_without_completing_parent(runtime_db):
    probe, report, rig = runtime_db.run(lambda engine: native_loss(runtime_db, engine, stop="remote_cancel"))
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": report.root_run_id})
    # (4), 03.11/03.13: observation may recover a truthful effect after
    # cancellation; this is never a successful completion of the parent run.
    assert operation["status"] == "succeeded"
    parent = runtime_db.run_row(report.root_run_id)
    assert parent["status"] == "cancelled" and parent["cancel_requested"]
    [witness] = probe.witnesses
    assert probe.terminal_lookup == LookupFound(receipt=witness)
    assert operation["receipt"]["destination"] == witness
    assert [kind for kind, key in probe.calls] == ["send", "lookup"]
    assert len({key for kind, key in probe.calls}) == 1
    assert report.mismatches() == []
    assert report.model.summary() == "HTTP requests 3, reservations 3, mismatches 0"
    assert len(probe.children) == 1 and probe.max_parallel == 1
    assert report.root_held == 0
