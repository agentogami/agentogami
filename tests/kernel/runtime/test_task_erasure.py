"""item 10 S6.3: the tasks custodian's deletion port, on the real forward migrations.

A task belongs to the workspace through the run that created it (`tasks.source_message.run_id`), live or erased.
Its dependents (todos, links, task workspace, files, mutation receipts, starts, automatic resumes) and its
verification results go with it. The census refuses busy work (an active, waiting or verifying task, a pending
start, a started run that is not finished) and a kept task that still holds one of the workspace's operations;
it keeps and lists a task of another owner, with other members, naming a run of another workspace, or
not created by the workspace, and lists the NULL-origin task starter runs it can never erase. The
purge runs only after the retirement COMMIT, BEFORE dispatch's (fk_task_execution_operation), and only for
frozen members; names an artifact row or write intent holds are dispatch's and are never frozen again.
Another workspace's, tenant's or client's tasks are never touched.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.sql.dml import Delete
from test_dispatch_policy_erasure import (
    _approval, _artifact, _grant, _intent, _op, _planted_run, _purge as _purge_core, _world,
)
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _units

from agentogami.contracts import GuardViolation, Scope
from agentogami.hosts import task_erasure
from agentogami.hosts.task_schema import files, links, mutation_receipts, tasks, todos, workspaces
from agentogami.hosts.task_start_schema import automatic_resumes, starts
from agentogami.hosts.verification_schema import results as verification_results
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.policy import erasure as policy
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

TABLES = {"tasks": tasks, "todos": todos, "links": links, "workspaces": workspaces, "files": files,
          "mutation_receipts": mutation_receipts, "starts": starts, "automatic_resumes": automatic_resumes,
          "results": verification_results}


def _task(db, *, creator, owner="u1", members=(), state="open", op=None, tenant_id="t1", client_id="c1",
          names=(), start=None, resume_run=None, result=True, task_id=None):
    """One task and every dependent row the Tasks capability leaves, created by `creator` (a run id)."""
    task_id = task_id or "task_" + uuid4().hex
    common = dict(client_id=client_id, tenant_id=tenant_id, revision=0)
    db.execute(insert(tasks).values(**common, task_id=task_id, owner_subject_id=owner, principal={"subject_id": owner},
        members=list(members), objective="secret objective", source_message={"run_id": creator, "idx": 0, "part": 0},
        constraints=[], done_criteria=[], state=state, scope_snapshot={"allowed_tools": []}, spend_limit=0,
        max_runs=1, auto_resume=False, resume_cap=0, task_session_id="task_session_" + task_id,
        creation_key="k_" + uuid4().hex, fingerprint="f" * 64, execution_scope_operation=op))
    db.execute(insert(todos).values(**common, task_id=task_id, items=[{"text": "secret todo"}]))
    db.execute(insert(links).values(**common, link_id="l_" + uuid4().hex, task_id=task_id, kind="conversation",
        target="s_" + uuid4().hex))
    db.execute(insert(workspaces).values(**common, task_id=task_id, files_revision=1, manifest={"a.txt": "x"}))
    for name in names:
        db.execute(insert(files).values(**common, task_id=task_id, file_id="f_" + uuid4().hex, path="a.txt",
            blob_name=name, sha256="a" * 64, size=3, files_revision=1, deleted=False, write_key="w" + uuid4().hex,
            write_fingerprint="f" * 64, receipt={}))
    db.execute(insert(mutation_receipts).values(**common, task_id=task_id, receipt_id="r_" + uuid4().hex, tool="t",
        mutation_key="m", fingerprint="f" * 64, base_revision=0, result={"secret": "receipt"}))
    if start is not None:
        status, run_id = start
        db.execute(insert(starts).values(client_id=client_id, tenant_id=tenant_id, task_id=task_id, seq=1,
            wake_key="initial", request_key="task:" + task_id + ":1", session_id="task_session_" + task_id,
            input="secret input", principal={"subject_id": owner}, fingerprint="f" * 64, task_revision=0,
            reason="initial", status=status, run_id=run_id))
    if resume_run is not None:
        db.execute(insert(automatic_resumes).values(client_id=client_id, tenant_id=tenant_id, task_id=task_id,
            run_id=resume_run, generation=1, authorization_op_id="op_" + uuid4().hex))
    if result:
        db.execute(insert(verification_results).values(**common, result_id="v_" + uuid4().hex, owner_subject_id=owner,
            task_id=task_id, run_id=creator, op_id="op_x", criteria_hash="c" * 64, gate="done", result="passed",
            task_revision=0, files_revision=0, members=[], evidence={"secret": "evidence"}, receipt={}))
    return task_id


def _rows(db):
    """Every row of the nine tables by primary key: equal maps mean nothing changed."""
    seen = {}
    for name, table in TABLES.items():
        seen[name] = sorted(repr(sorted(dict(row._mapping).items())) for row in db.execute(select(table)))
    return seen


def _rows_of(db, task_ids):
    return {name: sorted(repr(sorted(dict(row._mapping).items())) for row in db.execute(
        select(table).where(table.c.task_id.in_(sorted(task_ids))))) for name, table in TABLES.items()}


def _count(db, task_ids):
    return {name: len(rows) for name, rows in _rows_of(db, task_ids).items()}


def _census(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await task_erasure.tasks_census(uow, binding)
    return db.run(go)


def _purge_tasks(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await task_erasure.purge_tasks_rows(uow, binding)
    return db.run(go)


async def _retire(engine, binding, *, tamper=None):
    """S8's order in one canonical binding-owned transaction, now with the tasks custodian."""
    from agentogami.kernel.dispatch import erasure as dispatch
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        await policy.policy_census(decision, binding)
        found = await dispatch.dispatch_census(decision, binding)
        mine = await task_erasure.tasks_census(decision, binding)
        members = (runs.members + tuple(lifecycle.ManifestMember(**m) for m in found.members)
                   + tuple(lifecycle.ManifestMember(**m) for m in mine.members))
        blobs = (tuple(lifecycle.ManifestBlob(custodian="dispatch", name=n) for n in found.blobs)
                 + tuple(lifecycle.ManifestBlob(custodian="tasks", name=n) for n in mine.blobs))
        if tamper is not None:
            members, blobs = tamper(members, blobs)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("dispatch", "runtime", "tasks"),
            members=members, blobs=blobs))
        await runtime.write_run_receipts(permit, runs.closure)
        await dispatch.check_dispatch_manifest(decision, found)
        await task_erasure.check_tasks_manifest(decision, mine)
    return runs, found, mine


