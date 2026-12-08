"""item 10 S6.3: the exec custodian's deletion port, on the real forward migrations.

The workspace's execution journal, code-bridge requests and PR phases are found through its runs (live or
erased). A terminal journal does not prove that Docker resources were removed, so the census and the
purge both refuse unless an injected probe verifies the execution container, its egress-broker container and
volume, and the staging root absent; an unavailable answer refuses too. Unfinished work (a `begun` journal,
a `started` rpc request, a `begun` PR phase) refuses. Scratch offers only the journal owns are frozen by name;
names an artifact row holds are dispatch's. Nothing is removed from Docker or the disk here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.sql.dml import Delete
from test_dispatch_policy_erasure import _artifact, _op, _purge as _purge_core
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _planted_run, _units

from agentogami.capabilities.exec.journal import journal
from agentogami.capabilities.exec.rpc import rpc
from agentogami.contracts import ExecResult, GuardViolation, Scope
from agentogami.hosts import exec_erasure
from agentogami.hosts.pr_phases import phases
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.policy import erasure as policy
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

TABLES = {"journal": journal, "rpc": rpc, "pr_phases": phases}


class Probe:
    """A scripted host: what exists, whether staging is clear, or that nothing can be verified."""

    def __init__(self, present=(), clear=True, error=None):
        self.existing, self.clear, self.error, self.calls = set(present), clear, error, 0

    def present(self, resources):
        self.calls += 1
        if self.error:
            raise RuntimeError(self.error)
        return frozenset(resource for resource in resources if resource in self.existing)

    def staging_clear(self):
        if self.error:
            raise RuntimeError(self.error)
        return self.clear


def _container():
    return "agentogami-exec-" + uuid4().hex


def _scratch(name):
    return {"path": "out.txt", "ref": {"name": name, "sha256": "a" * 64, "size": 3}}


def _journal(db, run_id, op_id, *, state="finished", names=(), container=None, client_id="c1", tenant_id="t1"):
    container = container or _container()
    result = None if state == "begun" else ExecResult(op_id=op_id, exit_code=0, stdout_excerpt="secret stdout",
        stderr_excerpt="", truncated=False, timed_out=False, scratch_files=tuple(_scratch(n) for n in names),
        journal_ref="ref").model_dump(mode="json")
    db.execute(insert(journal).values(client_id=client_id, tenant_id=tenant_id, op_id=op_id, run_id=run_id,
        container_name=container, network_mode="none", fingerprint="f" * 64, journal_ref="ref", state=state,
        image_digest="sha256:" + "1" * 64, argv_hash="2" * 64, egress_used=False, generation=0,
        deadline=datetime.now(timezone.utc) + timedelta(hours=1), request={"argv": ["secret", "argv"]}, limits={},
        result=result, result_hash=None if result is None else "3" * 64))
    return container


def _rpc(db, run_id, op_id, *, state="completed", client_id="c1", tenant_id="t1"):
    db.execute(insert(rpc).values(client_id=client_id, tenant_id=tenant_id, run_id=run_id, parent_op_id=op_id,
        tool_call_id="rpc-" + uuid4().hex + uuid4().hex, tool="read", request_hash="4" * 64, state=state, sequence=1,
        generation=1, args={"secret": "arg"}, result=None if state == "started" else {"secret": "result"},
        result_hash=None if state == "started" else "5" * 64))


def _phase(db, op_id, *, state="finished", client_id="c1", tenant_id="t1"):
    db.execute(insert(phases).values(client_id=client_id, tenant_id=tenant_id, op_id=op_id, digest="6" * 64,
        step="push", state=state, request={"secret": "request"}, receipt=None if state == "begun" else {"ok": 1}))


def _rows(db):
    return {name: sorted(repr(sorted(dict(row._mapping).items())) for row in db.execute(select(table)))
            for name, table in TABLES.items()}


def _world(db):
    """A bound workspace root with an artifact row (a held name) and a full set of finished exec rows."""
    binding = _binding()
    root, session, _ = _bound_root(db, binding)
    op = _op(db, root)
    held = _artifact(db, run_id=root)  # a scratch name an artifact row holds: dispatch's, never frozen here
    free = uuid4().hex
    container = _journal(db, root, op, names=(free, held[1]))
    _rpc(db, root, op)
    _phase(db, op)
    return {"binding": binding, "root": root, "session": session, "op": op, "free": free, "held": held[1],
            "container": container}


async def _retire(engine, binding, probe, *, tamper=None, dispatch=False):
    """`dispatch=True` adds the dispatch custodian to the manifest, as the coordinator does (order tests)."""
    from agentogami.kernel.dispatch import erasure as dispatch_erasure
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        mine = await exec_erasure.exec_census(decision, binding, probe)
        members = runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)
        blobs = tuple(lifecycle.ManifestBlob(custodian="exec", name=n) for n in mine.blobs)
        custodians = ("runtime", "exec")
        if dispatch:
            found = await dispatch_erasure.dispatch_census(decision, binding)
            members += tuple(lifecycle.ManifestMember(**m) for m in found.members)
            blobs += tuple(lifecycle.ManifestBlob(custodian="dispatch", name=n) for n in found.blobs)
            custodians = ("dispatch", "runtime", "exec")
        if tamper is not None:
            members, blobs = tamper(members, blobs)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=custodians, members=members, blobs=blobs))
        await runtime.write_run_receipts(permit, runs.closure)
        await exec_erasure.check_exec_manifest(decision, mine, probe)
        if dispatch:
            await dispatch_erasure.check_dispatch_manifest(decision, found)
    return runs, mine


def _census(db, binding, probe):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await exec_erasure.exec_census(uow, binding, probe)
    return db.run(go)


def _purge(db, binding, probe):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await exec_erasure.purge_exec_rows(uow, binding, probe)
    return db.run(go)


def test_rows_are_frozen_before_commit_probed_again_and_purged_after_the_runtime_purge(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding = w["binding"]
    other = _binding()
    other_run = _planted_run(runtime_db, "brain:" + other.workspace_id, origin=other)
    other_op = _op(runtime_db, other_run)
    _journal(runtime_db, other_run, other_op)
    before = _rows(runtime_db)
    probe = Probe()
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding, probe))
    assert mine.op_ids == (w["op"],) and mine.counts == {"journal": 1, "rpc": 1, "pr_phases": 1}
    assert mine.blobs == (w["free"],), "the artifact row's name is dispatch's, never frozen by exec"
    row = _lifecycle(runtime_db, binding)
    assert {b["name"] for b in row["manifest"]["blobs"] if b["custodian"] == "exec"} == {w["free"]}
    assert sum(1 for m in row["manifest"]["members"] if m["custodian"] == "exec") == 1
    assert _rows(runtime_db) == before, "the retirement transaction deletes no exec row"
    assert probe.calls >= 2, "the census and the manifest check both verified absence"

    _purge_core(runtime_db, "runtime", binding, runs.closure)  # the exec rows are found through the receipts

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first exec DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await exec_erasure.purge_exec_rows(uow, binding, probe)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _rows(runtime_db) == before
    monkeypatch.undo()

    calls = probe.calls
    assert _purge(runtime_db, binding, probe) == exec_erasure.ExecPurge(journal=1, rpc=1, pr_phases=1)
    assert probe.calls > calls, "the purge verified absence again"
    after = _rows(runtime_db)
    assert len(after["journal"]) == len(before["journal"]) - 1 and len(after["rpc"]) == len(before["rpc"]) - 1
    assert len(after["pr_phases"]) == len(before["pr_phases"]) - 1
    assert runtime_db.execute(select(journal).where(journal.c.op_id == other_op)), "another workspace's journal stays"
    assert _purge(runtime_db, binding, probe) == exec_erasure.ExecPurge(0, 0, 0)  # a replay deletes nothing more


@pytest.mark.parametrize("busy", ["journal_begun", "rpc_started", "phase_begun"])
def test_unfinished_work_refuses_with_nothing_written(runtime_db, busy):
    w = _world(runtime_db)
    binding, root = w["binding"], w["root"]
    op = _op(runtime_db, root)
    if busy == "journal_begun":
        _journal(runtime_db, root, op, state="begun")
    elif busy == "rpc_started":
        _rpc(runtime_db, root, op, state="started")
    else:
        _phase(runtime_db, op, state="begun")
    before = _rows(runtime_db)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, binding, Probe())
    assert refused.value.custodian == "exec" and refused.value.busy == (op,)
    with pytest.raises(GuardViolation):
        runtime_db.run(lambda engine: _retire(engine, binding, Probe()))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before


@pytest.mark.parametrize("what", ["container", "broker_container", "broker_volume", "staging", "unverifiable"])
def test_a_resource_that_is_present_or_unverifiable_refuses(runtime_db, what):
    w = _world(runtime_db)
    binding, name = w["binding"], w["container"]
    probe = {"container": Probe(present={("container", name)}),
             "broker_container": Probe(present={("container", name + "-egress")}),
             "broker_volume": Probe(present={("volume", name + "-egress")}),
             "staging": Probe(clear=False), "unverifiable": Probe(error="docker daemon unreachable")}[what]
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="exec"):
        runtime_db.run(lambda engine: _retire(engine, binding, probe))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before
    assert runtime_db.rows("erased_runs", "run_id=:r", {"r": w["root"]}) == []


def test_a_container_that_appears_after_the_commit_stops_the_purge(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding, Probe()))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="still exists"):
        _purge(runtime_db, binding, Probe(present={("container", w["container"])}))
    with pytest.raises(GuardViolation, match="verified"):
        _purge(runtime_db, binding, Probe(error="no docker"))
    assert _rows(runtime_db) == before
    assert _purge(runtime_db, binding, Probe()).journal == 1


@pytest.mark.parametrize("drop", ["member", "name"])
def test_a_manifest_missing_a_member_or_a_name_never_commits(runtime_db, drop):
    w = _world(runtime_db)
    binding = w["binding"]

    def tamper(members, blobs):
        if drop == "member":
            return tuple(m for m in members if m.custodian != "exec"), blobs
        return members, tuple(b for b in blobs if b.name != w["free"])
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, binding, Probe(), tamper=tamper))
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before


def test_a_row_written_after_the_retirement_is_not_purged_without_its_frozen_member(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding, Probe()))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    late = _op(runtime_db, w["root"])  # a fence failure planted: a new execution of an erased run
    _journal(runtime_db, w["root"], late)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="frozen"):
        _purge(runtime_db, binding, Probe())
    assert _rows(runtime_db) == before


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="retir"):
        _purge(runtime_db, binding, Probe())

    async def same_transaction(engine):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            runs = await runtime.run_census(decision, binding)
            mine = await exec_erasure.exec_census(decision, binding, Probe())
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "exec"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members),
                blobs=tuple(lifecycle.ManifestBlob(custodian="exec", name=n) for n in mine.blobs)))
            await runtime.write_run_receipts(permit, runs.closure)
            await exec_erasure.purge_exec_rows(decision, binding, Probe())
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _lifecycle(runtime_db, binding)["state"] == "active" and _rows(runtime_db) == before

    mine = _census(runtime_db, binding, Probe())

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await exec_erasure.check_exec_manifest(uow, mine, Probe())
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


def test_foreign_workspace_tenant_and_client_rows_are_never_touched(runtime_db):
    w = _world(runtime_db)
    binding = w["binding"]
    for scope in ({"tenant_id": "t2"}, {"client_id": "c2"}):  # the same workspace id elsewhere, the same op ids
        twin = binding.model_copy(update=scope)
        kw = {"client_id": twin.client_id, "tenant_id": twin.tenant_id}
        run = _planted_run(runtime_db, w["session"], origin=twin, **kw)
        _journal(runtime_db, w["root"], w["op"], **kw)  # even rows naming this workspace's run id
        _rpc(runtime_db, run, w["op"], **kw)
        _phase(runtime_db, w["op"], **kw)
    before = _rows(runtime_db)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding, Probe()))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    _purge(runtime_db, binding, Probe())
    after = _rows(runtime_db)
    assert {name: len(rows) for name, rows in after.items()} == {name: len(rows) - 1 for name, rows in before.items()}
    for name, table in TABLES.items():  # the tests share a schema: look at this op id only
        mine = "parent_op_id" if name == "rpc" else "op_id"
        assert {(r.client_id, r.tenant_id) for r in runtime_db.execute(
            select(table).where(table.c[mine] == w["op"]))} == {("c1", "t2"), ("c2", "t1")}


def test_a_probe_answer_must_cover_exactly_the_owned_names():
    """The resources asked are the journal's container and the broker pair; no other name is ever inspected."""
    asked = []

    class Spy(Probe):
        def present(self, resources):
            asked.extend(resources)
            return frozenset()
    rows = exec_erasure._Rows({}, [], [], set(), set(), (("container", "x"),))
    import asyncio
    asyncio.run(exec_erasure._verify_absent(rows, Spy()))
    assert asked == [("container", "x")]


