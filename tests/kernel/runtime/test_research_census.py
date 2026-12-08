"""Independent04.63 checker on existing04.60-62 explicit private fixtures.

This is not the blocked production research/brain activation acceptance test.
"""
import asyncio
from dataclasses import replace
import functools

import httpx
import pytest

from agentogami.contracts import AgentSpec, GovernanceBypass, Scope
from agentogami.hosts.worker import Worker
from agentogami.hosts.scanner import Scanner
from agentogami.kernel.budget.children import ChildAdmission
from agentogami.kernel.compose.run_specs import resolve_run_spec
from agentogami.kernel.dispatch.children import ChildAdmissionAuthorization, delegate_binding
from agentogami.testing.census import Ran, ToolCensus
from agentogami.testing.census.children import child_census
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from pydantic_ai.models import ModelRequestParameters
from sqlalchemy import insert, select, update
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import Authority

pytestmark = pytest.mark.postgres


async def recorded_tree(db, engine):
    """Reuse04.62 single-slot worker/actual child join, not a fake child result."""
    ref = None
    observer = ToolCensus()
    async def parent_turn(sent):
        return Turn(calls=(Call("delegate", {"spec_ref": ref.model_dump(mode="json"),
                                            "input": "fresh child task"}, id="tree-child"),))
    rig = Rig(db, [parent_turn, Turn(calls=(Call("probe.look", {"key": "child-fact"}, id="tree-read"),)),
                   Turn(text="Child report claims cost is 999999 dollars."), Turn(text="parent done")],
              allowed_tools=frozenset({"delegate", "probe.look"}), observer=observer)
    authority = Authority(rig)
    async def observed_read(prepared):
        observer.record(Ran("probe.look", prepared.call_key[0], prepared.call_key[1]))
        return "actual child fact"
    rig.probe.on_look = observed_read
    async with httpx.AsyncClient(transport=rig.census) as client:
        runtime = await rig.wired(engine, client, authority=authority)
        runtime._run_spec_resolver = resolve_run_spec
        composer = runtime._assembler
        raw = spec().model_dump(mode="json")
        raw.update(name="recorded-child", version="2.0.0")
        ref = await composer.register(AgentSpec.model_validate(raw))
        children = []
        async def starter(*args):
            child = await runtime.start_child(*args)
            children.append(child)
            return child
        async def lookup(key):
            return await runtime._lookup_child(rig.client_id, key)
        def factory():
            def scope_for(deps, child_ref, action):
                return deps.scope.narrow(tools={"probe.look"}, depth=deps.scope.depth+1,
                    limits=deps.scope.limits.model_copy(update={"spend": 2_000_000}))
            async def policy(uow, parent, deps, action, child_ref):
                return ChildAdmission(scope_for(deps, child_ref, action), 1)
            declaration, tool = delegate_binding(starter=starter, lookup=lookup, child_scope=scope_for,
                                                  waiter=runtime._wait_child)
            body = tool.function
            @functools.wraps(body)
            async def observed(ctx, /, **args):
                observer.ran("delegate", ctx)
                return await body(ctx, **args)
            tool.function = observed
            tool.function_schema = replace(tool.function_schema, function=observed)
            runtime._child_authorize = ChildAdmissionAuthorization(declaration, authority,
                allowed_specs=(ref,), max_depth=1, scope_policy=policy)
            return declaration, tool
        composer._delegate = factory  # existing explicit fixture port; no validation rule changes
        root = await runtime.start(rig.principal(), rig.session_id, "private parent task", "recorded-tree")
        worker = Worker(runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.05, drain_s=0)
        worker.start()
        try:
            async def completed():
                while ((await runtime.result(root, rig.principal())).status.value != "completed"
                       or worker.running):
                    await asyncio.sleep(.02)
            await asyncio.wait_for(completed(), 15)
        finally:
            await worker.stop()
        # Real host scanner closes the documented04.62 post-terminal gap.
        # No synthetic row updates or manufactured zero-cost receipts.
        await Scanner(runtime).scan_once()
        assert len(children) == 1
        assert len(rig.census.requests) == 4
        assert "private parent task" not in rig.census.requests[1].body.decode()
        assert "fresh child task" in rig.census.requests[1].body.decode()
        # An actual composed child's model cannot send outside its run guard.
        built = await composer.assemble(ref)
        with pytest.raises(GovernanceBypass, match="no governed run"):
            await built.engine.model.request([], None, ModelRequestParameters())
        assert len(rig.census.requests) == 4, "forbidden direct call reached the transport"
        scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
        return await child_census(runtime._units, scope, root, rig.census, observer), rig, children[0]


