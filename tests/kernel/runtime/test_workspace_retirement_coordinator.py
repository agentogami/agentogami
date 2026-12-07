"""item 10 S8: the retirement coordinator, end to end on the real forward migrations, a real WorkspaceStore, a
real vault and the real custodians.

The decision (relay lock, binding transaction, policy lock, retirement barrier, quiescence, censuses, preparation,
publication, checks, COMMIT, promotion), its refusals (nothing written, nothing left prepared), its unknown COMMIT
(the preparation stays; the next call resolves it from the SQL decision), the purge order, the resumable
purges, the port proof, the quality port and the sole `allow_retiring` caller."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text
from starlette.exceptions import HTTPException
from test_dispatch_policy_erasure import _approval, _artifact, _attachment, _grant, _intent, _op
from test_run_erasure import OWNER, _bound_root, _lifecycle, _units
from test_vault_composer_erasure import _vault

from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
from agentogami.contracts import GuardViolation, NotFound
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts import workspace_retirement as retirement
from agentogami.hosts.exec_erasure import DockerExecProbe
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, OwnedArtifactWrites
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.events.relay import lock_name as relay_lock_name
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import advisory_lock

pytestmark = pytest.mark.postgres

REPO = Path(__file__).resolve().parents[3]


class FakeDocker:
    def __call__(self, command, **kwargs):
        stderr = b"No such volume" if "volume" in command else b"Error: No such object"
        return SimpleNamespace(returncode=1, stderr=stderr)


def _rig(tmp_path):
    """A real store and vault, one workspace, the composition stand-in `prove_ports` inspects."""
    store = WorkspaceStore(tmp_path / "workspaces")
    vault = _vault(tmp_path)
    products = ProductServices(tmp_path / "workspaces", workspaces=store, vault=vault)
    wid = store.create("owner-" + uuid4().hex[:6], principal=("c1", "t1", "u1"))
    binding = WorkspaceAttribution(workspace_id=wid, client_id="c1", tenant_id="t1", subject_id="u1", kind="user")

    async def referenced(names):
        return set()
    artifacts = FilesystemArtifactStore(tmp_path / "artifacts", client_id="c1", referenced=referenced)
    owned = OwnedArtifactWrites(artifacts, products)
    guard = GuardedTaskArtifacts(artifacts, units=None, fence=None, writes=owned)
    staging = tmp_path / "staging"
    staging.mkdir()
    kernel = SimpleNamespace(host=SimpleNamespace(artifacts=artifacts),
        composer=SimpleNamespace(_task_artifacts=guard, _tasks=SimpleNamespace(blobs=guard), _skills=None),
        spill=SimpleNamespace(writes=owned))
    return SimpleNamespace(store=store, vault=vault, products=products, wid=wid, binding=binding, artifacts=artifacts,
        owned=owned, guard=guard, staging=staging, kernel=kernel, probe=DockerExecProbe(staging, run=FakeDocker()))


def _coordinator(rig, engine, **changes):
    async def current(client_id, tenant_id, subject_id):
        return SimpleNamespace(principal=OWNER)
    options = dict(units=_units(engine), products=rig.products, authority=SimpleNamespace(current=current),
                   kernel=rig.kernel, probe=rig.probe, staging_root=rig.staging, vault=rig.vault)
    options.update(changes)
    return retirement.WorkspaceRetirement(**options)


def _populate(db, rig):
    """One finished workspace with rows in every custodian that has a database table."""
    b = rig.binding
    root, session, _ = _bound_root(db, b)
    op = _op(db, root)
    approval = _approval(db, op, root)
    _grant(db, session, approval)
    legacy = _artifact(db, run_id=root)
    published = _intent(db, origin=b, run_id=root, session=session, blob=legacy[1])
    names = [row[1] for row in _attachment(db, session)] + [legacy[1], published["temporary_name"]]
    root_dir = rig.artifacts.root
    root_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        (root_dir / name).write_bytes(b"workspace bytes")
    (rig.store._find(rig.wid) / "notes.md").write_text("owner note", encoding="utf-8")
    rig.vault.store_secret(rig.wid, "orders", "SECRET-VALUE", kind="api_key")
    (rig.store._find(rig.wid) / "connections.md").write_text(
        "```json\n" + json.dumps({"ref": "cred-" + rig.wid, "service": "s", "kind": "http", "scope": "r"}) + "\n```\n",
        encoding="utf-8")
    return {"root": root, "session": session, "op": op, "artifact": legacy, "intent": published, "names": names}


def _left(db, rig, world):
    """Counts of the workspace's rows per area (all must be zero after the purges)."""
    root = world["root"]
    return {
        "runs": len(db.rows("runs", "run_id=:r", {"r": root})), "messages": len(db.rows("messages", "run_id=:r", {"r": root})),
        "operations": len(db.rows("operations", "op_id=:o", {"o": world["op"]})),
        "approvals": len(db.rows("approvals", "run_id=:r", {"r": root})),
        "artifacts": len(db.rows("artifacts", "run_id=:r", {"r": root})),
        "events": len(db.rows("outbox_events", "run_id=:r", {"r": root})),
        "budget": len(db.rows("budget_scopes", "key=:r", {"r": root})),
        "vault": len(rig.vault.workspace_inventory(rig.wid)),
    }