class FakeDocker:
    """subprocess.run stand-in: Docker's answers per command, recording every argv."""

    def __init__(self, answers):
        self.answers, self.argv = answers, []

    def __call__(self, command, **kwargs):
        self.argv.append(list(command))
        assert kwargs["stdin"] is not None and kwargs["env"].keys() <= {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        code, err = self.answers(command)

        class Done:
            returncode, stderr = code, err
        return Done()


def test_the_docker_probe_accepts_only_an_explicit_no_such_answer_as_absence(tmp_path):
    name = _container()
    absent = FakeDocker(lambda c: (1, b"Error: No such object: x" if "container" in c else b"Error: No such volume: x"))
    probe = exec_erasure.DockerExecProbe(tmp_path, run=absent)
    resources = (("container", name), ("container", name + "-egress"), ("volume", name + "-egress"))
    assert probe.present(resources) == frozenset()
    assert absent.argv[0][:4] == ["docker", "inspect", "--type", "container"] and absent.argv[2][:3] == [
        "docker", "volume", "inspect"]
    there = exec_erasure.DockerExecProbe(tmp_path, run=FakeDocker(lambda c: (0, b"")))
    assert there.present(resources) == frozenset(resources)
    for stderr in (b"Cannot connect to the Docker daemon", b"permission denied", b""):
        broken = exec_erasure.DockerExecProbe(tmp_path, run=FakeDocker(lambda c, e=stderr: (1, e)))
        with pytest.raises(RuntimeError, match="cannot be verified"):
            broken.present(resources[:1])
    for bad in (("container", "--all"), ("container", "agentogami-exec-" + "g" * 32), ("network", name),
                ("container", name + "-egress; rm")):
        with pytest.raises(GuardViolation):
            absent.argv.clear()
            exec_erasure.DockerExecProbe(tmp_path, run=absent).present((bad,))
        assert absent.argv == [], "an invalid name never reaches Docker"


def test_the_docker_probe_staging_check_sees_any_remaining_execution_directory(tmp_path):
    probe = exec_erasure.DockerExecProbe(tmp_path, run=FakeDocker(lambda c: (1, b"No such object")))
    (tmp_path / "unrelated").mkdir()
    assert probe.staging_clear() is True
    (tmp_path / "agentogami-exec-abc123").mkdir()
    assert probe.staging_clear() is False
    with pytest.raises(RuntimeError, match="unavailable"):
        exec_erasure.DockerExecProbe(tmp_path / "missing").staging_clear()


def test_d322_order_pr_phases_are_erased_when_dispatch_purges_last_and_dispatch_first_is_refused(runtime_db):
    """`pr_phases` are found only through the workspace's operations (their request bodies are the
    owner's). Dispatch purging first would leave them unfindable and undeleted, silently: dispatch refuses."""
    w = _world(runtime_db)
    binding = w["binding"]
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding, Probe(), dispatch=True))
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    before = _rows(runtime_db)
    with pytest.raises(GuardViolation, match="exec custodian"):  # dispatch FIRST: refused, nothing deleted
        _purge_core(runtime_db, "dispatch", binding)
    assert _rows(runtime_db) == before and runtime_db.rows("operations", "op_id=:o", {"o": w["op"]})
    assert _purge(runtime_db, binding, Probe()) == exec_erasure.ExecPurge(journal=1, rpc=1, pr_phases=1)
    _purge_core(runtime_db, "dispatch", binding)  # dispatch LAST
    assert runtime_db.execute(select(phases).where(phases.c.op_id == w["op"])) == []
    assert runtime_db.rows("operations", "op_id=:o", {"o": w["op"]}) == []
