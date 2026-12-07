"""item 10 S6.2: dispatch's and policy's custodian deletion ports, on the real forward migrations.

Dispatch's rows (operations with their payloads and receipts, artifact rows, write intents, attachment sources)
and policy's rows (approvals, session grants) of one workspace are found from durable identities only: the
runs' immutable 0027 origin or, once runtime has purged them, their `erased_runs` receipts (S6.1 carry C2), the
intents' origin, run and session digest, the attachments' conversation. The census refuses busy work (an
unresolved operation, a pending approval, a live grant). It keeps and lists (keep_shared by default, any
other value refuses) a shared reference (a stored name or an attachment of another workspace, with every row
linked to it) and unattributable rows such as a NULL-origin pending intent.
Dispatch's members and EVERY physical name (artifact finals, intent finals and temporaries) are frozen in the
published manifest before COMMIT, so the rows can go after COMMIT while S9 still knows the bytes; the purges
run only after that COMMIT, policy before dispatch (the approvals' foreign key), and replay to the same end.
Another workspace's, tenant's or client's rows are never touched.

The runs are admitted through the real `_start_authenticated`; dispatch/policy rows are planted with SQL the way
the dispatch and policy writers leave them, and one attachment is uploaded through the real owned write port.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import insert, text
from sqlalchemy.sql.dml import Delete
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _planted_run, _units

from agentogami.contracts import GuardViolation, Scope
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.session_digest import session_digest

pytestmark = pytest.mark.postgres

KEYS = {"operations": ("op_id",), "approvals": ("approval_id",), "session_grants": ("grant_id",),
        "artifacts": ("artifact_id",), "attachment_sources": ("artifact_id",),
        "artifact_write_intents": ("client_id", "tenant_id", "intent_id")}


def _mods():
    from agentogami.kernel.dispatch import erasure as dispatch
    from agentogami.kernel.policy import erasure as policy
    from agentogami.kernel.runtime import run_erasure as runtime
    return runtime, dispatch, policy


def _final():
    return uuid4().hex


def _temp():
    return f".tmp_{uuid4().hex}.tmp"


def _op(db, run_id, *, status="succeeded", client_id="c1", tenant_id="t1"):
    op_id = "op_" + uuid4().hex
    db.execute(insert(tables.operations).values(client_id=client_id, tenant_id=tenant_id, op_id=op_id, run_id=run_id,
        tool_call_id="call_" + uuid4().hex[:8], tool="write_note", tool_version="1", effect="write_idempotent",
        args={"text": "secret args"}, resource_key="note:" + uuid4().hex, preconditions={}, description="d", digest="d" * 64,
        idempotency_key="k", status=status, generation=0, admitted_at=text("now()"),
        receipt=None if status in ("awaiting_approval", "admitted", "unknown", "rejected") else {"secret": "receipt"},
        completed_at=None if status in ("awaiting_approval", "admitted", "unknown", "rejected") else text("now()")))
    return op_id


def _approval(db, op_id, run_id, *, status="approved", client_id="c1", tenant_id="t1"):
    approval_id = "ap_" + uuid4().hex
    db.execute(insert(tables.approvals).values(client_id=client_id, tenant_id=tenant_id, approval_id=approval_id,
        op_id=op_id, run_id=run_id, tool="write_note", tool_version="1", digest="d" * 64, requested_by="u1",
        reviewers=[], policy_revision=1, expires_at=text("now()"), revision=0, status=status,
        note="secret note" if status != "pending" else None,
        decided_by=None if status == "pending" else "u1", decided_at=None if status == "pending" else text("now()")))
    return approval_id


def _grant(db, session_id, approval_id, *, live=False, client_id="c1", tenant_id="t1"):
    grant_id = "gr_" + uuid4().hex
    db.execute(insert(tables.session_grants).values(client_id=client_id, tenant_id=tenant_id, grant_id=grant_id,
        session_id=session_id, tool="write_note_" + uuid4().hex[:6], tool_version="1", policy_revision=1,
        granted_by="u1", approval_id=approval_id, ended_at=None if live else text("now()"),
        end_reason=None if live else "session_ended"))
    return grant_id


def _artifact(db, *, run_id=None, name=None, client_id="c1", tenant_id="t1", owner="u1"):
    artifact_id, name = uuid4().hex, name or _final()
    db.execute(insert(tables.artifacts).values(client_id=client_id, tenant_id=tenant_id, artifact_id=artifact_id,
        name=name, sha256="a" * 64, size=3, media_type="text/plain", data_class="internal", owner=owner,
        run_id=run_id, tool_call_id=None))
    return artifact_id, name


def _intent(db, *, origin, run_id=None, session=None, state="published", blob=None, client_id="c1",
            tenant_id="t1"):
    row = dict(client_id=client_id, tenant_id=tenant_id, intent_id=uuid4().hex, owner_subject_id="u1",
               workspace_id=None if origin is None else origin.workspace_id,
               workspace_owner_subject_id=None if origin is None else origin.subject_id, run_id=run_id,
               session_digest=None if session is None else session_digest(
                   Scope(client_id=client_id, tenant_id=tenant_id), session),
               blob_name=blob or _final(), temporary_name=_temp(), sha256="a" * 64, size=3, state=state,
               published_at=text("now()") if state == "published" else None)
    db.execute(insert(tables.artifact_write_intents).values(row))
    return row


def _attachment(db, session_id, *, owner="u1", client_id="c1", tenant_id="t1", ids=None):
    """A legacy (bytes-first, no intent) attachment: three artifact rows and the source row."""
    ids = ids or [_artifact(db, client_id=client_id, tenant_id=tenant_id, owner=owner) for _ in range(3)]
    db.execute(insert(tables.attachment_sources).values(client_id=client_id, tenant_id=tenant_id,
        session_id=session_id, owner=owner, artifact_id=ids[0][0], text_artifact_id=ids[1][0],
        index_artifact_id=ids[2][0], display_name="notes.txt", source_key=uuid4().hex * 2, converter_version="1",
        tokens=3))
    return ids


def _six(db):
    """Every row of the six dispatch/policy tables by key: equal maps mean nothing changed."""
    seen = {}
    for name, key in KEYS.items():
        seen[name] = {tuple(row[k] for k in key): repr(sorted(row.items()))
                      for row in db.rows(name, "true", {})}
    return seen


def _world(db):
    """One workspace with every kind of dispatch/policy row its finished work leaves."""
    binding = _binding()
    root, session, _ = _bound_root(db, binding)
    w = {"binding": binding, "root": root, "session": session}
    w["op"] = _op(db, root)
    w["approval"] = _approval(db, w["op"], root)
    w["grant"] = _grant(db, session, w["approval"])
    w["legacy"] = _artifact(db, run_id=root)  # a pre-port artifact row: no intent, only its final name
    w["owned"] = _artifact(db, run_id=root)
    w["published"] = _intent(db, origin=binding, run_id=root, session=session, blob=w["owned"][1])
    w["pending"] = _intent(db, origin=binding, run_id=root, state="pending")  # crashed before metadata
    w["null_published"] = _intent(db, origin=None, run_id=root)  # adopted root: attributable by its run
    w["race_loser"] = _intent(db, origin=binding, session=session)  # an upload twin's published, row-less intent
    w["attachment"] = _attachment(db, session)
    names = {w["legacy"][1], w["owned"][1], *(name for _, name in w["attachment"])}
    for key in ("published", "pending", "null_published", "race_loser"):
        names.update((w[key]["blob_name"], w[key]["temporary_name"]))
    w["names"] = names
    w["rows"] = {
        "operations": {(w["op"],)}, "approvals": {(w["approval"],)}, "session_grants": {(w["grant"],)},
        "artifacts": {(w["legacy"][0],), (w["owned"][0],), *((i,) for i, _ in w["attachment"])},
        "attachment_sources": {(w["attachment"][0][0],)},
        "artifact_write_intents": {("c1", "t1", w[k]["intent_id"]) for k in (
            "published", "pending", "null_published", "race_loser")}}
    return w


async def _retire(engine, binding, *, tamper=None):
    """S8's order in one canonical binding-owned transaction: barrier, every census, publish (dispatch members
    and names frozen), runtime receipts, dispatch check, COMMIT."""
    runtime, dispatch, policy = _mods()
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        await policy.policy_census(decision, binding)
        found = await dispatch.dispatch_census(decision, binding)
        members = runs.members + tuple(lifecycle.ManifestMember(**member) for member in found.members)
        blobs = tuple(lifecycle.ManifestBlob(custodian="dispatch", name=name) for name in found.blobs)
        if tamper is not None:
            members, blobs = tamper(members, blobs)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("dispatch", "runtime"), members=members,
            blobs=blobs))
        await runtime.write_run_receipts(permit, runs.closure)
        await dispatch.check_dispatch_manifest(decision, found)
    return runs, found


def _purge(db, which, binding, closure=None):
    runtime, dispatch, policy = _mods()

    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            if which == "runtime":
                return await runtime.purge_run_payloads(uow, closure)
            if which == "policy":
                return await policy.purge_policy_rows(uow, binding)
            return await dispatch.purge_dispatch_rows(uow, binding)
    return db.run(go)


def _census(db, which, binding):
    runtime, dispatch, policy = _mods()

    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await (dispatch.dispatch_census if which == "dispatch" else policy.policy_census)(uow, binding)
    return db.run(go)


def _without(before, rows):
    return {name: {key: value for key, value in table.items() if key not in rows.get(name, set())}
            for name, table in before.items()}


def test_names_freeze_before_commit_purges_follow_it_and_replay_after_the_runtime_purge(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding = w["binding"]
    before = _six(runtime_db)
    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    # Every physical name S9 must remove: artifact finals and BOTH names of every intent (pending included).
    assert set(found.blobs) == w["names"]
    assert len(found.members) == 1 + 5 + 4 + 1  # op + 5 artifact rows + 4 intents + 1 attachment source
    row = _lifecycle(runtime_db, binding)
    assert row["state"] == "retiring"
    assert {b["name"] for b in row["manifest"]["blobs"] if b["custodian"] == "dispatch"} == w["names"]
    assert _six(runtime_db) == before, "the retirement transaction deletes no dispatch or policy row"

    # Runtime purges first (C2): the other custodians must still find their rows through erased_runs.
    _purge(runtime_db, "runtime", binding, runs.closure)
    with pytest.raises(GuardViolation, match="approvals"):  # policy's rows hold the operation (FK)
        _purge(runtime_db, "dispatch", binding)
    assert _six(runtime_db) == before

    # A crash inside the dispatch purge after its first DELETE rolls the whole purge back.
    assert _purge(runtime_db, "policy", binding) == _mods()[2].PolicyPurge(approvals=1, session_grants=1)
    after_policy = _six(runtime_db)
    runtime, dispatch, policy = _mods()

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first dispatch DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await dispatch.purge_dispatch_rows(uow, binding)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _six(runtime_db) == after_policy
    monkeypatch.undo()

    purged = _purge(runtime_db, "dispatch", binding)
    assert purged == dispatch.DispatchPurge(operations=1, artifacts=5, attachment_sources=1, artifact_write_intents=4)
    assert _six(runtime_db) == _without(before, w["rows"])
    # Replays delete nothing more and verify absence again; the frozen names stay for S9.
    assert _purge(runtime_db, "dispatch", binding) == dispatch.DispatchPurge(0, 0, 0, 0)
    assert _purge(runtime_db, "policy", binding) == policy.PolicyPurge(0, 0)
    assert _six(runtime_db) == _without(before, w["rows"])
    assert {b["name"] for b in _lifecycle(runtime_db, binding)["manifest"]["blobs"]} == w["names"]


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    before = _six(runtime_db)
    for which in ("dispatch", "policy"):
        with pytest.raises(GuardViolation, match="retir"):  # still active
            _purge(runtime_db, which, binding)
    runtime, dispatch, policy = _mods()

    async def same_transaction(engine, which):
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            runs = await runtime.run_census(decision, binding)
            found = await dispatch.dispatch_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("dispatch", "runtime"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in found.members),
                blobs=tuple(lifecycle.ManifestBlob(custodian="dispatch", name=n) for n in found.blobs)))
            await runtime.write_run_receipts(permit, runs.closure)
            if which == "policy":
                await policy.purge_policy_rows(decision, binding)
            else:
                await dispatch.purge_dispatch_rows(decision, binding)
    for which in ("dispatch", "policy"):
        with pytest.raises(GuardViolation, match="commit"):
            runtime_db.run(lambda engine: same_transaction(engine, which))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _six(runtime_db) == before

    # The dispatch check runs only under the canonical retirement permit.
    found = _census(runtime_db, "dispatch", binding)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await dispatch.check_dispatch_manifest(uow, found)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


@pytest.mark.parametrize("drop", ["member", "temporary_name", "final_name"])
def test_a_manifest_missing_a_member_or_a_name_never_commits(runtime_db, drop):
    w = _world(runtime_db)
    binding = w["binding"]
    temp = w["pending"]["temporary_name"]

    def tamper(members, blobs):
        if drop == "member":
            return tuple(m for m in members if m.custodian != "dispatch") + tuple(
                m for m in members if m.custodian == "dispatch")[1:], blobs
        missing = temp if drop == "temporary_name" else w["legacy"][1]
        return members, tuple(b for b in blobs if b.name != missing)
    before = _six(runtime_db)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, binding, tamper=tamper))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _six(runtime_db) == before
    assert runtime_db.rows("erased_runs", "run_id=:r", {"r": w["root"]}) == []


@pytest.mark.parametrize("late, refusal", [
    ("operation", "differ from the frozen manifest"),  # no stored name: only the member check decides
    ("artifact", "frozen"),  # its unfrozen name refuses too (S9 would never learn it)
])
def test_a_row_written_after_the_retirement_is_not_purged_without_its_frozen_member(runtime_db, late, refusal):
    w = _world(runtime_db)
    binding = w["binding"]
    runtime_db.run(lambda engine: _retire(engine, binding))
    _purge(runtime_db, "policy", binding)
    if late == "operation":  # a fence failure planted: a new row of an erased run
        _op(runtime_db, w["root"])
    else:
        _artifact(runtime_db, run_id=w["root"])
    before = _six(runtime_db)
    with pytest.raises(GuardViolation, match=refusal):
        _purge(runtime_db, "dispatch", binding)
    assert _six(runtime_db) == before


@pytest.mark.parametrize("busy", ["unknown", "admitted", "awaiting_approval", "pending_approval", "live_grant"])
def test_busy_work_or_authority_refuses_with_nothing_written(runtime_db, busy):
    runtime, dispatch, policy = _mods()
    w = _world(runtime_db)
    binding, root = w["binding"], w["root"]
    if busy == "pending_approval":
        op = _op(runtime_db, root, status="rejected")
        expected, which = _approval(runtime_db, op, root, status="pending"), "policy"
    elif busy == "live_grant":
        expected, which = _grant(runtime_db, w["session"], w["approval"], live=True), "policy"
    else:
        expected, which = _op(runtime_db, root, status=busy), "dispatch"
    before = _six(runtime_db)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, which, binding)
    assert refused.value.custodian == which and refused.value.busy == (expected,)
    assert refused.value.residue == () and refused.value.shared == ()
    with pytest.raises(GuardViolation):  # the whole retirement refuses (runtime or this custodian first)
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _six(runtime_db) == before


def _finish_flow(db, w, found, runs):
    """What S8 does after COMMIT: runtime, policy, then dispatch, each in its own unit."""
    _purge(db, "runtime", w["binding"], runs.closure)
    _purge(db, "policy", w["binding"])
    return _purge(db, "dispatch", w["binding"])


@pytest.mark.parametrize("link", ["run", "session"])
def test_a_null_origin_pending_intent_is_kept_and_listed_as_residue(runtime_db, link):
    """Its writer was never under the workspace writer fence, so its bytes are unproved. It is kept and
    listed, its names are not frozen (S9 must not remove what this erasure cannot vouch for) and the rest of
    the workspace is erased."""
    w = _world(runtime_db)
    binding = w["binding"]
    residue = _intent(runtime_db, origin=None, state="pending",
                      run_id=w["root"] if link == "run" else None, session=w["session"] if link == "session" else None)
    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    assert found.residue == (residue["intent_id"],) and found.shared == () and not found.complete
    assert residue["blob_name"] not in found.blobs and residue["temporary_name"] not in found.blobs
    assert set(found.blobs) == w["names"]
    purged = _finish_flow(runtime_db, w, found, runs)
    assert purged.artifact_write_intents == 4  # the four world intents; the legacy one stays
    left = runtime_db.rows("artifact_write_intents", "intent_id=:i", {"i": residue["intent_id"]})
    assert len(left) == 1 and left[0]["state"] == "pending"


def test_residue_spreads_to_the_artifact_row_holding_the_same_name(runtime_db):
    """An artifact row stored under the final name of a kept NULL-origin intent is kept too (one unit)."""
    w = _world(runtime_db)
    binding = w["binding"]
    kept_artifact, name = _artifact(runtime_db, run_id=w["root"])
    residue = _intent(runtime_db, origin=None, state="pending", run_id=w["root"], blob=name)
    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    assert set(found.residue) == {residue["intent_id"], kept_artifact}
    assert name not in found.blobs
    _finish_flow(runtime_db, w, found, runs)
    assert len(runtime_db.rows("artifacts", "artifact_id=:a", {"a": kept_artifact})) == 1
    assert len(runtime_db.rows("artifact_write_intents", "intent_id=:i", {"i": residue["intent_id"]})) == 1


_SHARED_CASES = ["name_held_by_other_intent", "attachment_of_other_session", "intent_of_other_workspace",
                 "artifact_of_other_run"]


def _shared_case(db, w, case):
    binding, other = w["binding"], _binding()
    if case == "name_held_by_other_intent":  # another workspace's intent reserves this artifact's name
        name = _final()
        shared = _artifact(db, run_id=w["root"], name=name)[0]
        _intent(db, origin=other, blob=name)
        return shared, "artifacts", name
    if case == "attachment_of_other_session":  # another conversation's attachment names this run's artifact
        shared = _artifact(db, run_id=w["root"])[0]
        _attachment(db, "brain:" + other.workspace_id, ids=[(shared, None), _artifact(db), _artifact(db)])
        return shared, "artifacts", None
    if case == "intent_of_other_workspace":  # another origin's write tied to this workspace's run
        row = _intent(db, origin=other, run_id=w["root"])
        return row["intent_id"], "artifact_write_intents", row["blob_name"]
    other_run = _planted_run(db, "brain:" + other.workspace_id, origin=other)  # another workspace's run's artifact
    intent = _intent(db, origin=binding, run_id=w["root"])
    shared = _artifact(db, run_id=other_run, name=intent["blob_name"])[0]
    return shared, "artifacts", intent["blob_name"]


@pytest.mark.parametrize("case", _SHARED_CASES)
def test_a_shared_reference_is_kept_and_listed_and_the_fail_closed_value_refuses(runtime_db, monkeypatch, case):
    runtime, dispatch, policy = _mods()
    w = _world(runtime_db)
    binding = w["binding"]
    shared, table, name = _shared_case(runtime_db, w, case)
    before = _six(runtime_db)
    assert policy.SHARED_REFERENCE_POLICY == "keep_shared"  # the owner's accepted option (b)
    # Any other value refuses (fail closed) and lists the shared row; nothing is written.
    monkeypatch.setattr(policy, "SHARED_REFERENCE_POLICY", "refuse")
    with pytest.raises(policy.CustodyRefused) as refused:
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert refused.value.custodian == "dispatch" and shared in refused.value.shared
    assert refused.value.busy == () and refused.value.residue == ()
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _six(runtime_db) == before
    monkeypatch.undo()

    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    assert shared in found.shared and not found.complete and found.residue == ()
    if name is not None:
        assert name not in found.blobs
    _finish_flow(runtime_db, w, found, runs)
    pk = "intent_id" if table == "artifact_write_intents" else "artifact_id"
    assert len(runtime_db.rows(table, f"{pk}=:k", {"k": shared})) == 1, "the shared row survives"
    # The exclusive world rows are gone.
    assert runtime_db.rows("artifacts", "artifact_id=:a", {"a": w["legacy"][0]}) == []
    assert runtime_db.rows("operations", "op_id=:o", {"o": w["op"]}) == []


def test_shared_marking_spreads_from_an_attachment_source_to_its_text_and_index_artifacts(runtime_db):
    """S6.2 F4: a source whose owner is not the workspace owner is shared; its text and index artifacts are one
    unit with it, so they stay too (and none of their names is frozen)."""
    w = _world(runtime_db)
    binding = w["binding"]
    ids = _attachment(runtime_db, w["session"], owner="u2")
    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    assert set(found.shared) == {i for i, _ in ids}
    assert not {name for _, name in ids} & set(found.blobs)
    _finish_flow(runtime_db, w, found, runs)
    for artifact_id, _ in ids:
        assert len(runtime_db.rows("artifacts", "artifact_id=:a", {"a": artifact_id})) == 1
    assert len(runtime_db.rows("attachment_sources", "artifact_id=:a", {"a": ids[0][0]})) == 1


def test_shared_marking_spreads_from_an_artifact_to_its_source_and_siblings(runtime_db):
    """The other direction: the text artifact is held by another conversation's source; its own source and the
    index artifact stay with it."""
    w = _world(runtime_db)
    binding, other = w["binding"], _binding()
    ids = _attachment(runtime_db, w["session"])
    _attachment(runtime_db, "brain:" + other.workspace_id,
                ids=[_artifact(runtime_db), (ids[1][0], ids[1][1]), _artifact(runtime_db)])
    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    assert {i for i, _ in ids} <= set(found.shared)
    assert not {name for _, name in ids} & set(found.blobs)
    _finish_flow(runtime_db, w, found, runs)
    assert len(runtime_db.rows("attachment_sources", "artifact_id=:a", {"a": ids[0][0]})) == 1
    for artifact_id, _ in ids:
        assert len(runtime_db.rows("artifacts", "artifact_id=:a", {"a": artifact_id})) == 1


def test_a_grant_issued_by_an_outside_approval_is_kept_and_listed(runtime_db, monkeypatch):
    """Policy honours the same switch: an ended grant on the workspace's conversation that an approval outside
    the workspace issued is shared. Default: kept and listed. Fail-closed value: refused with nothing written."""
    runtime, dispatch, policy = _mods()
    w = _world(runtime_db)
    binding, other = w["binding"], _binding()
    other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    outside = _grant(runtime_db, w["session"], _approval(runtime_db, _op(runtime_db, other_run), other_run))
    before = _six(runtime_db)
    monkeypatch.setattr(policy, "SHARED_REFERENCE_POLICY", "refuse")
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, "policy", binding)
    assert refused.value.custodian == "policy" and refused.value.shared == (outside,)
    assert refused.value.busy == () and refused.value.residue == ()
    monkeypatch.undo()
    census = _census(runtime_db, "policy", binding)
    assert census.shared == (outside,) and not census.complete and w["grant"] in census.grant_ids
    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge(runtime_db, "runtime", binding, runs.closure)
    assert _purge(runtime_db, "policy", binding) == policy.PolicyPurge(approvals=1, session_grants=1)
    assert len(runtime_db.rows("session_grants", "grant_id=:g", {"g": outside})) == 1
    assert runtime_db.rows("session_grants", "grant_id=:g", {"g": w["grant"]}) == []
    assert _six(runtime_db)["session_grants"].keys() >= before["session_grants"].keys() - {(w["grant"],)}


def test_foreign_workspace_tenant_and_client_rows_are_never_touched(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    other = _binding()
    other_root = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    _op(runtime_db, other_root)
    _artifact(runtime_db, run_id=other_root)
    _intent(runtime_db, origin=other, run_id=other_root)
    _attachment(runtime_db, "brain:" + other.workspace_id)
    for scope in ({"tenant_id": "t2"}, {"client_id": "c2"}):  # the same workspace id elsewhere
        twin = binding.model_copy(update=scope)
        kw = {"client_id": twin.client_id, "tenant_id": twin.tenant_id}
        run = _planted_run(runtime_db, w["session"], origin=twin, **kw)
        op = _op(runtime_db, run, **kw)
        _grant(runtime_db, w["session"], _approval(runtime_db, op, run, **kw), **kw)
        _artifact(runtime_db, run_id=run, **kw)
        _intent(runtime_db, origin=twin, run_id=run, session=w["session"], **kw)
        _intent(runtime_db, origin=None, run_id=run, state="pending", **kw)
        _attachment(runtime_db, w["session"], **kw)
    before = _six(runtime_db)
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge(runtime_db, "policy", binding)
    _purge(runtime_db, "dispatch", binding)
    _purge(runtime_db, "runtime", binding, runs.closure)
    assert _six(runtime_db) == _without(before, w["rows"])


def test_manifest_blob_names_are_exact_bounded_and_owned():
    binding = _binding()
    base = dict(workspace=binding, coverage_digest="a" * 64, custodians=("dispatch",), members=())
    for bad in ("../x", "/abs", "", ".hidden", "a b"):
        with pytest.raises(Exception):
            lifecycle.ManifestBlob(custodian="dispatch", name=bad)
    name = lifecycle.ManifestBlob(custodian="dispatch", name=_final())
    temp = lifecycle.ManifestBlob(custodian="dispatch", name=_temp())
    manifest = lifecycle.ErasureManifest(**base, blobs=(temp, name))
    document, _ = lifecycle._manifest_identity(manifest, binding)
    assert [b["name"] for b in document["blobs"]] == sorted([name.name, temp.name])
    with pytest.raises(GuardViolation, match="blob"):  # one name, one custodian, once
        lifecycle._manifest_identity(lifecycle.ErasureManifest(**base, blobs=(name, name)), binding)
    with pytest.raises(GuardViolation, match="blob"):  # a custodian the manifest does not cover
        lifecycle._manifest_identity(lifecycle.ErasureManifest(**base, blobs=(
            lifecycle.ManifestBlob(custodian="tasks", name=_final()),)), binding)
    with pytest.raises(Exception):
        lifecycle.ErasureManifest(**base, blobs=tuple(
            lifecycle.ManifestBlob(custodian="dispatch", name=f"{i:032x}") for i in range(20_001)))


def test_a_real_owned_upload_freezes_every_name_the_store_holds(runtime_db, tmp_path):
    """The owned port's real upload (three intents, three blobs): the census names every file in the store."""
    from test_owned_attachments import _upload
    from test_owned_attachments import _world as owned_world

    async def go(engine):
        world = await owned_world(engine, tmp_path)
        await _upload(world)
        return world
    world = runtime_db.run(go)
    files = {path.name for path in Path(world.root).iterdir()}
    assert len(files) == 3
    found = _census(runtime_db, "dispatch", world.binding)
    intents = runtime_db.rows("artifact_write_intents", "client_id=:c", {"c": world.client})
    assert len(intents) == 3 and files <= set(found.blobs)
    assert set(found.blobs) == {n for i in intents for n in (i["blob_name"], i["temporary_name"])}
    assert len(found.members) == 3 + 3 + 1  # three artifact rows, three intents, one attachment source
