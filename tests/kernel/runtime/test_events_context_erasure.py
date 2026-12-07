"""item 10 S6.3: the events and context custodians' deletion ports, on the real forward migrations.

Events: `outbox_events` and `event_sequences` of the workspace's runs, live or erased. Each run's exact event
count and last sequence are frozen in the manifest, so an event written after the retirement is never silently
deleted. Context: `history_projections` of those runs; rows beside them in a live conversation that a run of
another workspace produced are kept and listed, those of a run with no recorded origin are listed
. Both purge only after the retirement COMMIT, for frozen members only.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.sql.dml import Delete
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _planted_run, _units

from agentogami.contracts import GuardViolation, Scope
from agentogami.kernel.context import erasure as context
from agentogami.kernel.events import erasure as events
from agentogami.kernel.policy import erasure as policy
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.hosts.workspace_binding import binding_guard

pytestmark = pytest.mark.postgres

OUT, SEQ, HIS = tables.outbox_events, tables.event_sequences, tables.history_projections


def _event(db, run_id, session_id, seq, *, client_id="c1", tenant_id="t1"):
    db.execute(insert(OUT).values(client_id=client_id, tenant_id=tenant_id, event_id="evt_" + uuid4().hex,
        schema_version=1, seq=seq, ts=text("now()"), type="run.completed", session_id=session_id, run_id=run_id,
        root_run_id=run_id, parent_run_id=None, payload={"secret": "event payload"}))
    db.execute("UPDATE event_sequences SET last_seq=:s WHERE run_id=:r AND client_id=:c AND tenant_id=:t",
               {"s": seq, "r": run_id, "c": client_id, "t": tenant_id})


def _sequence(db, run_id, *, last=0, client_id="c1", tenant_id="t1"):
    db.execute(insert(SEQ).values(client_id=client_id, tenant_id=tenant_id, run_id=run_id, last_seq=last))


def _projection(db, run_id, session_id, *, subject="u1", client_id="c1", tenant_id="t1", projection_id=None):
    projection_id = projection_id or "proj_" + uuid4().hex
    db.execute(insert(HIS).values(client_id=client_id, tenant_id=tenant_id, subject_id=subject,
        projection_id=projection_id, session_id=session_id, run_id=run_id, segment_id="seg_" + uuid4().hex,
        generation=1, source_ranges=[[0, 1]], source_hash="a" * 64, summarizer_attempt_id="att_" + uuid4().hex,
        summary="secret summary"))
    return projection_id


def _rows(db):
    return {name: sorted(repr(sorted(dict(row._mapping).items())) for row in db.execute(select(table)))
            for name, table in (("events", OUT), ("sequences", SEQ), ("projections", HIS))}


async def _retire(engine, binding, *, tamper=None):
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        ev = await events.events_census(decision, binding)
        cx = await context.context_census(decision, binding)
        members = (runs.members + tuple(lifecycle.ManifestMember(**m) for m in ev.members)
                   + tuple(lifecycle.ManifestMember(**m) for m in cx.members))
        if tamper is not None:
            members = tamper(members)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "events", "context"), members=members))
        await runtime.write_run_receipts(permit, runs.closure)
        await events.check_events_manifest(decision, ev)
        await context.check_context_manifest(decision, cx)
    return runs, ev, cx


def _run(db, binding, which, fn):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await fn(uow, binding)
    return db.run(go)


def _world(db):
    binding = _binding()
    root, session, _ = _bound_root(db, binding)  # the real start leaves run.admitted and its sequence row
    _event(db, root, session, 5)
    child = _planted_run(db, "child_" + uuid4().hex, origin=binding, root=root)
    _sequence(db, child)
    _event(db, child, "child_x", 1)
    projection = _projection(db, root, session)
    return {"binding": binding, "root": root, "session": session, "child": child, "projection": projection}


def test_events_are_frozen_before_commit_and_purged_after_the_runtime_purge(runtime_db, monkeypatch):
    from test_dispatch_policy_erasure import _purge as _purge_core
    w = _world(runtime_db)
    binding, ids = w["binding"], [w["root"], w["child"]]
    other = _binding()
    other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    _sequence(runtime_db, other_run)
    _event(runtime_db, other_run, "brain:x", 1)
    before = _rows(runtime_db)
    runs, ev, cx = runtime_db.run(lambda engine: _retire(engine, binding))
    assert set(ev.run_ids) == set(ids) and ev.counts["outbox_events"] >= 3 and ev.counts["event_sequences"] == 2
    assert cx.projection_ids == (w["projection"],) and cx.complete
    assert _rows(runtime_db) == before, "the retirement transaction deletes no event or projection"
    _purge_core(runtime_db, "runtime", binding, runs.closure)  # events are still found through the receipts

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first events DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await events.purge_event_rows(uow, binding)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _rows(runtime_db) == before
    monkeypatch.undo()

    purged = _run(runtime_db, binding, "events", events.purge_event_rows)
    assert purged.event_sequences == 2 and purged.outbox_events == ev.counts["outbox_events"]
    assert _run(runtime_db, binding, "context", context.purge_context_rows) == context.ContextPurge(1)
    for table in (OUT, SEQ):
        assert not runtime_db.execute(select(table).where(table.c.run_id.in_(ids)))
    assert runtime_db.execute(select(OUT).where(OUT.c.run_id == other_run)), "another workspace's events stay"
    assert runtime_db.execute(select(SEQ).where(SEQ.c.run_id == other_run))
    assert _run(runtime_db, binding, "events", events.purge_event_rows) == events.EventsPurge(0, 0)  # replay
    assert _run(runtime_db, binding, "context", context.purge_context_rows) == context.ContextPurge(0)


def test_an_event_written_after_the_retirement_is_not_purged(runtime_db):
    from test_dispatch_policy_erasure import _purge as _purge_core
    w = _world(runtime_db)
    runs, _, _ = runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    _purge_core(runtime_db, "runtime", w["binding"], runs.closure)
    _event(runtime_db, w["root"], w["session"], 99)  # a fence failure planted: a late event of an erased run
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="frozen"):
        _run(runtime_db, w["binding"], "events", events.purge_event_rows)
    assert _rows(runtime_db) == before


def test_a_projection_written_after_the_retirement_is_not_purged(runtime_db):
    from test_dispatch_policy_erasure import _purge as _purge_core
    w = _world(runtime_db)
    runs, _, _ = runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    _purge_core(runtime_db, "runtime", w["binding"], runs.closure)
    _projection(runtime_db, w["root"], w["session"])
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="frozen"):
        _run(runtime_db, w["binding"], "context", context.purge_context_rows)
    assert _rows(runtime_db) == before


@pytest.mark.parametrize("drop", ["events", "context"])
def test_a_manifest_missing_a_member_never_commits(runtime_db, drop):
    w = _world(runtime_db)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, w["binding"], tamper=lambda members: tuple(
            m for m in members if m.custodian != drop)))
    assert _lifecycle(runtime_db, w["binding"])["state"] == "active" and _rows(runtime_db) == before


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    before = _rows(runtime_db)
    for purge in (events.purge_event_rows, context.purge_context_rows):
        with pytest.raises(GuardViolation, match="retir"):
            _run(runtime_db, binding, "x", purge)

    async def same_transaction(engine, purge):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            runs = await runtime.run_census(decision, binding)
            ev = await events.events_census(decision, binding)
            cx = await context.context_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "events", "context"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in (*ev.members, *cx.members))))
            await runtime.write_run_receipts(permit, runs.closure)
            await purge(decision, binding)
    for purge in (events.purge_event_rows, context.purge_context_rows):
        with pytest.raises(GuardViolation, match="commit"):
            runtime_db.run(lambda engine: same_transaction(engine, purge))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before

    census = _run(runtime_db, binding, "events", events.events_census)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await events.check_events_manifest(uow, census)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


@pytest.mark.parametrize("case", ["other_workspace", "null_origin"])
def test_projections_beside_the_workspace_runs_are_kept_and_listed(runtime_db, monkeypatch, case):
    from test_dispatch_policy_erasure import _purge as _purge_core
    w = _world(runtime_db)
    binding, other = w["binding"], _binding()
    outside_run = _planted_run(runtime_db, w["session"], origin=other if case == "other_workspace" else None)
    kept = _projection(runtime_db, outside_run, w["session"])
    before = _rows(runtime_db)
    if case == "other_workspace":
        monkeypatch.setattr(policy, "SHARED_REFERENCE_POLICY", "refuse")
        with pytest.raises(policy.CustodyRefused) as refused:
            _run(runtime_db, binding, "context", context.context_census)
        assert refused.value.custodian == "context" and refused.value.shared == (kept,)
        assert _rows(runtime_db) == before
        monkeypatch.undo()
    runs, _, cx = runtime_db.run(lambda engine: _retire(engine, binding))
    assert cx.projection_ids == (w["projection"],) and not cx.complete
    assert (cx.shared, cx.unattributed) == (((kept,), ()) if case == "other_workspace" else ((), (kept,)))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _run(runtime_db, binding, "context", context.purge_context_rows)
    assert runtime_db.execute(select(HIS).where(HIS.c.projection_id == kept)), "the kept projection survives"
    assert not runtime_db.execute(select(HIS).where(HIS.c.projection_id == w["projection"]))


def test_a_projection_of_the_workspace_runs_under_another_subject_refuses(runtime_db):
    w = _world(runtime_db)
    corrupt = _projection(runtime_db, w["root"], w["session"], subject="u2")
    with pytest.raises(policy.CustodyRefused) as refused:
        _run(runtime_db, w["binding"], "context", context.context_census)
    assert refused.value.residue == (corrupt,)


def test_foreign_workspace_tenant_and_client_rows_are_never_touched(runtime_db):
    from test_dispatch_policy_erasure import _purge as _purge_core
    w = _world(runtime_db)
    binding = w["binding"]
    for seq, scope in enumerate(({"tenant_id": "t2"}, {"client_id": "c2"}), 70):  # same workspace id elsewhere
        twin = binding.model_copy(update=scope)
        kw = {"client_id": twin.client_id, "tenant_id": twin.tenant_id}
        run = _planted_run(runtime_db, w["session"], origin=twin, **kw)  # run, event and projection keys are global
        _sequence(runtime_db, run, **kw)
        _event(runtime_db, run, w["session"], 1, **kw)
        _projection(runtime_db, run, w["session"], **kw)
        _event(runtime_db, w["root"], w["session"], seq, **kw)  # an event row naming this workspace's run id
    before = _rows(runtime_db)
    runs, ev, cx = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _run(runtime_db, binding, "events", events.purge_event_rows)
    _run(runtime_db, binding, "context", context.purge_context_rows)
    after = _rows(runtime_db)
    assert len(after["events"]) == len(before["events"]) - ev.counts["outbox_events"]
    assert len(after["sequences"]) == len(before["sequences"]) - ev.counts["event_sequences"]
    assert len(after["projections"]) == len(before["projections"]) - 1


def test_a_run_origin_owned_by_another_subject_is_corrupt_custody(runtime_db):
    """The workspace's runs are decided by the exact origin; an owner mismatch refuses, never erases."""
    w = _world(runtime_db)
    runtime_db.execute("UPDATE runs SET workspace_owner_subject_id='u2' WHERE run_id=:r", {"r": w["child"]})
    for step in (events.events_census, context.context_census):
        with pytest.raises(GuardViolation, match="owner differs"):
            _run(runtime_db, w["binding"], "x", step)
