"""item 10 (after S7): the budget custodian's deletion port, on the real forward migrations.

Run-keyed budget rows (the reservations of the workspace's runs; the `root_run` and `child_run` scope rows in the
run period) go with the workspace; the tenant-wide `deployment` and `principal` scopes are accounting that spans
every run and are never touched. Unsettled usage (a `held` reservation, a scope with `held > 0`) refuses. A row a
run OUTSIDE the closure still needs is PINNED, kept and listed: the root scope of a tree a shared run belongs to
(the S6.1 reader tolerance), the parent's allocation reservation covering an outside child. The purge runs only
after the retirement COMMIT, for frozen members only."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.sql.dml import Delete
from test_dispatch_policy_erasure import _purge as _purge_core
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _planted_run, _units

from agentogami.contracts import GuardViolation, Scope
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.budget import erasure as budget
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

pytestmark = pytest.mark.postgres

RES, SCP = tables.reservations, tables.budget_scopes


def _reservation(db, run_id, root_id, *, status="settled", attempt=None, purpose="main", client_id="c1", tenant_id="t1"):
    attempt = attempt or "att_" + uuid4().hex
    db.execute(insert(RES).values(client_id=client_id, tenant_id=tenant_id, attempt_id=attempt, run_id=run_id,
        root_run_id=root_id, segment_id="seg_" + uuid4().hex, generation=0, purpose=purpose, role=None, model="m",
        currency="USD", bound=10, held=10 if status == "held" else 0, actual=None if status == "held" else 7,
        scopes=[], status=status))
    return attempt


def _scope_row(db, kind, key, *, held=0, client_id="c1", tenant_id="t1", period="run"):
    db.execute(insert(SCP).values(client_id=client_id, tenant_id=tenant_id, kind=kind, key=key, period=period,
        currency="USD", allowance=100, settled=7, held=held, max_model_requests=5, max_tool_calls=5,
        model_requests=1, tool_calls=1))


def _rows(db):
    return {"reservations": sorted(repr(sorted(dict(r._mapping).items())) for r in db.execute(select(RES))),
            "scopes": sorted(repr(sorted(dict(r._mapping).items())) for r in db.execute(select(SCP)))}


def _world(db):
    binding = _binding()
    root, session, _ = _bound_root(db, binding)  # the real start opened the root-run scope
    child = _planted_run(db, "child_" + uuid4().hex, origin=binding, root=root)
    _scope_row(db, "child_run", child)
    w = {"binding": binding, "root": root, "child": child, "session": session}
    w["attempts"] = [_reservation(db, root, root), _reservation(db, root, root, purpose="tool"),
                     _reservation(db, child, root)]
    # Tenant-wide accounting that includes this workspace's spend: never touched.
    _scope_row(db, "principal", "u1-" + uuid4().hex[:6], period="day")
    _scope_row(db, "deployment", "dep-" + uuid4().hex[:6], period="day")
    # An aggregate scope whose key happens to equal a run id is still not run-keyed: the kind decides.
    _scope_row(db, "principal", root, period="run")
    return w


async def _retire(engine, binding, *, tamper=None):
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        mine = await budget.budget_census(decision, binding)
        members = runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)
        if tamper is not None:
            members = tamper(members)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "budget"), members=members))
        await runtime.write_run_receipts(permit, runs.closure)
        await budget.check_budget_manifest(decision, mine)
    return runs, mine


def _census(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await budget.budget_census(uow, binding)
    return db.run(go)


def _purge(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await budget.purge_budget_rows(uow, binding)
    return db.run(go)


def _of(db, w):
    ids = [w["root"], w["child"]]
    return (db.execute(select(RES).where(RES.c.run_id.in_(ids))), db.execute(select(SCP).where(
        SCP.c.key.in_(ids), SCP.c.kind.in_(("root_run", "child_run")))))


def test_run_keyed_rows_are_frozen_before_commit_and_purged_after_the_runtime_purge(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding = w["binding"]
    other = _binding()
    other_root, _, _ = _bound_root(runtime_db, other)
    _reservation(runtime_db, other_root, other_root)
    before = _rows(runtime_db)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.counts == {"reservations": 3, "budget_scopes": 2} and mine.complete and mine.shared == ()
    assert set(mine.run_ids) == {w["root"], w["child"]}
    row = _lifecycle(runtime_db, binding)
    assert sum(1 for m in row["manifest"]["members"] if m["custodian"] == "budget") == 2
    assert _rows(runtime_db) == before, "the retirement transaction deletes no budget row"
    _purge_core(runtime_db, "runtime", binding, runs.closure)  # budget rows are found through the receipts

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first budget DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await budget.purge_budget_rows(uow, binding)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _rows(runtime_db) == before
    monkeypatch.undo()

    assert _purge(runtime_db, binding) == budget.BudgetPurge(reservations=3, budget_scopes=2)
    assert _of(runtime_db, w) == ([], [])
    after = _rows(runtime_db)
    assert len(after["reservations"]) == len(before["reservations"]) - 3
    assert len(after["scopes"]) == len(before["scopes"]) - 2, "the principal and deployment scopes stay"
    assert runtime_db.execute(select(RES).where(RES.c.run_id == other_root)), "another workspace's rows stay"
    assert _purge(runtime_db, binding) == budget.BudgetPurge(0, 0)  # a replay deletes nothing more


def test_unsettled_usage_refuses_with_nothing_written(runtime_db):
    w = _world(runtime_db)
    held = _reservation(runtime_db, w["root"], w["root"], status="held")
    before = _rows(runtime_db)
    with pytest.raises(budget.BudgetCustodyRefused) as refused:
        _census(runtime_db, w["binding"])
    assert refused.value.custodian == "budget" and refused.value.busy == (held,)
    with pytest.raises(GuardViolation):  # the whole retirement refuses (runtime's held-reservation census first)
        runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    assert _lifecycle(runtime_db, w["binding"])["state"] == "active" and _rows(runtime_db) == before


def test_a_scope_with_held_money_refuses(runtime_db):
    w = _world(runtime_db)
    runtime_db.execute(SCP.update().where(SCP.c.key == w["child"]).values(held=3))
    with pytest.raises(budget.BudgetCustodyRefused) as refused:
        _census(runtime_db, w["binding"])
    assert refused.value.busy == (w["child"],)


def test_the_root_scope_a_shared_run_needs_stays_and_is_listed(runtime_db):
    """The S6.1 reader tolerance: a run of another workspace under the erased root keeps its usage reader."""
    from runtime_harness import Ports, make_runtime
    from agentogami.kernel.runtime.inspection import read_inspection
    w = _world(runtime_db)
    binding, other = w["binding"], _binding()
    shared = _planted_run(runtime_db, "child_" + uuid4().hex, origin=other, root=w["root"], parent=w["root"])
    allocation = _reservation(runtime_db, w["root"], w["root"], attempt="child-allocation:" + shared, purpose="child")
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert set(mine.shared) == {"scope:root_run:" + w["root"], "reservation:" + allocation} and not mine.complete
    assert mine.counts == {"reservations": 3, "budget_scopes": 1}, "everything else of the workspace still goes"
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge(runtime_db, binding)
    assert runtime_db.execute(select(SCP).where(SCP.c.key == w["root"])), "the pinned root scope survives"
    assert runtime_db.execute(select(RES).where(RES.c.attempt_id == allocation)), "so does the pinned allocation"
    assert not runtime_db.execute(select(SCP).where(SCP.c.key == w["child"]))
    # And the shared run's own readers still work, as in S6.1.
    from runtime_harness import principal
    from agentogami.kernel.runtime import OPERATOR_SCOPE
    operator = principal("op-" + uuid4().hex[:6], scopes=frozenset({OPERATOR_SCOPE}))
    inspection = runtime_db.run(lambda engine: read_inspection(SqlUnitOfWorkFactory(engine), operator, shared))
    assert inspection.run.run_id == shared and make_runtime and Ports


@pytest.mark.parametrize("drop", ["member"])
def test_a_manifest_missing_a_member_never_commits(runtime_db, drop):
    w = _world(runtime_db)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, w["binding"], tamper=lambda members: tuple(
            m for m in members if m.custodian != "budget")))
    assert _lifecycle(runtime_db, w["binding"])["state"] == "active" and _rows(runtime_db) == before


def test_a_reservation_written_after_the_retirement_is_not_purged(runtime_db):
    w = _world(runtime_db)
    runs, _ = runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    _purge_core(runtime_db, "runtime", w["binding"], runs.closure)
    _reservation(runtime_db, w["root"], w["root"])  # a fence failure planted: a late attempt of an erased run
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="frozen"):
        _purge(runtime_db, w["binding"])
    assert _rows(runtime_db) == before


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="retir"):
        _purge(runtime_db, binding)

    async def same_transaction(engine):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            runs = await runtime.run_census(decision, binding)
            mine = await budget.budget_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "budget"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)))
            await runtime.write_run_receipts(permit, runs.closure)
            await budget.purge_budget_rows(decision, binding)
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before

    mine = _census(runtime_db, binding)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await budget.check_budget_manifest(uow, mine)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


def test_foreign_workspace_tenant_and_client_rows_are_never_touched(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    for scope in ({"tenant_id": "t2"}, {"client_id": "c2"}):  # the same keys elsewhere (the scope PK spans tenants)
        kw = {"client_id": scope.get("client_id", "c1"), "tenant_id": scope.get("tenant_id", "t1")}
        if kw["client_id"] == "c1":  # budget_scopes' key is (client, kind, key, period): only another client may repeat it
            run = _planted_run(runtime_db, w["session"], origin=binding.model_copy(update=scope), **kw)
            _reservation(runtime_db, run, run, **kw)
            _scope_row(runtime_db, "root_run", run, **kw)
        else:
            run = _planted_run(runtime_db, w["session"], origin=binding.model_copy(update=scope), **kw)
            _reservation(runtime_db, w["root"], w["root"], **kw)  # a reservation naming this workspace's run id
            _scope_row(runtime_db, "child_run", w["child"], **kw)  # the same scope key under another client
    before = _rows(runtime_db)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge(runtime_db, binding)
    after = _rows(runtime_db)
    assert len(after["reservations"]) == len(before["reservations"]) - mine.counts["reservations"]
    assert len(after["scopes"]) == len(before["scopes"]) - mine.counts["budget_scopes"]