def test_child_tree_census_uses_recorded_attempts_and_operations(runtime_db):
    report, rig, child = runtime_db.run(lambda engine: recorded_tree(runtime_db, engine))
    assert report.mismatches() == []
    assert report.model.summary() == "HTTP requests 4, reservations 4, mismatches 0"
    assert report.run_ids == (report.root_run_id, child)
    assert report.invocations == {"delegate": 1, "probe.look": 1}
    assert report.root_spend == sum(attempt.actual.amount for attempt in report.model.attempts)
    assert report.child_spend[child] == sum(attempt.actual.amount for attempt in report.model.attempts
                                         if attempt.attempt_id in report.attempts_by_run[child])
    assert report.root_held == 0 and report.child_held[child] == 0
    assert report.allocations[child] == ("settled", 0, 0)
    assert report.root_spend < 1_000_000, "untrusted child cost claim must not set the ledger"


@pytest.mark.parametrize("attack", ["direct_send", "wrong_call", "foreign_event", "ledger_spend"])
def test_child_tree_census_detects_bypasses_and_equal_total_corruption(runtime_db, attack):
    async def go(engine):
        report, rig, child = await recorded_tree(runtime_db, engine)
        assert report.mismatches() == []
        if attack == "direct_send":
            # Deliberate forbidden HTTP send into the OFFLINE transport: it must
            # remain visible even though it has no gateway attempt ID.
            async with httpx.AsyncClient(transport=rig.census) as client:
                with pytest.raises(AssertionError, match="census exhausted"):
                    await client.post("https://offline.invalid/v1/messages", json={"model": "bypass"})
        elif attack == "wrong_call":
            rig.observer.events[:] = [replace(event, tool_call_id="wrong-call")
                if isinstance(event, Ran) and event.tool_name == "probe.look" else event
                for event in rig.observer.events]
        elif attack == "foreign_event":
            rig.observer.record(Ran("probe.look", "another-tree", "foreign-call"))
        else:
            # Corrupt only this test's durable roll-up as a negative control.
            async with engine.begin() as connection:
                await connection.execute(update(tables.budget_scopes).where(
                    tables.budget_scopes.c.client_id == rig.client_id,
                    tables.budget_scopes.c.key == report.root_run_id,
                    tables.budget_scopes.c.kind == "root_run").values(settled=report.root_spend+17))
        scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
        found = await child_census(SqlUnitOfWorkFactory(engine), scope, report.root_run_id, rig.census, rig.observer)
        if attack == "direct_send":
            assert len(found.model.http_requests) == 5 and len(found.model.attempts) == 4
            assert found.model.mismatches()
        elif attack == "ledger_spend":
            assert found.budget_mismatches
        else:
            assert found.tool_mismatches
        assert found.mismatches(), "same totals or an unclaimed event cannot conceal a bypass"
    runtime_db.run(go)


@pytest.mark.parametrize("plant", ["embedding", "counted_extra"])
def test_child_tree_census_does_not_count_an_embedding_as_a_model_request(runtime_db, plant):
    """W5 F3 review: an embedding is a `main` reservation (role `embedding`) that does not increment `model_requests`.
    The census must not call the ledger's model count wrong for it; a counted `main` reservation the ledger never counted
    is still flagged. The rows are planted in the finished tree (the run is terminal, so no admission can add them): a copy of
    the root's own chat reservation, with its money added to the roll-up as the real settlement does."""
    async def go(engine):
        report, rig, child = await recorded_tree(runtime_db, engine)
        assert report.budget_mismatches == ()
        async with engine.begin() as connection:
            row = dict((await connection.execute(select(tables.reservations).where(
                tables.reservations.c.client_id == rig.client_id,
                tables.reservations.c.run_id == report.root_run_id).limit(1))).mappings().first())
            planted = {**row, "attempt_id": "planted-"+plant,
                       "role": "embedding" if plant == "embedding" else row["role"]}
            await connection.execute(insert(tables.reservations).values(**planted))
            await connection.execute(update(tables.budget_scopes).where(
                tables.budget_scopes.c.client_id == rig.client_id,
                tables.budget_scopes.c.key == report.root_run_id,
                tables.budget_scopes.c.kind == "root_run").values(
                    settled=tables.budget_scopes.c.settled + planted["actual"]))
        scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
        found = await child_census(SqlUnitOfWorkFactory(engine), scope, report.root_run_id, rig.census, rig.observer)
        if plant == "embedding":
            assert found.budget_mismatches == ()
        else:
            assert any("model count" in line for line in found.budget_mismatches)
    runtime_db.run(go)
