"""item 10 S6.1: runtime's run custodian deletion port, on the real forward migrations.

Runtime's runs are found by their immutable 0027 origin (exact client, tenant, workspace and owner). The
census refuses busy work (a nonterminal run or one related to it, a held lease, an unresolved operation or
approval, a held reservation) and unproved custody (an unverifiable request, a half-recorded origin, an unknown
linked run). It keeps and lists a run of another workspace that shares a conversation, tree or fresh link
(keep_shared by default; any other value refuses) and a related run with no recorded origin (residue, never counted as complete). The identity receipts are written in the canonical binding-owned retirement
transaction, from the frozen manifest; the payload purge (runs, segments, messages, tool-call index) runs only
after that COMMIT, finds every receipt first, never deletes `run_requests`, and replays to the same end.
Runs of another workspace, tenant or client are never touched. Afterwards the S5 lookups answer `RunErased`.

The workspace runs are admitted through the real `_start_authenticated`; their terminal state, children,
history rows and busy markers are planted with SQL, the way a finished execution leaves them.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from runtime_harness import Ports, make_runtime, principal, run_values
from sqlalchemy import insert, select, text
from sqlalchemy.sql.dml import Delete

from agentogami.contracts import GuardViolation, Scope
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.runtime import OPERATOR_SCOPE
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.runtime.inspection import read_inspection
from agentogami.kernel.state import SqlUnitOfWorkFactory, repositories, tables
from agentogami.kernel.state.erased import RunErased
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.kernel.state.session_digest import session_digest

pytestmark = pytest.mark.postgres

OWNER = principal()  # c1 / t1 / u1, the harness's human subject
SCOPE = Scope(client_id="c1", tenant_id="t1")
PAYLOAD_TABLES = ("runs", "run_segments", "messages", "message_tool_calls")


def _erasure():
    from agentogami.kernel.runtime import run_erasure
    return run_erasure


def _binding(**changes):
    return WorkspaceAttribution(workspace_id="ws_" + uuid4().hex[:12], client_id="c1", tenant_id="t1",
                                subject_id="u1", kind="user").model_copy(update=changes)


def _units(engine):
    units = SqlUnitOfWorkFactory(engine)
    units._binding_units = SqlUnitOfWorkFactory(engine)
    return units


async def _register(engine, binding):
    async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
        await lifecycle.register_workspace(uow, binding)


def _history(db, run_id, session_id, *, client_id="c1", tenant_id="t1"):
    """Plant the payload a finished execution leaves: a segment, two messages and a tool-call index row."""
    segment = "seg_" + uuid4().hex
    db.execute(insert(tables.run_segments).values(client_id=client_id, tenant_id=tenant_id, segment_id=segment,
        run_id=run_id, generation=0, sdk_run_id=None, worker="w1", started_at=text("now()"), ended_at=None,
        end_reason=None))
    for idx in (0, 1):
        db.execute(insert(tables.messages).values(client_id=client_id, tenant_id=tenant_id, run_id=run_id, idx=idx,
            session_id=session_id, segment_id=segment, payload={"text": f"secret {idx}"}, sdk_version="1"))
    db.execute(insert(tables.message_tool_calls).values(client_id=client_id, tenant_id=tenant_id, run_id=run_id,
        tool_call_id="call_" + uuid4().hex[:8], message_idx=1, tool_name="search"))


def _finish(db, run_id, status="completed"):
    db.execute("UPDATE runs SET status=:s, result=CAST(:r AS jsonb) WHERE run_id=:id",
               {"s": status, "r": json.dumps({"text": "secret output"}), "id": run_id})


def _bound_root(db, binding, *, session=None, key=None, finish=True):
    """A root admitted by the real authenticated start with the exact workspace origin, then finished."""
    session = session or "brain:" + binding.workspace_id
    key = key or uuid4().hex

    async def go(engine):
        await _register(engine, binding)
        return await make_runtime(engine, Ports())._start_authenticated(
            OWNER, session, "synthetic payload", key, _workspace=binding)
    run_id = db.run(go)
    if finish:
        _finish(db, run_id)
    _history(db, run_id, session)
    return run_id, session, key


def _planted_run(db, session_id, *, origin, root=None, parent=None, status="completed", client_id="c1",
                 tenant_id="t1", request=True):
    """A run row planted with SQL: a child (root/parent), a legacy NULL-origin run or another scope's run."""
    values = run_values(session_id, status, client_id=client_id, tenant_id=tenant_id)
    if root is not None:
        values.update(root_run_id=root, parent_run_id=parent or root)
    values.update(workspace_id=None if origin is None else origin.workspace_id,
                   workspace_owner_subject_id=None if origin is None else origin.subject_id)
    db.execute(insert(tables.runs).values(values))
    if request:
        db.execute(insert(tables.run_requests).values(client_id=client_id, tenant_id=tenant_id, subject_id="u1",
            request_key=request_key_digest(uuid4().hex), fingerprint="f" * 64, run_id=values["run_id"]))
    _history(db, values["run_id"], session_id, client_id=client_id, tenant_id=tenant_id)
    return values["run_id"]