def _flow(db, binding, runs):
    """After COMMIT, S8's order: runtime, policy, tasks, dispatch."""
    _purge_core(db, "runtime", binding, runs.closure)
    _purge_core(db, "policy", binding)
    purged = _purge_tasks(db, binding)
    _purge_core(db, "dispatch", binding)
    return purged


def _legacy_name():
    return uuid4().hex


def test_a_workspace_task_is_frozen_before_commit_and_purged_before_dispatch(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding, root = w["binding"], w["root"]
    own_name = _legacy_name()  # a bytes-first task file: only the tasks custodian knows the name
    task = _task(runtime_db, creator=root, op=w["op"], names=(own_name, w["owned"][1]), start=("admitted", root),
                 resume_run=root)
    other = _binding()
    foreign_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    foreign = _task(runtime_db, creator=foreign_run)
    before = _rows(runtime_db)
    runs, found, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.task_ids == (task,) and mine.complete and mine.shared == () and mine.unattributed_runs == ()
    # Frozen: the legacy name only. A name an artifact row and a write intent hold (w["owned"]) is dispatch's.
    assert mine.blobs == (own_name,) and w["owned"][1] in found.blobs
    row = _lifecycle(runtime_db, binding)
    assert {b["name"] for b in row["manifest"]["blobs"] if b["custodian"] == "tasks"} == {own_name}
    assert sum(1 for m in row["manifest"]["members"] if m["custodian"] == "tasks") == 1
    assert _rows(runtime_db) == before, "the retirement transaction deletes no task row"
    assert mine.counts == {"tasks": 1, "verification_results": 1, "mutation_receipts": 1, "automatic_resumes": 1,
                           "starts": 1, "files": 2, "workspaces": 1, "links": 1, "todos": 1}

    # The runtime purge goes first (C2): the tasks custodian still finds its task through the receipts.
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge_core(runtime_db, "policy", binding)
    with pytest.raises(GuardViolation, match="tasks custodian"):  # the task holds the operation (FK)
        _purge_core(runtime_db, "dispatch", binding)
    assert _rows(runtime_db) == before

    # A crash inside the tasks purge after its first DELETE rolls the whole purge back.
    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first tasks DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await task_erasure.purge_tasks_rows(uow, binding)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _rows(runtime_db) == before
    monkeypatch.undo()

    purged = _purge_tasks(runtime_db, binding)
    assert purged == task_erasure.TasksPurge(tasks=1, todos=1, links=1, workspaces=1, files=2, mutation_receipts=1,
                                             starts=1, automatic_resumes=1, verification_results=1)
    assert _count(runtime_db, [task]) == dict.fromkeys(TABLES, 0)
    assert _count(runtime_db, [foreign])["tasks"] == 1, "another workspace's task is untouched"
    _purge_core(runtime_db, "dispatch", binding)  # now the operation can go
    # Replays delete nothing more; the frozen names stay for S9.
    assert _purge_tasks(runtime_db, binding) == task_erasure.TasksPurge(*(0,) * 9)
    assert {b["name"] for b in _lifecycle(runtime_db, binding)["manifest"]["blobs"] if b["custodian"] == "tasks"} == {own_name}


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    task = _task(runtime_db, creator=w["root"])
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="retir"):  # still active
        _purge_tasks(runtime_db, binding)

    async def same_transaction(engine):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            runs = await runtime.run_census(decision, binding)
            mine = await task_erasure.tasks_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "tasks"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)))
            await runtime.write_run_receipts(permit, runs.closure)
            await task_erasure.purge_tasks_rows(decision, binding)
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before
    assert _count(runtime_db, [task])["tasks"] == 1

    mine = _census(runtime_db, binding)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await task_erasure.check_tasks_manifest(uow, mine)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