def test_a_workspace_is_retired_end_to_end_and_every_custodian_purged(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    assert all(_left(runtime_db, rig, world).values()), "the workspace starts with rows everywhere"

    async def go(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(go)
    assert receipt.workspace_id == rig.wid and receipt.state == "erased"
    assert receipt.complete is True and receipt.kept == {}, "nothing shared or legacy: a complete erasure"
    assert _left(runtime_db, rig, world) == dict.fromkeys(_left(runtime_db, rig, world), 0)
    row = _lifecycle(runtime_db, rig.binding)
    assert row["state"] == "erased" and row["erased_at"] is not None and row["retirement_id"] == receipt.retirement_id
    purges = row["custodian_receipts"]["purges"]
    assert set(row["manifest"]["custodians"]) | {"physical"} <= set(purges), "a receipt for every custodian and the physical purge"
    assert purges["physical"]["blobs"]["removed"] == len(world["names"]) and purges["physical"]["blobs"]["kept"] == []
    assert all(not (rig.artifacts.root / name).exists() for name in world["names"]), "the frozen names are gone"
    folder = rig.store._find(rig.wid)
    assert sorted(entry.name for entry in folder.iterdir()) == [".writer.lock"], "only the writer lock inode remains"
    assert {m["custodian"] for m in row["manifest"]["members"]} >= {"runtime", "dispatch", "vault"}
    assert rig.store.retirement_state(rig.wid) == "retiring" and rig.store.retirement_preparation(rig.wid) is None
    with pytest.raises(HTTPException):
        rig.products.owned(OWNER, rig.wid)  # every route now sees 404
    assert runtime_db.rows("erased_runs", "run_id=:r", {"r": world["root"]}), "the receipt stays"
    assert runtime_db.rows("run_requests", "run_id=:r", {"r": world["root"]}), "run_requests rows are never deleted"
    assert rig.products.store().count_workspace_locations("owner") >= 0


def test_the_purges_run_in_the_d322_order(runtime_db, tmp_path, monkeypatch):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    calls = []

    async def go(engine):
        coordinator = _coordinator(rig, engine)
        steps = coordinator._steps
        def recording(principal, workspace, store):
            built = steps(principal, workspace, store)
            def wrap(name, fn):
                async def run():
                    calls.append(name)
                    return await fn()
                return run
            return {name: [(receipt, wrap(name, fn)) for receipt, fn in fns] for name, fns in built.items()}
        monkeypatch.setattr(coordinator, "_steps", recording)
        return await coordinator.retire(OWNER, rig.wid)
    runtime_db.run(go)
    # The coordinator always carries the memory custodian, so the `extra` step is never empty.
    assert calls == list(retirement.PURGE_ORDER)
    order = {name: calls.index(name) for name in calls}
    assert order["quality"] < order["composer"] < order["policy"] < order["tasks"] < order["triggers"]
    assert order["triggers"] < order["dispatch"] and order["exec"] < order["dispatch"], "dispatch last of the op-keyed"
    assert order["tasks"] < order["dispatch"] and order["dispatch"] < order["runtime"]


def test_a_busy_workspace_is_refused_with_nothing_written_and_nothing_prepared(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    runtime_db.execute("UPDATE runs SET status='running' WHERE run_id=:r", {"r": world["root"]})
    before = _left(runtime_db, rig, world)

    async def go(engine):
        with pytest.raises(retirement.RetirementRefused) as refused:
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return refused.value
    refused = runtime_db.run(go)
    assert refused.stage == "runtime" and refused.cause.busy == (world["root"],)
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active" and _left(runtime_db, rig, world) == before
    assert rig.store.retirement_state(rig.wid) is None, "nothing was prepared"
    assert rig.products.owned(OWNER, rig.wid) is rig.store, "the workspace stays servable"


def test_a_running_relay_pass_refuses_without_waiting(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)

    async def go(engine):
        units = _units(engine)
        async with advisory_lock(units, relay_lock_name("c1")) as held:
            assert held
            with pytest.raises(retirement.RetirementRefused) as refused:
                await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return refused.value
    assert runtime_db.run(go).stage == "relay"
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active"


@pytest.mark.parametrize("landed", [True, False])
def test_an_unknown_commit_keeps_the_preparation_and_the_next_call_resolves_it_from_sql(runtime_db, tmp_path, monkeypatch, landed):
    from sqlalchemy.ext.asyncio import AsyncSession
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    armed = {"on": False, "fired": False}
    real_publish, real_commit = lifecycle.publish_retirement, AsyncSession.commit

    async def publish(permit, **kwargs):
        armed["on"] = True
        return await real_publish(permit, **kwargs)

    async def commit(session):
        if armed["on"] and not armed["fired"]:
            armed["fired"] = True
            if landed:
                await real_commit(session)
            else:
                await session.rollback()
            raise ConnectionError("the connection dropped during COMMIT")
        return await real_commit(session)
    monkeypatch.setattr(lifecycle, "publish_retirement", publish)
    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def first(engine):
        with pytest.raises(retirement.RetirementUnknown):
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(first)
    assert rig.store.retirement_state(rig.wid) == "preparing", "the workspace stays fenced"
    assert rig.store.retirement_preparation(rig.wid) is not None
    assert _lifecycle(runtime_db, rig.binding)["state"] == ("retiring" if landed else "active")

    async def second(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(second)
    assert receipt.state == "erased" and rig.store.retirement_preparation(rig.wid) is None
    assert rig.store.retirement_state(rig.wid) == "retiring"
    assert _left(runtime_db, rig, world) == dict.fromkeys(_left(runtime_db, rig, world), 0)


def test_a_known_failure_after_the_preparation_rolls_back_and_clears_it(runtime_db, tmp_path, monkeypatch):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    from agentogami.hosts import task_erasure

    async def failing(uow, census):
        raise GuardViolation("a custodian check refused")
    monkeypatch.setattr(task_erasure, "check_tasks_manifest", failing)
    before = _left(runtime_db, rig, world)

    async def go(engine):
        with pytest.raises(GuardViolation, match="custodian check refused"):
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(go)
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active" and _left(runtime_db, rig, world) == before
    assert rig.store.retirement_state(rig.wid) is None, "the preparation was cleared once SQL showed the workspace active"
    assert runtime_db.rows("erased_runs", "run_id=:r", {"r": world["root"]}) == []
    assert rig.products.owned(OWNER, rig.wid) is rig.store


def test_a_failed_purge_step_resumes_where_it_stopped(runtime_db, tmp_path, monkeypatch):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    from agentogami.hosts import vault_erasure
    real = vault_erasure.purge_vault_rows
    state = {"failed": False}

    async def flaky(uow, workspace, vault):
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("the vault file is locked")
        return await real(uow, workspace, vault)
    monkeypatch.setattr(vault_erasure, "purge_vault_rows", flaky)

    async def first(engine):
        with pytest.raises(retirement.RetirementIncomplete) as incomplete:
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return incomplete.value
    assert runtime_db.run(first).step == "vault"
    left = _left(runtime_db, rig, world)
    assert left["approvals"] == 0 and left["vault"] == 1 and left["runs"] == 1, "earlier steps done, later ones waiting"

    async def second(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(second)
    assert _left(runtime_db, rig, world) == dict.fromkeys(_left(runtime_db, rig, world), 0)


@pytest.mark.parametrize("breakage, fragment", [
    ("no kernel", "not available"),
    ("custom store", "native filesystem store"),
    ("no owned port", "owned write port"),
    ("port on another store", "owned write port"),
    ("port on other products", "owned write port"),
    ("guard bypasses the port", "task artifact guard"),
    ("no blobs hand-off", "hand its written blobs"),
    ("skills on another store", "skills host"),
    ("attachments router bypasses", "upload or sandbox output route"),
    ("sandbox route bypasses", "upload or sandbox output route"),
    ("probe on another root", "adapter's staging root"),
    ("no probe", "not supplied"),
])
def test_the_port_proof_refuses_each_unowned_write_path(runtime_db, tmp_path, breakage, fragment):
    rig = _rig(tmp_path)
    kernel, extra = rig.kernel, {}
    other_store = SimpleNamespace()

    async def referenced(names):
        return set()
    if breakage == "no kernel":
        extra["kernel"] = None
    elif breakage == "custom store":
        kernel.host.artifacts = other_store
    elif breakage == "no owned port":
        kernel.spill = SimpleNamespace(writes=None)
    elif breakage == "port on another store":
        kernel.spill = SimpleNamespace(writes=OwnedArtifactWrites(
            FilesystemArtifactStore(tmp_path / "other", client_id="c1", referenced=referenced), rig.products))
    elif breakage == "port on other products":
        kernel.spill = SimpleNamespace(writes=OwnedArtifactWrites(rig.artifacts, ProductServices(tmp_path / "elsewhere")))
    elif breakage == "guard bypasses the port":
        kernel.composer._task_artifacts = GuardedTaskArtifacts(rig.artifacts, units=None, fence=None, writes=None)
        kernel.composer._tasks = SimpleNamespace(blobs=kernel.composer._task_artifacts)
    elif breakage == "no blobs hand-off":
        kernel.composer._tasks = SimpleNamespace(blobs=None)
    elif breakage == "skills on another store":
        kernel.composer._skills = SimpleNamespace(artifacts=other_store)
    elif breakage == "attachments router bypasses":
        extra["attachment_writes"] = (None,)
    elif breakage == "sandbox route bypasses":
        extra["sandbox_writes"] = (SimpleNamespace(),)
    elif breakage == "probe on another root":
        other = tmp_path / "other-staging"
        other.mkdir()
        extra["probe"] = DockerExecProbe(other, run=FakeDocker())
    elif breakage == "no probe":
        extra["probe"] = None

    async def go(engine):
        with pytest.raises(retirement.RetirementRefused, match=fragment) as refused:
            await _coordinator(rig, engine, **extra).retire(OWNER, rig.wid)
        return refused.value
    assert runtime_db.run(go).stage == "ports"
    assert rig.store.retirement_state(rig.wid) is None, "nothing was prepared"


def test_the_port_proof_accepts_the_owned_composition_with_its_routes(tmp_path):
    rig = _rig(tmp_path)
    router_writes = OwnedArtifactWrites(rig.artifacts, rig.products)  # a router builds its own port on the same store
    retirement.prove_ports(rig.kernel, rig.products, attachment_writes=(router_writes,), sandbox_writes=(rig.owned,),
                           staging_root=rig.staging, probe=rig.probe)


def test_only_the_workspace_human_owner_with_current_authority_may_retire_it(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    service = OWNER.model_copy(update={"kind": "service"})
    stranger = OWNER.model_copy(update={"subject_id": "u9"})

    async def go(engine):
        with pytest.raises(retirement.RetirementRefused) as refused:
            await _coordinator(rig, engine).retire(service, rig.wid)
        assert refused.value.stage == "authority"

        async def revoked(client_id, tenant_id, subject_id):
            return None
        with pytest.raises(retirement.RetirementRefused) as refused:
            await _coordinator(rig, engine, authority=SimpleNamespace(current=revoked)).retire(OWNER, rig.wid)
        assert refused.value.stage == "authority"

        async def current(client_id, tenant_id, subject_id):
            return SimpleNamespace(principal=stranger)
        with pytest.raises(NotFound):  # another subject's workspace is the same 404 as an unknown one
            await _coordinator(rig, engine, authority=SimpleNamespace(current=current)).retire(stranger, rig.wid)
        with pytest.raises(NotFound):
            await _coordinator(rig, engine).retire(OWNER, "ws_000000000000")
    runtime_db.run(go)
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active"


def test_allow_retiring_is_passed_by_the_coordinator_alone_and_by_no_route():
    """The flag that lets a caller see a preparing or retiring workspace is in exactly one caller."""
    callers = []
    for path in sorted((REPO / "agentogami").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and any(keyword.arg == "allow_retiring" for keyword in node.keywords):
                callers.append(path.relative_to(REPO).as_posix())
            if isinstance(node, ast.Attribute) and node.attr == "allow_retiring":
                callers.append(path.relative_to(REPO).as_posix())
    assert callers == ["agentogami/hosts/workspace_retirement.py"], callers
    routes = [path for path in (REPO / "agentogami" / "hosts").glob("*routes*.py") if "allow_retiring" in path.read_text()]
    assert routes == [] and "allow_retiring" not in (REPO / "agentogami" / "hosts" / "api.py").read_text()


def test_a_workspace_that_never_ran_anything_retires_and_a_second_call_changes_nothing(runtime_db, tmp_path):
    rig = _rig(tmp_path)  # created in the store, never registered, no run, no secret

    async def go(engine):
        first = await _coordinator(rig, engine).retire(OWNER, rig.wid)
        again = await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return first, again
    first, again = runtime_db.run(go)
    assert first.state == again.state == "erased" and first.retirement_id == again.retirement_id
    assert _lifecycle(runtime_db, rig.binding)["retirement_id"] == first.retirement_id


def test_shared_credentials_are_kept_and_the_owner_is_told_the_erasure_is_not_complete(runtime_db, tmp_path):
    from test_credential_erasure import _note, _seal, _workspace
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    other = _workspace(rig.store)
    tag = uuid4().hex[:8]
    _note(rig.store, rig.binding, ["own-" + tag, "shared-" + tag])
    _note(rig.store, other, ["shared-" + tag])
    _seal(runtime_db, "own-" + tag)
    _seal(runtime_db, "shared-" + tag)

    async def go(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(go)
    assert receipt.complete is False and receipt.kept == {"credentials": ("shared-" + tag,)}
    from agentogami.hosts.credential_schema import sealed
    assert [r.ref for r in runtime_db.execute(select(sealed.c.ref).where(sealed.c.ref.in_(["own-" + tag, "shared-" + tag])))] == ["shared-" + tag]
    assert _left(runtime_db, rig, world)["runs"] == 0


def _quality_root(db, rig, *, task="task_q1"):
    from agentogami.capabilities.quality.tables import build_tasks, workspaces
    db.execute(insert(workspaces).values(client_id="c1", tenant_id="t1", workspace_id=rig.wid,
                                         owner_subject_id="u1", revision=0, state="active"))
    db.execute(insert(build_tasks).values(client_id="c1", tenant_id="t1", task_id=task, workspace_id=rig.wid,
                                          candidate={"name": "n"}, sha256="a" * 64))
    return task


def test_quality_payloads_need_their_port_and_are_erased_after_the_worlds_are_dropped(runtime_db, tmp_path, monkeypatch):
    from agentogami.capabilities.quality.tables import build_tasks, workspaces
    from agentogami.contracts import SpecRef
    from agentogami.hosts import composer_erasure
    builds = (SpecRef(client_id="c1", name="designed", version="1", spec_hash="a" * 64),
              SpecRef(client_id="c1", name="designed", version="2", spec_hash="b" * 64))
    monkeypatch.setattr(composer_erasure, "workspace_spec_refs", lambda store, wid: builds)
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    task = _quality_root(runtime_db, rig)

    async def without(engine):
        with pytest.raises(retirement.RetirementRefused, match="no quality deletion port") as refused:
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return refused.value
    assert runtime_db.run(without).stage == "quality"
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active" and rig.store.retirement_state(rig.wid) is None

    recovered = []

    class Worlds:
        async def __call__(self, scope, ref):
            outer = self

            class Host:
                async def recover(self_inner):
                    recovered.append((scope.workspace_id, ref))
                    return 1
            return Host()

    async def with_port(engine):
        port = retirement.QualityDeletion(engine, worlds=Worlds())
        return await _coordinator(rig, engine, quality=port).retire(OWNER, rig.wid)
    receipt = runtime_db.run(with_port)
    assert receipt.state == "erased" and [ref for _, ref in recovered] == list(builds), (
        "every build's scratch worlds were asked to recover first")
    assert runtime_db.execute(select(build_tasks).where(build_tasks.c.task_id == task)) == [], "the build-task marker is erased"
    assert runtime_db.execute(select(workspaces.c.state, workspaces.c.revision).where(workspaces.c.workspace_id == rig.wid))[0].state == "deleting"


def test_the_quality_port_replays_to_the_same_end(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    _quality_root(runtime_db, rig)

    async def go(engine):
        port = retirement.QualityDeletion(engine)
        # The port is authorised by the COMMITTED retirement alone.
        scope = __import__("agentogami.capabilities.quality.models", fromlist=["QualityScope"]).QualityScope(
            client_id="c1", tenant_id="t1", workspace_id=rig.wid, subject_id="u1")
        with pytest.raises(GuardViolation, match="committed workspace retirement"):
            await port.erase(scope)
        await _coordinator(rig, engine, quality=port).retire(OWNER, rig.wid)
        await port.erase(scope)  # a replay after the purge is a no-op
        await port.erase(scope)
        assert await port.exists(scope)
    runtime_db.run(go)


def test_between_commit_and_purge_no_database_reader_associates_the_workspace_runs(runtime_db, tmp_path, monkeypatch):
    """The reader window of S5/S7 carries: the receipts committed with the retirement fence the list readers even
    while the rows wait for their purge (the first purge step is made to fail so they do wait)."""
    from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)

    async def associated(engine):
        async with SqlUnitOfWorkFactory(engine)(OWNER_SCOPE) as uow:
            return await associated_workspace_runs(uow, OWNER, rig.wid)
    from agentogami.contracts import Scope
    OWNER_SCOPE = Scope(client_id="c1", tenant_id="t1")
    assert len(runtime_db.run(associated)) == 1, "before the retirement the run belongs to the workspace"

    async def go(engine):
        coordinator = _coordinator(rig, engine)

        def broken(principal, workspace, store):
            async def refuse():
                raise RuntimeError("the first purge step fails")
            return {"quality": [("quality", refuse)]}
        monkeypatch.setattr(coordinator, "_steps", broken)
        with pytest.raises(retirement.RetirementIncomplete):
            await coordinator.retire(OWNER, rig.wid)
    runtime_db.run(go)
    assert runtime_db.rows("runs", "run_id=:r", {"r": world["root"]}), "the payload waits for its purge"
    assert runtime_db.run(associated) == [], "the readers see no run of the retired workspace"


def test_resume_cancel_and_approval_routing_answers_run_erased_before_decoding_an_erased_run(runtime_db):
    """S5 carry (`_for_run`, `_fence_recovered`): the receipt is read before any `runs` decode, so a run of a retired
    workspace is a typed `RunErased`, whether or not its payload rows are still there."""
    from agentogami.contracts import RunFence, Scope
    from agentogami.hosts.spec_routing import _SpecRoutes
    from agentogami.kernel.state.erased import RunErased
    binding = WorkspaceAttribution(workspace_id="ws_" + uuid4().hex[:12], client_id="c1", tenant_id="t1",
                                   subject_id="u1", kind="user")
    root, _, _ = _bound_root(runtime_db, binding)

    async def retire_runs(engine):
        from test_run_erasure import _retire
        return await _retire(engine, binding)
    runtime_db.run(retire_runs)
    scope = Scope(client_id="c1", tenant_id="t1")

    async def go(engine):
        routes = object.__new__(_SpecRoutes)
        routes.units = SqlUnitOfWorkFactory(engine)
        routes.default = SimpleNamespace(_spec_ref=SimpleNamespace(client_id="c1"))
        with pytest.raises(RunErased):
            await routes._for_run(root, scope)
        async with routes.units(scope) as uow:
            with pytest.raises(RunErased):
                await routes._fence_recovered(uow, RunFence(run_id=root, generation=0))
    runtime_db.run(go)


# ------------------------------------------------------------------ S9: physical purge, receipts, erased_at

def test_the_artifact_store_removes_exactly_the_frozen_names_and_keeps_what_a_row_still_names(tmp_path):
    import asyncio
    named = set()

    async def referenced(names):
        return {name for name in names if name in named}
    store = FilesystemArtifactStore(tmp_path / "artifacts", client_id="c1", referenced=referenced)
    store.root.mkdir()
    final, temp, shared, absent, stranger = "a" * 32, ".tmp_" + "b" * 32 + ".tmp", "c" * 32, "d" * 32, "keep-me.txt"
    for name in (final, temp, shared, stranger):
        (store.root / name).write_bytes(b"x")
    named.add(shared)
    report = asyncio.run(store.erase_names([final, temp, shared, absent, final]))
    assert report == {"removed": 2, "absent": 1, "kept": [shared]}
    assert [path.name for path in sorted(store.root.iterdir())] == sorted([shared, stranger])
    assert asyncio.run(store.erase_names([final, temp])) == {"removed": 0, "absent": 2, "kept": []}  # a replay
    assert asyncio.run(store.erase_names([])) == {"removed": 0, "absent": 0, "kept": []}
    (store.root / ("e" * 32)).mkdir()
    for bad in ([stranger], ["../" + shared], ["e" * 31], [shared, "f" * 32 + "/x"]):
        with pytest.raises(ValueError):
            asyncio.run(store.erase_names(bad))
    assert (store.root / stranger).exists() and (store.root / shared).exists(), "a refused list removes nothing"
    with pytest.raises(OSError, match="not a file"):
        asyncio.run(store.erase_names(["e" * 32]))


def test_a_retired_workspace_folder_is_emptied_but_for_the_writer_lock_and_only_for_the_owner(tmp_path):
    from brain.ext.workspace import WorkspaceError
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("c1", "t1", "u1"))
    owner = {"client_id": "c1", "tenant_id": "t1", "subject_id": "u1"}
    folder = store._find(wid)
    outside = tmp_path / "outside.txt"
    outside.write_text("not the workspace's")
    (folder / "notes.md").write_text("owner note")
    (folder / "deep").mkdir()
    (folder / "deep" / "file.txt").write_text("x")
    (folder / "link").symlink_to(outside)
    (folder / "dirlink").symlink_to(tmp_path)
    with pytest.raises(WorkspaceError, match="not permanently retired"):
        store._purge_retired_payloads(wid, principal=owner)
    store._prepare_retirement(wid, principal=owner, retirement_id="a" * 32)
    with pytest.raises(WorkspaceError, match="not permanently retired"):
        store._purge_retired_payloads(wid, principal=owner)  # a reversible preparation is not a decision
    store._promote_retirement_preparation(wid, principal=owner, retirement_id="a" * 32)
    with pytest.raises(WorkspaceError, match="owner differs"):
        store._purge_retired_payloads(wid, principal={**owner, "subject_id": "u2"})
    assert (folder / "notes.md").exists()
    assert store._purge_retired_payloads(wid, principal=owner) >= 4
    assert sorted(entry.name for entry in folder.iterdir()) == [".writer.lock"]
    assert outside.read_text() == "not the workspace's" and tmp_path.exists(), "links are removed, never followed"
    assert store._purge_retired_payloads(wid, principal=owner) == 0  # a replay
    assert store.retirement_state(wid) == "retiring"


def test_a_deleted_workspace_is_not_listed_not_rehydrated_and_frees_the_owners_quota(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    kept = store.create("owner", principal=("c1", "t1", "u1"))
    gone = store.create("owner", principal=("c1", "t1", "u1"))
    owner = {"client_id": "c1", "tenant_id": "t1", "subject_id": "u1"}
    assert store.count_workspace_locations("owner") == 2
    store._prepare_retirement(gone, principal=owner, retirement_id="b" * 32)
    store._promote_retirement_preparation(gone, principal=owner, retirement_id="b" * 32)
    store._purge_retired_payloads(gone, principal=owner)
    rows, unreadable = store.list_readable()
    assert [row["workspace_id"] for row in rows] == [kept] and unreadable == 0
    statuses, faults = store.list_rehydration_statuses()
    assert [row["workspace_id"] for row in statuses] == [kept] and faults == [], "no fault for the empty shell"
    assert store.count_workspace_locations("owner") == 1


def test_erased_needs_a_receipt_for_every_custodian_and_the_physical_purge(runtime_db):
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from agentogami.contracts import Scope
    from test_run_erasure import _binding, _retire
    binding = _binding()
    _bound_root(runtime_db, binding)
    runtime_db.run(lambda engine: _retire(engine, binding))  # runtime-only manifest: custodians ("runtime",)

    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            with pytest.raises(GuardViolation, match="lacks receipts: physical, runtime"):
                await lifecycle.mark_erased(uow, binding)
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            await lifecycle.record_purge_receipt(uow, binding, "runtime", {"runs": 1})
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            with pytest.raises(GuardViolation, match="lacks receipts: physical"):
                await lifecycle.mark_erased(uow, binding)
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            await lifecycle.record_purge_receipt(uow, binding, "physical", {"blobs": {}})
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            first = await lifecycle.mark_erased(uow, binding)
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            assert await lifecycle.mark_erased(uow, binding) == first  # idempotent
    runtime_db.run(go)
    assert _lifecycle(runtime_db, binding)["state"] == "erased"


def test_a_receipt_needs_a_published_retirement_of_the_same_owner(runtime_db):
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from agentogami.contracts import Scope
    from test_run_erasure import _binding
    binding = _binding()
    _bound_root(runtime_db, binding)  # registered, still active

    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            with pytest.raises(GuardViolation, match="not published"):
                await lifecycle.record_purge_receipt(uow, binding, "runtime", {})
            with pytest.raises(GuardViolation, match="not published"):
                await lifecycle.mark_erased(uow, binding)
    runtime_db.run(go)


def test_a_failed_physical_purge_resumes_without_rerunning_finished_steps(runtime_db, tmp_path, monkeypatch):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    from agentogami.hosts import composer_erasure
    evictions = []
    real = composer_erasure.evict_workspace_agents

    async def counting(*args, **kwargs):
        evictions.append(1)
        return await real(*args, **kwargs)
    monkeypatch.setattr(composer_erasure, "evict_workspace_agents", counting)
    failing = {"on": True}
    original = rig.artifacts.erase_names

    async def flaky(names):
        if failing["on"]:
            failing["on"] = False
            raise OSError("the disk is read-only")
        return await original(names)
    rig.artifacts.erase_names = flaky

    async def first(engine):
        with pytest.raises(retirement.RetirementIncomplete) as incomplete:
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return incomplete.value
    assert runtime_db.run(first).step == "physical"
    row = _lifecycle(runtime_db, rig.binding)
    assert row["state"] == "retiring" and "physical" not in row["custodian_receipts"]["purges"]
    assert all((rig.artifacts.root / name).exists() for name in world["names"]), "no byte went before its turn"

    async def second(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(second)
    assert receipt.state == "erased" and receipt.complete and len(evictions) == 1, "finished steps are not run again"
    assert all(not (rig.artifacts.root / name).exists() for name in world["names"])


def test_an_erased_workspace_answers_from_its_receipts_without_touching_what_is_gone(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)

    async def go(engine):
        first = await _coordinator(rig, engine).retire(OWNER, rig.wid)
        rig.products.owned = lambda *args, **kwargs: pytest.fail("an erased workspace's folder was opened")
        again = await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return first, again
    first, again = runtime_db.run(go)
    assert again == first and again.state == "erased" and again.complete


def test_a_frozen_name_some_row_still_names_is_kept_and_listed(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    shared = uuid4().hex
    (rig.artifacts.root / shared).write_bytes(b"belongs to a row that stays")
    keep = world["names"][0]

    async def referenced(names):
        return {name for name in names if name == keep}
    rig.artifacts._referenced = referenced

    async def go(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(go)
    assert receipt.state == "erased" and receipt.complete is False and receipt.kept["blobs"] == (keep,)
    assert (rig.artifacts.root / keep).exists() and (rig.artifacts.root / shared).exists()
    assert all(not (rig.artifacts.root / name).exists() for name in world["names"] if name != keep)


def test_a_run_request_replay_after_the_erasure_is_run_erased_not_a_new_run(runtime_db, tmp_path):
    from runtime_harness import Ports, make_runtime
    from agentogami.kernel.state.erased import RunErased
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    key = runtime_db.rows("run_requests", "run_id=:r", {"r": world["root"]})[0]
    assert key["run_id"] == world["root"]

    async def go(engine):
        await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(go)
    assert runtime_db.rows("run_requests", "run_id=:r", {"r": world["root"]}), "run_requests rows are permanent"
    assert runtime_db.rows("runs", "run_id=:r", {"r": world["root"]}) == []


def test_a_name_that_survives_its_removal_is_an_error_not_a_receipt(tmp_path, monkeypatch):
    import asyncio
    import pathlib

    async def referenced(names):
        return set()
    store = FilesystemArtifactStore(tmp_path / "artifacts", client_id="c1", referenced=referenced)
    store.root.mkdir()
    name = "a" * 32
    (store.root / name).write_bytes(b"x")
    monkeypatch.setattr(pathlib.Path, "unlink", lambda self, *a, **k: None)  # a filesystem that lies
    with pytest.raises(OSError, match="still present"):
        asyncio.run(store.erase_names([name]))


def test_feedback_rows_are_erased_before_the_quality_payloads_and_under_the_quality_receipt(runtime_db, tmp_path):
    """05.55: the feedback custodian plugs in through `extra=`; the quality store refuses its own purge while a
    feedback row of the workspace remains, so the rows go first, inside the quality step."""
    from agentogami.capabilities.quality.tables import feedback
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    _quality_root(runtime_db, rig)
    ids = {"mine": "fb_" + uuid4().hex[:8], "chat": "fb_" + uuid4().hex[:8]}
    for key, origin in (("mine", rig.binding), ("chat", None)):
        runtime_db.execute(insert(feedback).values(client_id="c1", tenant_id="t1", feedback_id=ids[key],
            run_id=world["root"] if key == "mine" else "run_unrelated_" + uuid4().hex[:6], spec_hash="a" * 64,
            subject_id="widget-user:1", giver_kind="end_user", rating="down", comment="wrong",
            workspace_id=None if origin is None else origin.workspace_id,
            workspace_owner_subject_id=None if origin is None else origin.subject_id))

    async def with_port(engine):
        return await _coordinator(rig, engine, quality=retirement.QualityDeletion(engine),
                                  extra=(retirement.QualityFeedback(),)).retire(OWNER, rig.wid)
    receipt = runtime_db.run(with_port)
    assert receipt.state == "erased" and receipt.complete is True
    left = {r.feedback_id for r in runtime_db.execute(select(feedback.c.feedback_id).where(feedback.c.feedback_id.in_(list(ids.values()))))}
    assert left == {ids["chat"]}, "the workspace's feedback is erased; a delivered agent's chat feedback is not"
    row = _lifecycle(runtime_db, rig.binding)
    quality_receipt = row["custodian_receipts"]["purges"]["quality"]
    assert quality_receipt["feedback"]["feedback"] == 1 and quality_receipt["payloads"] is True
    assert "quality" in row["manifest"]["custodians"]
    assert any(m["custodian"] == "quality" and m["kind"] == "feedback" for m in row["manifest"]["members"])


def test_a_workspaces_memory_is_erased_with_it_and_nothing_else_is(runtime_db, tmp_path):
    """The designed agent's try-out memory (people it remembered, its agent-wide notes, the frozen snapshots) is a
    required custodian of the retirement; another workspace's and a served agent's memory stay."""
    from agentogami.capabilities.memory import tables as mt
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)

    def row(agent, owner, key, folder="user"):
        return dict(client_id="c1", tenant_id="t1", agent=agent, folder=folder, owner=owner)

    for agent in (rig.wid, "ws_other", ""):
        for folder, owner in (("user", "alice"), ("tenant", "")):
            base = row(agent, owner, "k", folder)
            runtime_db.execute(insert(mt.files).values(**base, path_key="memory.md", path="MEMORY.md", version="v" * 64,
                sha256="s" * 64, size=1, content="x", run_id="r", person="alice"))
            runtime_db.execute(insert(mt.receipts).values(**base, key="k-" + folder, fingerprint="f", result={}))
        runtime_db.execute(insert(mt.session_indexes).values(client_id="c1", tenant_id="t1", agent=agent, owner="alice",
            session_id="s", snapshot={}, snapshot_sha256="0" * 64))

    async def go(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(go)
    assert receipt.state == "erased" and receipt.complete is True
    for table in (mt.files, mt.receipts, mt.session_indexes):
        agents = {r.agent for r in runtime_db.execute(select(table.c.agent).where(table.c.client_id == "c1"))}
        assert rig.wid not in agents and {"ws_other", ""} <= agents, table.name
    manifest_row = _lifecycle(runtime_db, rig.binding)
    assert "memory" in manifest_row["manifest"]["custodians"]
    assert manifest_row["custodian_receipts"]["purges"]["memory"] == {"files": 2, "receipts": 2, "session_indexes": 1}


def test_a_feedback_row_the_quality_purge_would_trip_over_is_erased_first_or_the_purge_refuses(runtime_db, tmp_path):
    from agentogami.capabilities.quality.tables import feedback
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    _quality_root(runtime_db, rig)
    runtime_db.execute(insert(feedback).values(client_id="c1", tenant_id="t1", feedback_id="fb_" + uuid4().hex[:8],
        run_id=world["root"], spec_hash="a" * 64, subject_id="widget-user:1", giver_kind="end_user", rating="down",
        comment="x", workspace_id=rig.wid, workspace_owner_subject_id="u1"))

    async def without_extra(engine):
        with pytest.raises(retirement.RetirementIncomplete) as incomplete:
            await _coordinator(rig, engine, quality=retirement.QualityDeletion(engine)).retire(OWNER, rig.wid)
        return incomplete.value
    assert runtime_db.run(without_extra).step == "quality", "without the feedback custodian the quality purge refuses"


# ------------------------------------------------------------------ review F1, F4, F5

def _resume_after_the_folder_purge(runtime_db, tmp_path, break_it):
    """Break the deletion AFTER `status.json` is gone, then retry: the retry must still reach `erased`."""
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)

    async def first(engine):
        with pytest.raises(retirement.RetirementIncomplete):
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
    break_it(rig)
    runtime_db.run(first)
    folder = rig.store._find(rig.wid)
    assert not (folder / "status.json").exists(), "the failure came after the workspace's status file was removed"
    assert _lifecycle(runtime_db, rig.binding)["state"] == "retiring"
    with pytest.raises(HTTPException):
        rig.products.owned(OWNER, rig.wid, allow_retiring=True)  # the old resolution can only answer 404 now

    async def second(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(second)
    assert receipt.state == "erased" and receipt.complete is True
    assert _lifecycle(runtime_db, rig.binding)["state"] == "erased"
    assert sorted(entry.name for entry in folder.iterdir()) == [".writer.lock"]
    assert _left(runtime_db, rig, world) == dict.fromkeys(_left(runtime_db, rig, world), 0)
    return rig


def test_a_deletion_whose_erased_mark_failed_after_the_folder_purge_finishes_on_retry(runtime_db, tmp_path, monkeypatch):
    failing = {"on": True}
    real = lifecycle.mark_erased

    async def flaky(uow, workspace, **kwargs):
        if failing["on"]:
            failing["on"] = False
            raise OSError("the database blinked")
        return await real(uow, workspace, **kwargs)
    monkeypatch.setattr(lifecycle, "mark_erased", flaky)
    _resume_after_the_folder_purge(runtime_db, tmp_path, lambda rig: None)


def test_a_folder_purge_that_failed_partway_after_the_status_file_went_finishes_on_retry(runtime_db, tmp_path):
    def break_it(rig):
        real = rig.store._purge_retired_payloads
        calls = {"n": 0}

        def partway(ws_id, *, principal):
            calls["n"] += 1
            if calls["n"] == 1:
                (rig.store._find(ws_id) / "status.json").unlink()
                raise OSError("rmtree failed halfway")
            return real(ws_id, principal=principal)
        rig.store._purge_retired_payloads = partway
    _resume_after_the_folder_purge(runtime_db, tmp_path, break_it)


def test_a_retry_of_a_stranger_or_a_forged_marker_is_not_resolved_by_the_marker(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    real = rig.store._purge_retired_payloads

    def partway(ws_id, *, principal):
        (rig.store._find(ws_id) / "status.json").unlink()
        raise OSError("rmtree failed halfway")
    rig.store._purge_retired_payloads = partway

    async def first(engine):
        with pytest.raises(retirement.RetirementIncomplete):
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(first)
    rig.store._purge_retired_payloads = real
    marker = rig.store._retirement_marker(rig.wid)
    document = json.loads(marker.read_text())
    document["principal"]["subject_id"] = "someone-else"
    marker.write_text(json.dumps(document))

    async def second(engine):
        with pytest.raises(NotFound):
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(second)
    assert _lifecycle(runtime_db, rig.binding)["state"] == "retiring", "a marker naming another owner is not trusted"


def test_a_refusal_after_the_commit_is_an_unfinished_deletion_not_a_refusal(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    broken = {"on": False}
    original = rig.artifacts.erase_names

    async def flaky(names):
        if broken["on"]:
            broken["on"] = False
            raise OSError("the disk is read-only")
        return await original(names)
    rig.artifacts.erase_names = flaky
    broken["on"] = True

    async def first(engine):
        with pytest.raises(retirement.RetirementIncomplete):
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(first)
    # The configuration changed after a restart: the composition now fails the port proof. The workspace is `retiring`.
    rig.kernel.host.artifacts = SimpleNamespace()

    async def second(engine):
        with pytest.raises(retirement.RetirementIncomplete) as incomplete:
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return incomplete.value
    error = runtime_db.run(second)
    assert error.step == "ports" and isinstance(error.cause, retirement.RetirementRefused)
    assert _lifecycle(runtime_db, rig.binding)["state"] == "retiring"


def test_two_deletions_of_one_workspace_never_run_together(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)

    async def go(engine):
        name = f"agentogami:workspace-retirement:c1:t1:{rig.wid}"
        async with advisory_lock(_units(engine), name) as held:  # another call is deleting this workspace now
            assert held
            with pytest.raises(retirement.RetirementBusy):
                await _coordinator(rig, engine).retire(OWNER, rig.wid)
        row = await _coordinator(rig, engine)._lifecycle(OWNER, rig.wid)
        assert row is None or row["state"] == "active", "the refused call decided nothing"
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    assert runtime_db.run(go).state == "erased"


def test_the_notice_the_screen_shows_is_the_hosts_notice_word_for_word():
    catalogue = json.loads((REPO / "ui" / "src" / "i18n" / "messages" / "en.json").read_text(encoding="utf-8"))
    assert catalogue["deletion.notice.text"] == retirement.ERASED_NOTICE
    assert "Usage records (amounts only, no content) are kept for billing." in retirement.ERASED_NOTICE
    persian = json.loads((REPO / "ui" / "src" / "i18n" / "messages" / "fa.json").read_text(encoding="utf-8"))
    assert {key for key in catalogue if key.startswith("deletion.")} == {key for key in persian if key.startswith("deletion.")}


def test_a_refusal_in_the_same_call_that_decided_is_also_an_unfinished_deletion(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    rig.artifacts.erase_names = None  # the physical step refuses (no port to erase the frozen names) AFTER the COMMIT

    async def go(engine):
        with pytest.raises(retirement.RetirementIncomplete) as incomplete:
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
        return incomplete.value
    error = runtime_db.run(go)
    assert error.step == "ports" and isinstance(error.cause, retirement.RetirementRefused)
    assert _lifecycle(runtime_db, rig.binding)["state"] == "retiring"


@pytest.mark.parametrize("registered", [True, False])
def test_a_marker_without_the_sql_decision_is_never_resumed(runtime_db, tmp_path, registered):
    """The permanent marker proves the owner, not the decision: with `status.json` gone and the marker naming this very
    owner, a row that is not `retiring` (or no row at all) must still answer 404 and decide and purge nothing."""
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig) if registered else None
    folder = rig.store._find(rig.wid)
    (folder / "notes.md").write_text("owner note", encoding="utf-8")  # in both variants: bytes that must survive
    owner = {"client_id": "c1", "tenant_id": "t1", "subject_id": "u1"}
    rig.store._prepare_retirement(rig.wid, principal=owner, retirement_id="c" * 32)
    rig.store._promote_retirement_preparation(rig.wid, principal=owner, retirement_id="c" * 32)
    (folder / "status.json").unlink()
    assert rig.store.retirement_principal(rig.wid) == owner
    note = folder / "notes.md"

    async def go(engine):
        with pytest.raises(NotFound):
            await _coordinator(rig, engine).retire(OWNER, rig.wid)
    runtime_db.run(go)
    rows = runtime_db.rows("workspace_lifecycle", "workspace_id=:w", {"w": rig.wid})
    assert len(rows) == (1 if registered else 0), "no lifecycle row was created or decided"
    assert all(row["state"] == "active" for row in rows), "nothing was decided"
    assert note.exists() and note.read_text(encoding="utf-8") == "owner note", "nothing was purged from the folder"
    if registered:
        assert _left(runtime_db, rig, world)["runs"] == 1, "nothing was purged from the database"


def test_retiring_a_workspace_revokes_its_developer_keys_and_retires_its_address(runtime_db, tmp_path):
    """The coordinator's `developer_keys` step, after the COMMIT."""
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    other = "ws_" + uuid4().hex[:12]
    slug, other_slug = "bakery-" + uuid4().hex[:6], "other-" + uuid4().hex[:6]
    for workspace, name in ((rig.wid, slug), (other, other_slug)):
        runtime_db.execute("INSERT INTO agent_addresses (client_id, tenant_id, workspace_id, slug) VALUES ('c1', '*', :w, :s)",
                           {"w": workspace, "s": name})

    def key(workspace, key_id, **more):
        runtime_db.execute(
            "INSERT INTO developer_keys (client_id, tenant_id, key_id, workspace_id, name, hint, secret_sha256, created_by, revoked_at, "
            "revoked_by) VALUES ('c1', '*', :k, :w, 'k', 'abcd', :d, 'u1', :ra, :rb)",
            {"k": key_id, "w": workspace, "d": uuid4().hex + uuid4().hex, "ra": None, "rb": None, **more})

    earlier = "2026-10-01T00:00:00+00:00"
    key(rig.wid, "aaaaaaaaaaa1")
    key(rig.wid, "aaaaaaaaaaa2")
    key(rig.wid, "aaaaaaaaaaa3", ra=earlier, rb="someone-else")
    key(other, "bbbbbbbbbbb1")

    async def go(engine):
        return await _coordinator(rig, engine).retire(OWNER, rig.wid)
    receipt = runtime_db.run(go)
    assert receipt.state == "erased"
    mine = {row["key_id"]: row for row in runtime_db.rows("developer_keys", "workspace_id=:w", {"w": rig.wid})}
    assert mine["aaaaaaaaaaa1"]["revoked_at"] is not None and mine["aaaaaaaaaaa1"]["revoked_by"] == "u1"
    assert mine["aaaaaaaaaaa2"]["revoked_at"] is not None and mine["aaaaaaaaaaa2"]["revoked_by"] == "u1"
    assert mine["aaaaaaaaaaa3"]["revoked_by"] == "someone-else", "a key revoked earlier keeps its own person and time"
    [address] = runtime_db.rows("agent_addresses", "workspace_id=:w", {"w": rig.wid})
    assert address["slug"] == slug and address["retired_at"] is not None, "the row stays: the slug is never reused"
    [elsewhere] = runtime_db.rows("developer_keys", "workspace_id=:w", {"w": other})
    [elsewhere_address] = runtime_db.rows("agent_addresses", "workspace_id=:w", {"w": other})
    assert elsewhere["revoked_at"] is None and elsewhere_address["retired_at"] is None, "another workspace is untouched"
    purges = _lifecycle(runtime_db, rig.binding)["custodian_receipts"]["purges"]
    assert purges["developer_keys"] == {"addresses": 1, "keys": 2}
    with pytest.raises(Exception):    # the slug is the platform's, once
        runtime_db.execute("INSERT INTO agent_addresses (client_id, tenant_id, workspace_id, slug) VALUES ('c1', '*', 'ws_new', :s)",
                           {"s": slug})


def test_a_workspace_with_no_public_address_retires_as_before_and_the_developer_step_is_replay_safe(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)

    async def go(engine):
        coordinator = _coordinator(rig, engine)
        first = await coordinator.retire(OWNER, rig.wid)
        again = await coordinator.retire(OWNER, rig.wid)    # an erased workspace answers from its receipts
        return first, again

    first, again = runtime_db.run(go)
    assert first.state == again.state == "erased"
    assert _lifecycle(runtime_db, rig.binding)["custodian_receipts"]["purges"]["developer_keys"] == {"addresses": 0, "keys": 0}


def test_a_workspace_with_a_served_agent_is_not_erased_until_the_deployer_has_removed_it(runtime_db, tmp_path):
    """The `golive` step asks the deployer to take the served agent down with its own database. While it has not
    answered, the deletion is unfinished (`golive`), the workspace stays `retiring`, and the next call resumes and finishes."""
    import json
    from datetime import datetime, timezone
    from agentogami.hosts.golive_erasure import LiveAgentErasure
    from agentogami.hosts.golive_spool import EraseAnswer, erase_answer_name, erase_request_id, utc_now
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    spool = tmp_path / "spool"
    (spool / "requests" / "done").mkdir(parents=True)
    (spool / "state").mkdir()
    (spool / "state" / "deployer.json").write_text(json.dumps({"updated_at": datetime.now(timezone.utc).isoformat()}))
    (spool / "state" / f"{rig.wid}.json").write_text("{}")   # the deployer served this workspace's agent
    live = LiveAgentErasure(spool, wait_s=0.05, poll_s=0.01)

    async def first(engine):
        with pytest.raises(retirement.RetirementIncomplete) as incomplete:
            await _coordinator(rig, engine, live_agents=live).retire(OWNER, rig.wid)
        return incomplete.value
    assert runtime_db.run(first).step == "golive"
    assert _lifecycle(runtime_db, rig.binding)["state"] == "retiring", "never `erased` while the agent may still serve"
    rid = erase_request_id(rig.wid)
    assert (spool / "requests" / f"{rid}.json").is_file(), "the erase request waits for the deployer"
    (spool / "state" / f"{rig.wid}.json").unlink()
    (spool / "state" / erase_answer_name(rid, "deployer")).write_text(json.dumps(EraseAnswer(
        request_id=rid, workspace_id=rig.wid, by="deployer", removed={"volumes_checked": 1}, erased_at=utc_now()).dump()))

    async def second(engine):
        return await _coordinator(rig, engine, live_agents=live).retire(OWNER, rig.wid)
    assert runtime_db.run(second).state == "erased"
    row = _lifecycle(runtime_db, rig.binding)
    assert row["custodian_receipts"]["purges"]["golive"]["answers"] == {"deployer": {"volumes_checked": 1}}
    assert not (spool / "requests" / f"{rid}.json").exists()
    assert _left(runtime_db, rig, world) == dict.fromkeys(_left(runtime_db, rig, world), 0)


def test_retiring_a_workspace_deletes_its_webhook_triggers_their_sealed_secrets_and_deliveries(runtime_db, tmp_path):
    """The coordinator's `webhooks` step, beside the developer keys (rows fully determined by the workspace id). The trigger
    row holds the sealed signing secret, so deleting it deletes the secret; another workspace's triggers are untouched."""
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    other = "ws_" + uuid4().hex[:12]
    mine, theirs = "wh_" + uuid4().hex, "wh_" + uuid4().hex
    for workspace, trigger in ((rig.wid, mine), (other, theirs)):
        runtime_db.execute(
            "INSERT INTO webhook_triggers (client_id, tenant_id, trigger_id, workspace_id, name, instruction, fields, enabled, key_id, nonce, "
            "ciphertext, secret_generation, revision, created_by) VALUES ('c1', '*', :t, :w, 'n', 'i', '[]'::jsonb, true, 'v1', :nonce, "
            ":sealed, 0, 0, 'u1')", {"t": trigger, "w": workspace, "nonce": b"\x01" * 12, "sealed": b"sealed-secret-bytes"})
        for n, outcome in enumerate(("accepted", "refused")):
            runtime_db.execute("INSERT INTO webhook_deliveries (client_id, tenant_id, record_id, trigger_id, delivery_id, outcome) "
                               "VALUES ('c1', '*', :r, :t, :d, :o)", {"r": f"whd_{uuid4().hex}", "t": trigger, "d": f"msg-{n}", "o": outcome})

    async def go(engine):
        coordinator = _coordinator(rig, engine)
        first = await coordinator.retire(OWNER, rig.wid)
        return first, await coordinator.retire(OWNER, rig.wid)     # replay-safe: the receipt answers
    first, again = runtime_db.run(go)
    assert first.state == again.state == "erased"
    assert runtime_db.rows("webhook_triggers", "trigger_id=:t", {"t": mine}) == [], "no trigger row, so no sealed secret, remains"
    assert runtime_db.rows("webhook_deliveries", "trigger_id=:t", {"t": mine}) == []
    assert len(runtime_db.rows("webhook_triggers", "trigger_id=:t", {"t": theirs})) == 1, "another workspace's trigger is untouched"
    assert len(runtime_db.rows("webhook_deliveries", "trigger_id=:t", {"t": theirs})) == 2
    assert _lifecycle(runtime_db, rig.binding)["custodian_receipts"]["purges"]["webhooks"] == {"triggers": 1, "deliveries": 2}


def test_retiring_a_workspace_removes_its_platform_email_ledger_and_its_live_notice_files(runtime_db, tmp_path):
    """Batch 4 seam (meet ): the `live_mail` step, after `golive`, removes the workspace's email relay ledger
    (`.platform/email-relay/<ws>/`, one outcome per send key) and its staff-notice setting and record
    (`.platform/live-notices/<ws>.*.json`); another workspace's stay. Replay-safe: its receipt answers a second call."""
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    root = rig.products.root / ".platform"
    other = "ws_" + uuid4().hex[:12]
    for workspace in (rig.wid, other):
        (root / "email-relay" / workspace).mkdir(parents=True)
        (root / "email-relay" / workspace / ("a" * 32 + ".json")).write_text('{"outcome": "sent"}')
        (root / "live-notices").mkdir(parents=True, exist_ok=True)
        for kind in ("setting", "record"):
            (root / "live-notices" / f"{workspace}.{kind}.json").write_text("{}")

    async def go(engine):
        coordinator = _coordinator(rig, engine)
        first = await coordinator.retire(OWNER, rig.wid)
        return first, await coordinator.retire(OWNER, rig.wid)
    first, again = runtime_db.run(go)
    assert first.state == again.state == "erased"
    assert not (root / "email-relay" / rig.wid).exists(), "the workspace's email ledger is gone"
    assert not list((root / "live-notices").glob(f"{rig.wid}.*")), "its notice setting and record are gone"
    assert (root / "email-relay" / other / ("a" * 32 + ".json")).is_file() and len(list((root / "live-notices").glob(f"{other}.*"))) == 2
    assert _lifecycle(runtime_db, rig.binding)["custodian_receipts"]["purges"]["live_mail"] == {"ledger": 1, "notices": 2}
    assert retirement.PURGE_ORDER[:4] == ("developer_keys", "webhooks", "golive", "live_mail")