def _count(db, table, run_ids):
    return db.execute(f"SELECT count(*) FROM {table} WHERE run_id = ANY(:ids)", {"ids": list(run_ids)})[0][0]


def _payload(db, run_ids):
    return {name: _count(db, name, run_ids) for name in PAYLOAD_TABLES}


def _rows_of(db, run_ids):
    """Every row any table holds for these runs: equal snapshots mean nothing was written or deleted."""
    seen = {}
    for name, table in sorted(tables.metadata.tables.items()):
        if "run_id" in table.c:
            seen[name] = sorted(repr(sorted(dict(row._mapping).items())) for row in db.execute(
                select(table).where(table.c.run_id.in_(list(run_ids)))))
    return seen


def _lifecycle(db, binding):
    [row] = db.rows("workspace_lifecycle", "client_id=:c AND tenant_id=:t AND workspace_id=:w",
                    {"c": binding.client_id, "t": binding.tenant_id, "w": binding.workspace_id})
    return row


async def _retire(engine, binding, *, members=None, closure=None, retirement_id=None):
    """S8's order in one canonical binding-owned transaction: barrier, census, publish, receipts, COMMIT."""
    erasure = _erasure()
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        census = await erasure.run_census(decision, binding)
        manifest = lifecycle.ErasureManifest(workspace=binding, coverage_digest="a" * 64, custodians=("runtime",),
            members=census.members if members is None else members)
        await lifecycle.publish_retirement(permit, retirement_id=retirement_id or uuid4().hex, manifest=manifest)
        await erasure.write_run_receipts(permit, census.closure if closure is None else closure)
    return census


async def _purge(engine, closure):
    async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
        return await _erasure().purge_run_payloads(uow, closure)


@pytest.fixture
def arm(monkeypatch):
    """Every stored-run payload decoder raises: the port reads identity columns only."""
    def boom(*args, **kwargs):
        raise AssertionError("the run custodian decoded a stored run payload")

    def armed():
        monkeypatch.setattr(repositories, "run_from_row", boom)
        monkeypatch.setattr(repositories.RunRepository, "get", boom)
    return armed