@pytest.mark.parametrize("drop", ["member", "name"])
def test_a_manifest_missing_a_task_or_a_name_never_commits(runtime_db, drop):
    w = _world(runtime_db)
    binding = w["binding"]
    name = _legacy_name()
    _task(runtime_db, creator=w["root"], names=(name,))

    def tamper(members, blobs):
        if drop == "member":
            return tuple(m for m in members if m.custodian != "tasks"), blobs
        return members, tuple(b for b in blobs if b.name != name)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, binding, tamper=tamper))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before
    assert runtime_db.rows("erased_runs", "run_id=:r", {"r": w["root"]}) == []


@pytest.mark.parametrize("late, refusal", [
    ("task", "differ from the frozen manifest"),  # a task created after the retirement: no frozen member
    ("name", "frozen"),  # a file name written after it: S9 would never learn it
])
def test_a_row_written_after_the_retirement_is_not_purged_without_its_frozen_member(runtime_db, late, refusal):
    w = _world(runtime_db)
    binding = w["binding"]
    task = _task(runtime_db, creator=w["root"])
    runs, _, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge_core(runtime_db, "policy", binding)
    if late == "task":  # a fence failure planted: a new task of an erased run
        _task(runtime_db, creator=w["root"])
    else:
        runtime_db.execute(insert(files).values(client_id="c1", tenant_id="t1", revision=0, task_id=task,
            file_id="f_" + uuid4().hex, path="b.txt", blob_name=_legacy_name(), sha256="a" * 64, size=3,
            files_revision=2, deleted=False, write_key="w2", write_fingerprint="f" * 64, receipt={}))
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match=refusal):
        _purge_tasks(runtime_db, binding)
    assert _rows(runtime_db) == before


@pytest.mark.parametrize("busy", ["active", "waiting", "verifying", "pending_start", "foreign_run_running"])
def test_busy_work_refuses_with_nothing_written(runtime_db, busy):
    w = _world(runtime_db)
    binding = w["binding"]
    if busy == "pending_start":
        task = _task(runtime_db, creator=w["root"], start=("pending", None))
    elif busy == "foreign_run_running":  # a task starter run: NULL origin, still running
        legacy = _planted_run(runtime_db, "task_session_" + uuid4().hex, origin=None, status="running")
        task = _task(runtime_db, creator=w["root"], start=("admitted", legacy))
    else:
        task = _task(runtime_db, creator=w["root"], state=busy)
    before = _rows(runtime_db)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, binding)
    assert refused.value.custodian == "tasks" and refused.value.busy == (task,)
    assert refused.value.residue == () and refused.value.shared == ()
    with pytest.raises(GuardViolation):
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before


def test_task_starter_runs_of_null_origin_are_listed_and_never_erased(runtime_db):
    """`Runtime._start_task` admits without a workspace origin. The task goes (its starts hold the secret
    input); the finished run stays, is listed, and the erasure is not complete."""
    w = _world(runtime_db)
    binding = w["binding"]
    legacy = _planted_run(runtime_db, "task_session_" + uuid4().hex, origin=None)
    task = _task(runtime_db, creator=w["root"], start=("admitted", legacy))
    run_before = runtime_db.rows("runs", "run_id=:r", {"r": legacy})
    runs, _, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.task_ids == (task,) and mine.unattributed_runs == (legacy,) and not mine.complete
    _flow(runtime_db, binding, runs)
    assert _count(runtime_db, [task]) == dict.fromkeys(TABLES, 0)
    assert runtime_db.rows("runs", "run_id=:r", {"r": legacy}) == run_before


