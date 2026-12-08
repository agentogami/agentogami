"""item 10 S6.3: the triggers custodian's deletion port, on the real forward migrations.

A schedule belongs to the workspace through the operation that created it (`creation_key` is the creating
operation's id), found through the workspace's runs, live or erased. Its occurrences and receipts go with it.
A claim without its run (`pending` occurrence) refuses; a schedule another creator or workspace owns, or that the
workspace did not create, is kept and listed; scheduled runs of NULL origin are listed. The purge
runs only after the retirement COMMIT, for frozen members only. Triggers write no blobs.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.sql.dml import Delete
from test_dispatch_policy_erasure import _op, _purge as _purge_core
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _planted_run, _units

from agentogami.contracts import GuardViolation, Scope
from agentogami.hosts import trigger_erasure
from agentogami.hosts.trigger_schema import occurrences, receipts, schedules
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.policy import erasure as policy
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

TABLES = {"schedules": schedules, "occurrences": occurrences, "receipts": receipts}


def _schedule(db, op_id, *, owner="u1", schedule_id=None, runs=(), pending=False, client_id="c1", tenant_id="t1"):
    schedule_id = schedule_id or "sch_" + uuid4().hex
    common = dict(client_id=client_id, tenant_id=tenant_id, revision=0)
    principal = {"client_id": client_id, "tenant_id": tenant_id, "subject_id": owner, "kind": "user", "scopes": []}
    db.execute(insert(schedules).values(**common, schedule_id=schedule_id, subject_id=owner, creator=principal,
        trigger_principal=principal, cadence={"interval_s": 60}, timezone="UTC", prompt="secret prompt",
        allowed_tools=[], missed_policy="skip", expires_at="2099-01-01T00:00:00Z", state="active",
        creation_key=op_id, fingerprint="f" * 64))
    for index, run_id in enumerate(runs):
        db.execute(insert(occurrences).values(**common, occurrence_id="o_" + uuid4().hex, schedule_id=schedule_id,
            scheduled_for=f"2026-10-17T00:0{index}:00Z", request_key="trg:" + schedule_id + str(index), run_id=run_id,
            status="admitted", delivery_status="delivered"))
    if pending:
        db.execute(insert(occurrences).values(**common, occurrence_id="o_" + uuid4().hex, schedule_id=schedule_id,
            scheduled_for="2026-10-17T09:00:00Z", request_key="trg:" + schedule_id + "p", run_id=None,
            status="pending", delivery_status="pending"))
    db.execute(insert(receipts).values(**common, receipt_id="r_" + uuid4().hex, schedule_id=schedule_id, tool="t",
        mutation_key="m", fingerprint="f" * 64, result={"secret": "receipt"}))
    return schedule_id


def _rows(db):
    return {name: sorted(repr(sorted(dict(row._mapping).items())) for row in db.execute(select(table)))
            for name, table in TABLES.items()}


def _of(db, schedule_ids):
    return {name: len(db.execute(select(table).where(table.c.schedule_id.in_(sorted(schedule_ids)))))
            for name, table in TABLES.items()}


def _world(db):
    binding = _binding()
    root, session, _ = _bound_root(db, binding)
    op = _op(db, root)
    schedule = _schedule(db, op, runs=[root])
    return {"binding": binding, "root": root, "session": session, "op": op, "schedule": schedule}


async def _retire(engine, binding, *, tamper=None, dispatch=False):
    """`dispatch=True` adds the dispatch custodian to the manifest, as the coordinator does (order tests)."""
    from agentogami.kernel.dispatch import erasure as dispatch_erasure
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        mine = await trigger_erasure.triggers_census(decision, binding)
        members = runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)
        blobs, custodians = (), ("runtime", "triggers")
        if dispatch:
            found = await dispatch_erasure.dispatch_census(decision, binding)
            members += tuple(lifecycle.ManifestMember(**m) for m in found.members)
            blobs = tuple(lifecycle.ManifestBlob(custodian="dispatch", name=n) for n in found.blobs)
            custodians = ("dispatch", "runtime", "triggers")
        if tamper is not None:
            members = tamper(members)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=custodians, members=members, blobs=blobs))
        await runtime.write_run_receipts(permit, runs.closure)
        await trigger_erasure.check_triggers_manifest(decision, mine)
        if dispatch:
            await dispatch_erasure.check_dispatch_manifest(decision, found)
    return runs, mine


def _census(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await trigger_erasure.triggers_census(uow, binding)
    return db.run(go)


def _purge(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await trigger_erasure.purge_trigger_rows(uow, binding)
    return db.run(go)


def test_a_schedule_is_frozen_before_commit_and_purged_after_the_runtime_purge(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding = w["binding"]
    other = _binding()
    other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    foreign = _schedule(runtime_db, _op(runtime_db, other_run), runs=[other_run])
    before = _rows(runtime_db)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.schedule_ids == (w["schedule"],) and mine.complete
    assert mine.counts == {"schedules": 1, "occurrences": 1, "receipts": 1}
    row = _lifecycle(runtime_db, binding)
    assert sum(1 for m in row["manifest"]["members"] if m["custodian"] == "triggers") == 1
    assert _rows(runtime_db) == before, "the retirement transaction deletes no trigger row"

    _purge_core(runtime_db, "runtime", binding, runs.closure)  # the schedule is still found through the receipts

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first triggers DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await trigger_erasure.purge_trigger_rows(uow, binding)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _rows(runtime_db) == before
    monkeypatch.undo()

    assert _purge(runtime_db, binding) == trigger_erasure.TriggersPurge(schedules=1, occurrences=1, receipts=1)
    assert _of(runtime_db, [w["schedule"]]) == dict.fromkeys(TABLES, 0)
    assert _of(runtime_db, [foreign]) == {"schedules": 1, "occurrences": 1, "receipts": 1}
    assert _purge(runtime_db, binding) == trigger_erasure.TriggersPurge(0, 0, 0)  # a replay deletes nothing more


def test_an_unresolved_claim_refuses_with_nothing_written(runtime_db):
    w = _world(runtime_db)
    pending = _schedule(runtime_db, _op(runtime_db, w["root"]), pending=True)
    before = _rows(runtime_db)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, w["binding"])
    assert refused.value.custodian == "triggers" and refused.value.busy == (pending,)
    with pytest.raises(GuardViolation):
        runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    assert _lifecycle(runtime_db, w["binding"])["state"] == "active" and _rows(runtime_db) == before


def test_a_shared_schedule_is_kept_and_listed_and_the_fail_closed_value_refuses(runtime_db, monkeypatch):
    """Created elsewhere; one of its occurrences ran in this workspace: kept, it pins none of the operations."""
    w = _world(runtime_db)
    binding, other = w["binding"], _binding()
    other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    shared = _schedule(runtime_db, _op(runtime_db, other_run), runs=[w["root"]])
    own = w["schedule"]
    kept = _of(runtime_db, [shared])
    before = _rows(runtime_db)
    assert policy.SHARED_REFERENCE_POLICY == "keep_shared"
    monkeypatch.setattr(policy, "SHARED_REFERENCE_POLICY", "refuse")
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, binding)
    assert refused.value.shared == (shared,) and refused.value.busy == ()
    assert _rows(runtime_db) == before
    monkeypatch.undo()
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.schedule_ids == (own,) and mine.shared == (shared,) and not mine.complete
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge(runtime_db, binding)
    assert _of(runtime_db, [own]) == dict.fromkeys(TABLES, 0)
    assert _of(runtime_db, [shared]) == kept, "the shared schedule and its dependents survive untouched"


def test_scheduled_runs_of_null_origin_are_listed_and_never_erased(runtime_db):
    """A scheduled run admitted before origin inheritance carries none; it stays and is listed."""
    w = _world(runtime_db)
    legacy = _planted_run(runtime_db, "trg_session_" + uuid4().hex, origin=None)
    schedule = _schedule(runtime_db, _op(runtime_db, w["root"]), runs=[legacy])
    run_before = runtime_db.rows("runs", "run_id=:r", {"r": legacy})
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    assert set(mine.schedule_ids) == {w["schedule"], schedule} and mine.unattributed_runs == (legacy,)
    assert not mine.complete
    _purge_core(runtime_db, "runtime", w["binding"], runs.closure)
    _purge(runtime_db, w["binding"])
    assert runtime_db.rows("runs", "run_id=:r", {"r": legacy}) == run_before


@pytest.mark.parametrize("drop", ["member"])
def test_a_manifest_missing_a_schedule_never_commits(runtime_db, drop):
    w = _world(runtime_db)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, w["binding"], tamper=lambda members: tuple(
            m for m in members if m.custodian != "triggers")))
    assert _lifecycle(runtime_db, w["binding"])["state"] == "active" and _rows(runtime_db) == before


def test_a_row_written_after_the_retirement_is_not_purged_without_its_frozen_member(runtime_db):
    w = _world(runtime_db)
    runs, _ = runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    _purge_core(runtime_db, "runtime", w["binding"], runs.closure)
    _schedule(runtime_db, _op(runtime_db, w["root"]))  # a late schedule of an erased run: a fence failure planted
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
            mine = await trigger_erasure.triggers_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "triggers"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)))
            await runtime.write_run_receipts(permit, runs.closure)
            await trigger_erasure.purge_trigger_rows(decision, binding)
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before

    mine = _census(runtime_db, binding)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await trigger_erasure.check_triggers_manifest(uow, mine)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


def test_foreign_workspace_tenant_and_client_rows_are_never_touched(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    for scope in ({"tenant_id": "t2"}, {"client_id": "c2"}):  # the same ids elsewhere
        twin = binding.model_copy(update=scope)
        kw = {"client_id": twin.client_id, "tenant_id": twin.tenant_id}
        run = _planted_run(runtime_db, w["session"], origin=twin, **kw)
        _schedule(runtime_db, w["op"], schedule_id=w["schedule"], runs=[w["root"]], **kw)  # same ids, this run id
        _schedule(runtime_db, _op(runtime_db, run, **kw), runs=[run], **kw)
    before = _rows(runtime_db)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge(runtime_db, binding)
    after = _rows(runtime_db)
    assert {name: len(rows) for name, rows in after.items()} == {name: len(rows) - 1 for name, rows in before.items()}


@pytest.mark.parametrize("case", ["other_creator", "also_ran_another_workspace"])
def test_a_kept_schedule_that_pins_a_workspace_operation_refuses_with_its_reason(runtime_db, case):
    """F10: another subject's schedule made by a run of the workspace names the workspace's operation, which
    dispatch could then never delete: the census refuses at once, with the reason, even under keep_shared."""
    w = _world(runtime_db)
    if case == "other_creator":
        pinned = _schedule(runtime_db, _op(runtime_db, w["root"]), owner="u2", runs=[w["root"]])
    else:  # created here, but it also ran a run of another workspace
        other = _binding()
        other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
        pinned = _schedule(runtime_db, _op(runtime_db, w["root"]), runs=[w["root"], other_run])
    before = _rows(runtime_db)
    assert policy.SHARED_REFERENCE_POLICY == "keep_shared"
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, w["binding"])
    assert refused.value.custodian == "triggers" and refused.value.residue == (pinned,)
    assert refused.value.shared == (pinned,) and "created by one of the workspace's operations" in refused.value.reason
    with pytest.raises(GuardViolation):
        runtime_db.run(lambda engine: _retire(engine, w["binding"]))
    assert _lifecycle(runtime_db, w["binding"])["state"] == "active" and _rows(runtime_db) == before


def test_d322_order_a_never_fired_schedule_is_erased_when_dispatch_purges_last_and_dispatch_first_is_refused(runtime_db):
    """Schedules are found only through the workspace's operations. Dispatch purging FIRST would remove
    them, the triggers census would be empty and the schedule (with its receipts, which hold the prompt) would
    survive silently: dispatch's purge refuses while a schedule still names its operations."""
    w = _world(runtime_db)
    never_fired = _schedule(runtime_db, _op(runtime_db, w["root"]))  # no occurrence, no run: only its op links it
    binding = w["binding"]
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding, dispatch=True))
    assert set(mine.schedule_ids) == {w["schedule"], never_fired}
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge_core(runtime_db, "policy", binding)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="triggers custodian"):  # dispatch FIRST: refused, nothing deleted
        _purge_core(runtime_db, "dispatch", binding)
    assert _rows(runtime_db) == before and runtime_db.rows("operations", "op_id=:o", {"o": w["op"]})
    assert _purge(runtime_db, binding) == trigger_erasure.TriggersPurge(schedules=2, occurrences=1, receipts=2)
    _purge_core(runtime_db, "dispatch", binding)  # dispatch LAST: now it may
    assert _of(runtime_db, [w["schedule"], never_fired]) == dict.fromkeys(TABLES, 0)
    assert runtime_db.rows("operations", "op_id=:o", {"o": w["op"]}) == []