def test_receipts_commit_before_purge_crash_keeps_payload_and_replay_completes(runtime_db, monkeypatch, arm):
    binding = _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    child = _planted_run(runtime_db, "child_" + uuid4().hex, origin=binding, root=root)
    ids = sorted([root, child])
    requests_before = runtime_db.rows("run_requests", "run_id = ANY(:ids) ORDER BY run_id COLLATE \"C\"", {"ids": ids})
    payload_before = _payload(runtime_db, ids)
    assert payload_before == {"runs": 2, "run_segments": 2, "messages": 4, "message_tool_calls": 2}
    arm()

    census = runtime_db.run(lambda engine: _retire(engine, binding))
    assert census.closure.run_ids == tuple(ids) and census.closure.workspace == binding
    assert {m.custodian for m in census.members} == {"runtime"} and len(census.members) == 2
    # Committed with the retirement: receipts exist and the payload is untouched.
    assert _lifecycle(runtime_db, binding)["state"] == "retiring"
    receipts = runtime_db.rows("erased_runs", "run_id = ANY(:ids) ORDER BY run_id COLLATE \"C\"", {"ids": ids})
    assert sorted(r["run_id"] for r in receipts) == ids  # Python order; the rows themselves are COLLATE "C"
    assert _payload(runtime_db, ids) == payload_before
    by_run = {r["run_id"]: r for r in requests_before}
    for receipt in receipts:
        assert receipt["request_fingerprint"] == by_run[receipt["run_id"]]["fingerprint"]
        assert receipt["workspace_id"] == binding.workspace_id and receipt["workspace_owner_subject_id"] == "u1"
        assert receipt["principal_kind"] == "user" and receipt["status"] == "completed"
    root_receipt = next(r for r in receipts if r["run_id"] == root)
    assert root_receipt["session_digest"] == session_digest(SCOPE, session)
    assert root_receipt["run_created_at"] == runtime_db.rows("runs", "run_id=:r", {"r": root})[0]["created_at"]
    assert root_receipt["parent_run_id"] is None and root_receipt["root_run_id"] == root

    # A crash inside the purge, after its first DELETE: the receipts were already visible from another
    # connection, and the rollback leaves the whole payload in place.
    observed = {}

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    observer = runtime_db.engine()
                    try:
                        async with observer.connect() as conn:
                            observed["receipts"] = await conn.scalar(text(
                                "SELECT count(*) FROM erased_runs WHERE run_id = ANY(:ids)"), {"ids": ids})
                    finally:
                        await observer.dispose()
                    raise RuntimeError("synthetic crash after the first payload DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await _erasure().purge_run_payloads(uow, census.closure)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert observed["receipts"] == 2
    assert _payload(runtime_db, ids) == payload_before
    monkeypatch.undo()
    arm()

    runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert _payload(runtime_db, ids) == dict.fromkeys(PAYLOAD_TABLES, 0)
    assert runtime_db.rows("run_requests", "run_id = ANY(:ids) ORDER BY run_id COLLATE \"C\"", {"ids": ids}) == requests_before
    assert len(runtime_db.rows("erased_runs", "run_id = ANY(:ids)", {"ids": ids})) == 2
    # Replays: the purge again, and the retirement transaction again (same frozen manifest), end the same.
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    retirement_id = _lifecycle(runtime_db, binding)["retirement_id"]
    again = runtime_db.run(lambda engine: _retire(engine, binding, members=census.members, closure=census.closure,
                                                  retirement_id=retirement_id))
    assert again.closure.run_ids == ()  # nothing live remains to census
    assert runtime_db.rows("erased_runs", "run_id = ANY(:ids) ORDER BY run_id COLLATE \"C\"", {"ids": ids}) == receipts
    assert _payload(runtime_db, ids) == dict.fromkeys(PAYLOAD_TABLES, 0)


def test_s5_lookups_answer_erased_after_the_purge(runtime_db):
    binding = _binding()
    root, session, key = _bound_root(runtime_db, binding)
    census = runtime_db.run(lambda engine: _retire(engine, binding))
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    operator = principal("op-" + uuid4().hex[:6], scopes=frozenset({OPERATOR_SCOPE}))
    before = runtime_db.snapshot()
    for actor in (OWNER, operator):
        with pytest.raises(RunErased):
            runtime_db.run(lambda engine: make_runtime(engine, Ports()).result(root, actor))
    with pytest.raises(RunErased):
        runtime_db.run(lambda engine: read_inspection(SqlUnitOfWorkFactory(engine), operator, root))
    with pytest.raises(RunErased) as replay:  # the retained request row still names the erased run
        runtime_db.start(OWNER, session, "synthetic payload", key)
    assert replay.value.receipt.run_id == root
    with pytest.raises(RunErased):
        runtime_db.run(lambda engine: make_runtime(engine, Ports())._continue_fresh(root, OWNER, "go on", uuid4().hex))
    assert runtime_db.snapshot() == before, "an erased lookup admitted or wrote nothing"


@pytest.mark.parametrize("busy", ["nonterminal", "lease", "operation", "approval", "reservation"])
def test_busy_run_refuses_retirement_with_nothing_written(runtime_db, busy):
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding, finish=busy != "nonterminal")
    if busy == "lease":
        runtime_db.execute("UPDATE runs SET lease_owner='worker-9', lease_expires_at=now() WHERE run_id=:r", {"r": root})
    elif busy == "operation":
        runtime_db.execute(insert(tables.operations).values(client_id="c1", tenant_id="t1", op_id="op_" + uuid4().hex,
            run_id=root, tool_call_id="call_1", tool="search", tool_version="1", effect="read", args={},
            resource_key=None, preconditions={}, description="d", digest="d" * 64, idempotency_key="k",
            status="unknown", generation=0, admitted_at=text("now()")))
    elif busy == "approval":
        op_id = "op_" + uuid4().hex
        runtime_db.execute(insert(tables.operations).values(client_id="c1", tenant_id="t1", op_id=op_id,
            run_id=root, tool_call_id="call_2", tool="search", tool_version="1", effect="read", args={},
            resource_key=None, preconditions={}, description="d", digest="d" * 64, idempotency_key="k",
            status="rejected", generation=0, admitted_at=text("now()")))
        runtime_db.execute(insert(tables.approvals).values(client_id="c1", tenant_id="t1",
            approval_id="ap_" + uuid4().hex, op_id=op_id, run_id=root, tool="search", tool_version="1",
            digest="d" * 64, requested_by="u1", reviewers=[], policy_revision=1, expires_at=text("now()"),
            revision=0, status="pending"))
    elif busy == "reservation":
        runtime_db.execute(insert(tables.reservations).values(client_id="c1", tenant_id="t1",
            attempt_id="att_" + uuid4().hex, run_id=root, root_run_id=root, segment_id="seg", generation=0,
            purpose="main", currency="USD", bound=10, held=10, scopes=[], status="held"))
    before = _rows_of(runtime_db, [root])
    with pytest.raises(_erasure().RunErasureRefused) as refused:
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert refused.value.busy == (root,) and refused.value.residue == () and refused.value.shared == ()
    assert _lifecycle(runtime_db, binding)["state"] == "active"
    assert _rows_of(runtime_db, [root]) == before and runtime_db.rows("erased_runs", "run_id=:r", {"r": root}) == []