@pytest.mark.parametrize("case", ["other_owner", "other_member", "foreign_run", "not_created_here"])
def test_a_shared_task_is_kept_and_listed_and_the_fail_closed_value_refuses(runtime_db, monkeypatch, case):
    w = _world(runtime_db)
    binding, other = w["binding"], _binding()
    foreign_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    if case == "other_owner":
        shared = _task(runtime_db, creator=w["root"], owner="u2")
    elif case == "other_member":
        shared = _task(runtime_db, creator=w["root"], members=("u2",))
    elif case == "foreign_run":  # created here, but also started a run that belongs to another workspace
        shared = _task(runtime_db, creator=w["root"], start=("admitted", foreign_run))
    else:  # created elsewhere, linked to this conversation
        shared = _task(runtime_db, creator=foreign_run)
        runtime_db.execute(insert(links).values(client_id="c1", tenant_id="t1", revision=0, link_id="l_" + uuid4().hex,
            task_id=shared, kind="conversation", target=w["session"]))
    own = _task(runtime_db, creator=w["root"])
    shared_rows = _rows_of(runtime_db, [shared])
    before = _rows(runtime_db)
    assert policy.SHARED_REFERENCE_POLICY == "keep_shared"
    monkeypatch.setattr(policy, "SHARED_REFERENCE_POLICY", "refuse")
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, binding)
    assert refused.value.custodian == "tasks" and refused.value.shared == (shared,)
    assert refused.value.busy == () and refused.value.residue == ()
    assert _rows(runtime_db) == before
    monkeypatch.undo()

    runs, _, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.task_ids == (own,) and mine.shared == (shared,) and not mine.complete
    _flow(runtime_db, binding, runs)
    assert _count(runtime_db, [own]) == dict.fromkeys(TABLES, 0)
    assert _rows_of(runtime_db, [shared]) == shared_rows, "the shared task and its dependents survive untouched"


def test_a_kept_task_that_holds_the_workspace_operation_refuses(runtime_db):
    """Dispatch could never delete that operation (fk_task_execution_operation): refuse at the census."""
    w = _world(runtime_db)
    binding = w["binding"]
    kept = _task(runtime_db, creator=w["root"], owner="u2", op=w["op"])
    before = _rows(runtime_db)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, binding)
    assert refused.value.residue == (kept,) and refused.value.busy == () and refused.value.shared == (kept,)
    assert "fk_task_execution_operation" in refused.value.reason and "hand over" in str(refused.value)  # F10
    assert _rows(runtime_db) == before


def test_a_name_another_task_holds_ties_the_tasks_together(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    name = _legacy_name()
    mine = _task(runtime_db, creator=w["root"], names=(name,))
    other = _binding()
    other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    holder = _task(runtime_db, creator=other_run, names=(name,))  # another workspace's task holds the same name
    runs, _, census = runtime_db.run(lambda engine: _retire(engine, binding))
    assert census.task_ids == () and census.shared == (mine,) and name not in census.blobs
    _flow(runtime_db, binding, runs)
    assert _count(runtime_db, [mine])["tasks"] == 1 and _count(runtime_db, [holder])["files"] == 1


def test_foreign_workspace_tenant_and_client_tasks_are_never_touched(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    mine = _task(runtime_db, creator=w["root"])
    other = _binding()
    other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    _task(runtime_db, creator=other_run)
    for scope in ({"tenant_id": "t2"}, {"client_id": "c2"}):  # the same workspace id elsewhere
        twin = binding.model_copy(update=scope)
        kw = {"client_id": twin.client_id, "tenant_id": twin.tenant_id}
        run = _planted_run(runtime_db, w["session"], origin=twin, **kw)
        _task(runtime_db, creator=run, **kw)
        _task(runtime_db, creator=w["root"], **kw)  # even one that names this workspace's run id
        _task(runtime_db, creator=run, task_id=mine, **kw)  # the very same task id in another tenant or client
    before = _rows(runtime_db)
    runs, _, census = runtime_db.run(lambda engine: _retire(engine, binding))
    assert census.task_ids == (mine,)
    _flow(runtime_db, binding, runs)
    after = _rows(runtime_db)
    erased = {("results" if name == "verification_results" else name): count for name, count in census.counts.items()}
    assert {name: len(rows) for name, rows in after.items()} == {
        name: len(rows) - erased.get(name, 0) for name, rows in before.items()}, "exactly this task's rows went"
    twins = runtime_db.execute(select(tasks.c.client_id, tasks.c.tenant_id).where(tasks.c.task_id == mine))
    assert sorted(tuple(row) for row in twins) == [("c1", "t2"), ("c2", "t1")]


def test_manifest_blob_names_of_the_tasks_custodian_are_unique_across_custodians(runtime_db):
    """A name dispatch's intent holds is never frozen by tasks as well (S6.2 F6): the manifest would refuse."""
    w = _world(runtime_db)
    binding = w["binding"]
    _task(runtime_db, creator=w["root"], names=(w["published"]["blob_name"], w["legacy"][1]))
    runs, found, mine = runtime_db.run(lambda engine: _retire(engine, binding))
    assert mine.blobs == ()
    assert {w["published"]["blob_name"], w["legacy"][1]} <= set(found.blobs)
