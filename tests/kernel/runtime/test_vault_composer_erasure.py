"""item 10 ((2) and (3)): the vault custodian and the composer cache eviction.

Vault: the vault is one SQLite file keyed by workspace id (never inside a workspace tree). Its secrets follow the
census / manifest / purge shape; the purge erases the workspace's secret and audit rows with `secure_delete`, only
after the retirement COMMIT, for frozen members only; no vault configured freezes nothing.
Composer: in-memory runtimes and composer surfaces of the workspace's agents are evicted; the deployment's own
default runtime never is; durable snapshots are untouched."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_dispatch_policy_erasure import _purge as _purge_core
from test_run_erasure import OWNER, SCOPE, _bound_root, _lifecycle, _units

from agentogami.contracts import GuardViolation, Scope, SpecRef
from brain.ext.vault import DevSealer, Vault
from agentogami.hosts import composer_erasure, vault_erasure
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres


def _vault(tmp_path):
    return Vault(tmp_path / "platform" / "vault.db", DevSealer("k" * 32))


def _binding():
    return WorkspaceAttribution(workspace_id="ws_" + uuid4().hex[:12], client_id="c1", tenant_id="t1",
                                subject_id="u1", kind="user")


def _rows(vault, table, workspace_id):
    with sqlite3.connect(vault.path) as conn:
        return conn.execute(f"SELECT count(*) FROM {table} WHERE workspace_id=?", (workspace_id,)).fetchone()[0]


async def _retire(engine, binding, vault, *, tamper=None):
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        mine = await vault_erasure.vault_census(decision, binding, vault)
        members = runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)
        if tamper is not None:
            members = tamper(members)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "vault"), members=members))
        await runtime.write_run_receipts(permit, runs.closure)
        await vault_erasure.check_vault_manifest(decision, mine, vault)
    return runs, mine


def _purge(db, binding, vault):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await vault_erasure.purge_vault_rows(uow, binding, vault)
    return db.run(go)


def _world(db, tmp_path):
    vault = _vault(tmp_path)
    binding, other = _binding(), _binding()
    for name in ("orders", "crm"):
        vault.store_secret(binding.workspace_id, name, "SUPER-SECRET-" + name, kind="api_key")
    vault.store_secret(other.workspace_id, "orders", "OTHER-SECRET", kind="api_key")
    vault.rotate_secret(binding.workspace_id, "crm", "SUPER-SECRET-ROTATED")
    _bound_root(db, binding)
    return vault, binding, other


def test_vault_rows_are_frozen_before_commit_and_erased_after_it(runtime_db, tmp_path):
    vault, w, other = _world(runtime_db, tmp_path)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, vault))
    assert mine.names == ("crm", "orders") and mine.counts == {"secrets": 2} and mine.complete
    assert _rows(vault, "secrets", w.workspace_id) == 2 and _rows(vault, "audit", w.workspace_id) >= 3
    with sqlite3.connect(vault.path) as conn:
        blobs = [row[0] for row in conn.execute("SELECT sealed FROM secrets WHERE workspace_id=?", (w.workspace_id,))]
    assert len(blobs) == 2 and all(len(blob) > 16 for blob in blobs)
    _purge_core(runtime_db, "runtime", w, runs.closure)
    purged = _purge(runtime_db, w, vault)
    assert purged.secrets == 2 and purged.audit >= 3
    assert _rows(vault, "secrets", w.workspace_id) == 0 and _rows(vault, "audit", w.workspace_id) == 0
    assert _rows(vault, "secrets", other.workspace_id) == 1 and _rows(vault, "audit", other.workspace_id) >= 1
    assert _purge(runtime_db, w, vault) == vault_erasure.VaultPurge(0, 0)  # a replay deletes nothing more
    wal = vault.path.with_name(vault.path.name + "-wal")
    left = vault.path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
    assert all(blob not in left for blob in blobs), "the sealed bytes do not linger in the file or its log"


def test_no_vault_freezes_nothing_and_purges_nothing(runtime_db):
    binding = _binding()
    _bound_root(runtime_db, binding)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, binding, None))
    assert mine.names == () and mine.members == ()
    _purge_core(runtime_db, "runtime", binding, runs.closure)
    assert _purge(runtime_db, binding, None) == vault_erasure.VaultPurge(0, 0)


def test_a_secret_stored_after_the_retirement_refuses_the_purge(runtime_db, tmp_path):
    vault, w, other = _world(runtime_db, tmp_path)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, vault))
    _purge_core(runtime_db, "runtime", w, runs.closure)
    vault.store_secret(w.workspace_id, "late", "LATE-SECRET", kind="api_key")  # a fence failure planted
    with pytest.raises(GuardViolation, match="differ from the frozen manifest"):
        _purge(runtime_db, w, vault)
    assert _rows(vault, "secrets", w.workspace_id) == 3


def test_a_manifest_missing_a_secret_never_commits(runtime_db, tmp_path):
    vault, w, other = _world(runtime_db, tmp_path)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, w, vault, tamper=lambda members: tuple(
            m for m in members if m.custodian != "vault")))
    assert _lifecycle(runtime_db, w)["state"] == "active" and _rows(vault, "secrets", w.workspace_id) == 2


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db, tmp_path):
    vault, w, other = _world(runtime_db, tmp_path)
    with pytest.raises(GuardViolation, match="retir"):
        _purge(runtime_db, w, vault)

    async def same_transaction(engine):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, w.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, w)
            runs = await runtime.run_census(decision, w)
            mine = await vault_erasure.vault_census(decision, w, vault)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=w, coverage_digest="a" * 64, custodians=("runtime", "vault"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)))
            await runtime.write_run_receipts(permit, runs.closure)
            await vault_erasure.purge_vault_rows(decision, w, vault)
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _rows(vault, "secrets", w.workspace_id) == 2


def test_the_vault_refuses_a_malformed_workspace_id(tmp_path):
    vault = _vault(tmp_path)
    from brain.ext.vault import VaultError
    for bad in ("../x", "ws_short", ""):
        with pytest.raises(VaultError):
            vault.workspace_inventory(bad)
        with pytest.raises(VaultError):
            vault.erase_workspace(bad)


# ---------------------------------------------------------------- composer

def _ref(name, tag="a"):
    return SpecRef(client_id="c1", name=name, version="1", spec_hash=tag * 64)


def test_workspace_spec_refs_are_the_current_ref_and_every_build_receipt():
    current, old = _ref("designed", "b"), _ref("designed", "c")
    status = {"spec_ref": current.model_dump(mode="json"),
              "build_keys": {"k1": {"spec_ref": old.model_dump(mode="json")},
                             "k2": {"spec_ref": current.model_dump(mode="json")}, "k3": {"spec_ref": None}}}
    store = SimpleNamespace(status=lambda wid: status)
    assert composer_erasure.workspace_spec_refs(store, "ws_x") == (current, old)  # sorted by name/version/hash
    assert composer_erasure.workspace_spec_refs(SimpleNamespace(status=lambda wid: {}), "ws_x") == ()


def test_eviction_drops_cached_runtimes_and_composer_surfaces_but_never_the_default_deployment():
    import asyncio

    from agentogami.hosts.spec_routing import _SpecRoutes, _ref_key
    default, mine, other = _ref("deployment", "d"), _ref("designed", "e"), _ref("unrelated", "f")
    evicted = []
    routes = object.__new__(_SpecRoutes)
    routes.default = SimpleNamespace(_spec_ref=default)
    routes.composer = SimpleNamespace(evict=lambda ref: evicted.append(ref))
    routes._runtimes = {_ref_key(default): "default-runtime", _ref_key(mine): "mine", _ref_key(other): "other"}
    status = {"spec_ref": mine.model_dump(mode="json"), "build_keys": {"k": {"spec_ref": default.model_dump(mode="json")}}}
    dropped = asyncio.run(composer_erasure.evict_workspace_agents(routes, SimpleNamespace(status=lambda w: status), "ws_x"))
    assert dropped == 1 and set(routes._runtimes) == {_ref_key(default), _ref_key(other)}
    assert evicted == [mine], "the default deployment's ref is skipped, so it is never evicted either"
    assert asyncio.run(composer_erasure.evict_workspace_agents(None, None, "ws_x")) == 0


def test_the_composer_forgets_the_surface_and_remembered_builds_of_a_ref():
    from agentogami.kernel.compose.composer import Composer
    ref, other = _ref("designed", "a"), _ref("designed", "b")
    composer = object.__new__(Composer)
    composer._surfaces = {ref.spec_hash: "surface-a", other.spec_hash: "surface-b"}
    composer._built = {1: SimpleNamespace(surface=SimpleNamespace(ref=ref)), 2: SimpleNamespace(surface=SimpleNamespace(ref=other)),
                       3: SimpleNamespace(surface=SimpleNamespace(ref=ref))}
    assert composer.evict(ref) == 3
    assert composer._surfaces == {other.spec_hash: "surface-b"} and set(composer._built) == {2}
    assert composer.evict(ref) == 0, "idempotent"