def test_foreign_workspace_tenant_and_client_runs_are_never_touched(runtime_db):
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding)
    other_workspace = _binding()
    same_id_other_tenant = binding.model_copy(update={"tenant_id": "t2"})
    same_id_other_client = binding.model_copy(update={"client_id": "c2"})
    foreign = [
        _planted_run(runtime_db, "brain:" + other_workspace.workspace_id, origin=other_workspace),
        _planted_run(runtime_db, "brain:" + binding.workspace_id, origin=same_id_other_tenant, tenant_id="t2"),
        _planted_run(runtime_db, "brain:" + binding.workspace_id, origin=same_id_other_client, client_id="c2"),
    ]
    before = _rows_of(runtime_db, foreign)
    census = runtime_db.run(lambda engine: _retire(engine, binding))
    assert census.closure.run_ids == (root,)
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert _payload(runtime_db, [root]) == dict.fromkeys(PAYLOAD_TABLES, 0)
    assert _rows_of(runtime_db, foreign) == before


def test_purge_refuses_before_the_retirement_commit_or_without_every_receipt(runtime_db):
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding)
    child = _planted_run(runtime_db, "child_" + uuid4().hex, origin=binding, root=root)
    ids = sorted([root, child])

    async def census_only(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            return await _erasure().run_census(uow, binding)
    census = runtime_db.run(census_only)
    before = _rows_of(runtime_db, ids)
    with pytest.raises(GuardViolation, match="retir"):  # still active: no purge before retirement commits
        runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert _rows_of(runtime_db, ids) == before

    # Receipts are written only through the canonical retirement permit.
    async def plain_receipts(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await _erasure().write_run_receipts(object(), census.closure)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain_receipts)
    # A closure that differs from the frozen manifest refuses inside the retirement transaction (rolled back).
    narrowed = _erasure().RunClosure(workspace=binding, run_ids=(root,))
    with pytest.raises(GuardViolation, match="closure|manifest"):
        runtime_db.run(lambda engine: _retire(engine, binding, closure=narrowed))
    assert _lifecycle(runtime_db, binding)["state"] == "active"

    runtime_db.run(lambda engine: _retire(engine, binding))
    runtime_db.execute("DELETE FROM erased_runs WHERE run_id=:r", {"r": child})  # plant: one receipt missing
    before = _rows_of(runtime_db, ids)
    with pytest.raises(GuardViolation, match="receipt"):
        runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert _rows_of(runtime_db, ids) == before, "no payload row goes before its receipt"


@pytest.mark.parametrize("legacy", ["child", "session"])
def test_null_origin_related_runs_are_kept_and_listed_as_residue(runtime_db, legacy):
    """A legacy run whose origin was never recorded cannot be attributed. It is kept, listed and the
    erasure is not complete; everything attributable is erased. The switch for shared references is irrelevant."""
    binding = _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    if legacy == "child":  # a pre-adoption child: adoption proves roots only
        residue = _planted_run(runtime_db, "child_" + uuid4().hex, origin=None, root=root)
    else:  # a legacy root in the workspace's own conversation, never adopted
        residue = _planted_run(runtime_db, session, origin=None)
    before_residue = _rows_of(runtime_db, [residue])
    census = runtime_db.run(lambda engine: _retire(engine, binding))
    assert census.closure.run_ids == (root,) and census.residue == (residue,) and census.shared == ()
    assert not census.complete
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert _payload(runtime_db, [root]) == dict.fromkeys(PAYLOAD_TABLES, 0)
    assert _rows_of(runtime_db, [residue]) == before_residue, "the unattributable run is untouched"
    assert runtime_db.rows("erased_runs", "run_id=:r", {"r": residue}) == []


def test_an_unverifiable_attributed_run_still_refuses(runtime_db):
    """Not legacy: the origin is recorded but the run cannot be receipted. Fail closed, nothing written."""
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding)
    residue = _planted_run(runtime_db, "child_" + uuid4().hex, origin=binding, root=root, request=False)
    ids = [root, residue]
    before = _rows_of(runtime_db, ids)
    with pytest.raises(_erasure().RunErasureRefused) as refused:
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert refused.value.residue == (residue,) and refused.value.busy == () and refused.value.shared == ()
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows_of(runtime_db, ids) == before


def test_a_linked_run_without_a_row_or_receipt_still_refuses(runtime_db):
    """An admission event of this workspace names a run that has neither a row nor a receipt: custody is
    unproved, so this is not legacy residue but a refusal."""
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding)
    ghost = "run_" + uuid4().hex
    runtime_db.execute(insert(tables.outbox_events).values(
        client_id="c1", tenant_id="t1", event_id="evt_" + uuid4().hex, schema_version=1, seq=1, ts=text("now()"),
        type="run.admitted", session_id="session_" + uuid4().hex, run_id=ghost, root_run_id=ghost,
        parent_run_id=None, payload={"workspace": {"workspace_id": binding.workspace_id}}))
    with pytest.raises(_erasure().RunErasureRefused) as refused:
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert refused.value.residue == (ghost,) and refused.value.busy == () and refused.value.shared == ()
    assert _lifecycle(runtime_db, binding)["state"] == "active"
    assert runtime_db.rows("erased_runs", "run_id=:r", {"r": root}) == []


def test_shared_reference_is_kept_and_listed_by_default_and_refuses_under_the_fail_closed_value(runtime_db, monkeypatch):
    erasure = _erasure()
    from agentogami.kernel.policy import erasure as erasure_policy
    assert erasure_policy.SHARED_REFERENCE_POLICY == "keep_shared"  # The owner's accepted option (b)
    binding, other = _binding(), _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    shared = _planted_run(runtime_db, session, origin=other)  # another workspace's run in this conversation
    ids = [root, shared]
    before, shared_before = _rows_of(runtime_db, ids), _rows_of(runtime_db, [shared])

    # Any value but "keep_shared" refuses (fail closed), lists the shared run and writes nothing.
    monkeypatch.setattr(erasure_policy, "SHARED_REFERENCE_POLICY", "refuse")
    with pytest.raises(erasure.RunErasureRefused) as refused:
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert refused.value.shared == (shared,) and refused.value.busy == () and refused.value.residue == ()
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows_of(runtime_db, ids) == before
    monkeypatch.setattr(erasure_policy, "SHARED_REFERENCE_POLICY", "typo")
    with pytest.raises(erasure.RunErasureRefused):
        runtime_db.run(lambda engine: _retire(engine, binding))
    monkeypatch.undo()

    # The accepted default: erase this workspace's exclusive runs, keep and list the shared one.
    census = runtime_db.run(lambda engine: _retire(engine, binding))
    assert census.closure.run_ids == (root,) and census.shared == (shared,) and census.residue == ()
    assert not census.complete
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert _payload(runtime_db, [root]) == dict.fromkeys(PAYLOAD_TABLES, 0)
    assert _rows_of(runtime_db, [shared]) == shared_before


def test_readers_of_a_remaining_shared_conversation_tolerate_the_erased_runs(runtime_db):
    """/ S6.1 C3: a run of another workspace stays in the conversation (or under the root) of an erased
    run. Its owner-facing result and the operator inspection keep answering; only the erased runs answer
    `RunErased`. (The budget tree row of an erased root is not runtime's: it stays until the budget custodian.)"""
    binding, other = _binding(), _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    sibling = _planted_run(runtime_db, session, origin=other)  # same conversation
    child = _planted_run(runtime_db, "child_" + uuid4().hex, origin=other, root=root)  # under the erased root
    [scope] = runtime_db.rows("budget_scopes", "kind='root_run' AND key=:r", {"r": root})
    runtime_db.execute(insert(tables.budget_scopes).values({**scope, "key": sibling}))
    census = runtime_db.run(lambda engine: _retire(engine, binding))
    assert census.shared == tuple(sorted((sibling, child)))
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    operator = principal("op-" + uuid4().hex[:6], scopes=frozenset({OPERATOR_SCOPE}))
    for kept in (sibling, child):
        assert runtime_db.run(lambda engine: make_runtime(engine, Ports()).result(kept, OWNER)).run_id == kept
        inspection = runtime_db.run(lambda engine: read_inspection(SqlUnitOfWorkFactory(engine), operator, kept))
        assert inspection.run.run_id == kept
    with pytest.raises(RunErased):
        runtime_db.run(lambda engine: make_runtime(engine, Ports()).result(root, OWNER))


@pytest.mark.parametrize("kind", ["shared", "legacy"])
@pytest.mark.parametrize("busy", ["running", "leased"])
def test_a_related_run_that_is_not_finished_refuses_because_its_history_would_lose_runs(runtime_db, kind, busy):
    binding, other = _binding(), _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    related = _planted_run(runtime_db, session, origin=other if kind == "shared" else None,
                           status="running" if busy == "running" else "completed")
    if busy == "leased":
        runtime_db.execute("UPDATE runs SET lease_owner='w1' WHERE run_id=:r", {"r": related})
    before = _rows_of(runtime_db, [root, related])
    with pytest.raises(_erasure().RunErasureRefused) as refused:
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert refused.value.busy == (related,)
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows_of(runtime_db, [root, related]) == before


def test_closure_type_is_exact_and_bounded():
    erasure = _erasure()
    binding = _binding()
    assert erasure.RunClosure(workspace=binding, run_ids=("b", "a")).run_ids == ("a", "b")
    for bad in (("a", "a"), ("",), (1,)):
        with pytest.raises(GuardViolation):
            erasure.RunClosure(workspace=binding, run_ids=bad)
    with pytest.raises(GuardViolation):
        erasure.RunClosure(workspace=binding.model_copy(update={"kind": "service"}), run_ids=())
    with pytest.raises(GuardViolation):
        erasure.RunClosure(workspace=binding, run_ids=tuple(f"r{i}" for i in range(10_001)))
    with pytest.raises(GuardViolation):  # a plain object is not a verified workspace
        erasure.RunClosure(workspace=object(), run_ids=())


def test_the_database_allows_a_message_delete_only_for_a_receipted_retiring_run(runtime_db):
    """0032: the insert-only trigger refuses UPDATE always, and DELETE unless the run's receipt and its
    workspace's retiring/erased lifecycle are visible; so no message can go before its receipt commits."""
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding)
    delete_sql = "DELETE FROM messages WHERE run_id=:r AND idx=0"
    with pytest.raises(Exception, match="insert-only: DELETE refused"):  # no receipt
        runtime_db.execute(delete_sql, {"r": root})
    runtime_db.execute(text("""INSERT INTO erased_runs (client_id, tenant_id, run_id, workspace_id,
        workspace_owner_subject_id, root_run_id, parent_run_id, principal_kind, principal_subject_digest,
        session_digest, status, mode, generation, spec_hash, request_fingerprint, provenance_digest, run_created_at)
        SELECT client_id, tenant_id, run_id, workspace_id, workspace_owner_subject_id, root_run_id, parent_run_id,
        'user', repeat('a', 64), repeat('b', 64), 'completed', mode, generation, spec_hash, repeat('f', 64),
        repeat('c', 64), created_at FROM runs WHERE run_id=:r"""), {"r": root})
    with pytest.raises(Exception, match="insert-only: DELETE refused"):  # receipt, but the workspace is active
        runtime_db.execute(delete_sql, {"r": root})
    runtime_db.execute("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w",
                       {"w": binding.workspace_id})
    with pytest.raises(Exception, match="insert-only: UPDATE refused"):  # an original never changes
        runtime_db.execute("UPDATE messages SET payload='{}' WHERE run_id=:r", {"r": root})
    runtime_db.execute(delete_sql, {"r": root})
    assert _count(runtime_db, "messages", [root]) == 1


_PLANT_RECEIPT = text("""INSERT INTO erased_runs (client_id, tenant_id, run_id, workspace_id,
    workspace_owner_subject_id, root_run_id, parent_run_id, principal_kind, principal_subject_digest, session_digest,
    status, mode, generation, spec_hash, request_fingerprint, provenance_digest, run_created_at)
    SELECT client_id, COALESCE(CAST(:t AS text), tenant_id), run_id, COALESCE(CAST(:w AS text), workspace_id),
    workspace_owner_subject_id, root_run_id, parent_run_id, 'user', repeat('a', 64), repeat('b', 64), 'completed',
    mode, generation, spec_hash, repeat('f', 64), repeat('c', 64), created_at FROM runs WHERE run_id=:r""")


@pytest.mark.parametrize("case, allowed", [
    ("erased", True),            # the lifecycle's final state still admits the (replayed) purge
    ("owner_mismatch", False),   # the lifecycle row's owner is not the receipt's workspace owner
    ("other_tenant", False),     # the receipt and its retiring lifecycle live in another tenant
    ("origin_differs", False),   # the run row still exists with another workspace origin than the receipt
])
def test_the_trigger_joins_receipt_lifecycle_owner_tenant_and_origin_exactly(runtime_db, case, allowed):
    """0032, each case isolated so exactly one trigger condition decides it."""
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding)
    where = {"w": binding.workspace_id}
    if case == "erased":
        runtime_db.execute(_PLANT_RECEIPT, {"r": root, "t": None, "w": None})
        runtime_db.execute("UPDATE workspace_lifecycle SET state='erased' WHERE workspace_id=:w", where)
    elif case == "owner_mismatch":  # run and receipt agree (u1); only the lifecycle owner differs
        runtime_db.execute(_PLANT_RECEIPT, {"r": root, "t": None, "w": None})
        runtime_db.execute("UPDATE workspace_lifecycle SET state='retiring', owner_subject_id='intruder' "
                           "WHERE workspace_id=:w", where)
    elif case == "other_tenant":  # the run row is gone, so only the receipt's tenant condition can refuse
        runtime_db.execute(_PLANT_RECEIPT, {"r": root, "t": "t2", "w": None})
        runtime_db.execute(insert(tables.workspace_lifecycle).values(client_id="c1", tenant_id="t2",
            workspace_id=binding.workspace_id, owner_subject_id="u1", revision=1, state="retiring",
            contract_version=1, custodian_receipts={}))
        runtime_db.execute("DELETE FROM runs WHERE run_id=:r", {"r": root})
    else:  # a receipt naming another retiring workspace of the same owner, while the run row is still W1's
        other = _binding()
        runtime_db.run(lambda engine: _register(engine, other))
        runtime_db.execute(_PLANT_RECEIPT, {"r": root, "t": None, "w": other.workspace_id})
        runtime_db.execute("UPDATE workspace_lifecycle SET state='retiring' WHERE workspace_id=:w",
                           {"w": other.workspace_id})
    delete_sql = "DELETE FROM messages WHERE run_id=:r AND idx=0"
    if allowed:
        runtime_db.execute(delete_sql, {"r": root})
        assert _count(runtime_db, "messages", [root]) == 1
    else:
        with pytest.raises(Exception, match="insert-only: DELETE refused"):
            runtime_db.execute(delete_sql, {"r": root})
        assert _count(runtime_db, "messages", [root]) == 2


def test_purge_refuses_inside_the_retirement_transaction(runtime_db):
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding)
    erasure = _erasure()

    async def same_transaction(engine):
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            census = await erasure.run_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime",), members=census.members))
            await erasure.write_run_receipts(permit, census.closure)
            await erasure.purge_run_payloads(decision, census.closure)
    before = _rows_of(runtime_db, [root])
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows_of(runtime_db, [root]) == before
