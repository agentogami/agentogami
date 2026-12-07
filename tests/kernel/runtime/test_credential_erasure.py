"""item 10: the credentials custodian, on the real forward migrations and a real WorkspaceStore.

A sealed credential belongs to a workspace when its connection files reference it. It is erased only when the
workspace owner owns it and no OTHER workspace of the tenant references it; every other referenced credential is
kept and listed. Another workspace whose files cannot be read refuses (never a guess). The purge needs no
file: it deletes the frozen identities, once more skipping any ref another workspace references by then."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.sql.dml import Delete
from test_dispatch_policy_erasure import _purge as _purge_core
from test_run_erasure import OWNER, SCOPE, _bound_root, _lifecycle, _units

from agentogami.contracts import GuardViolation, Scope
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts import credential_erasure
from agentogami.hosts.credential_schema import invites, sealed
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import erasure as policy
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres


def _workspace(store, *, client="c1", tenant="t1", subject="u1"):
    wid = store.create("owner-" + uuid4().hex[:6], principal=(client, tenant, subject))
    return WorkspaceAttribution(workspace_id=wid, client_id=client, tenant_id=tenant, subject_id=subject, kind="user")


def _note(store, binding, refs, *, bastion=None, corrupt=False):
    blocks = []
    for ref in refs:
        need = {"ref": ref, "service": "svc", "kind": "http", "scope": "read"}
        blocks.append("## Connection request (untrusted)\n```json\n" + json.dumps(need) + "\n```\n")
    if bastion:
        need = {"ref": bastion[0], "service": "db", "kind": "postgresql", "scope": "read",
                "destination": {"host": "db.example", "port": 5432, "database": "d", "schema": "s",
                                "driver": "postgresql", "ssh": {"credential": bastion[1]}}}
        blocks.append("```json\n" + json.dumps(need) + "\n```\n")
    if corrupt:
        blocks.append("```json\n{not json\n```\n")
    (store._find(binding.workspace_id) / "connections.md").write_text("\n".join(blocks), encoding="utf-8")


def _seal(db, ref, *, owner="u1", client="c1", tenant="t1"):
    db.execute(insert(sealed).values(client_id=client, tenant_id=tenant, ref=ref, owner_subject_id=owner, revision=0,
        kind="api_key", key_id="k1", nonce=b"n" * 12, ciphertext=b"SECRET-CIPHERTEXT", destination=None,
        created_by=owner, created_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc)))


def _refs(db, *refs):
    return sorted(row.ref for row in db.execute(select(sealed.c.ref).where(sealed.c.ref.in_(list(refs)))))


async def _retire(engine, binding, store, *, tamper=None, after_census=None):
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        mine = await credential_erasure.credentials_census(decision, binding, store)
        if after_census is not None:
            await after_census(engine)
        members = runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)
        if tamper is not None:
            members = tamper(members)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("runtime", "credentials"), members=members))
        await runtime.write_run_receipts(permit, runs.closure)
        await credential_erasure.check_credentials_manifest(decision, mine, store)
    return runs, mine


def _census(db, binding, store):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await credential_erasure.credentials_census(uow, binding, store)
    return db.run(go)


def _purge(db, binding, store):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await credential_erasure.purge_credentials(uow, binding, store)
    return db.run(go)


def _world(db, tmp_path):
    """Two workspaces of one owner; W references {own, shared, theirs}, the other references {shared}."""
    store = WorkspaceStore(tmp_path / "workspaces")
    w, other = _workspace(store), _workspace(store)
    tag = uuid4().hex[:8]
    refs = {name: f"{name}-{tag}" for name in ("own", "shared", "theirs", "unsealed")}
    _note(store, w, refs.values())
    _note(store, other, [refs["shared"]])
    _seal(db, refs["own"])
    _seal(db, refs["shared"])
    _seal(db, refs["theirs"], owner="someone-else")  # a different subject's credential that W's files name
    root, session, _ = _bound_root(db, w)
    return store, w, other, refs


def test_only_credentials_no_other_workspace_references_are_erased(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    before = _refs(runtime_db, *refs.values())
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    assert mine.refs == (refs["own"],) and mine.counts == {"sealed": 1, "invites": 0} and not mine.complete
    assert set(mine.shared) == {refs["shared"], refs["theirs"]}, "referenced elsewhere, or another subject's"
    assert _refs(runtime_db, *refs.values()) == before, "the retirement transaction deletes nothing"
    _purge_core(runtime_db, "runtime", w, runs.closure)
    assert _purge(runtime_db, w, store) == credential_erasure.CredentialsPurge(sealed=1)
    assert _refs(runtime_db, *refs.values()) == sorted([refs["shared"], refs["theirs"]])
    assert _purge(runtime_db, w, store) == credential_erasure.CredentialsPurge(0)  # a replay deletes nothing more


def test_a_credential_the_workspace_references_alone_goes_even_with_a_bastion(runtime_db, tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    w = _workspace(store)
    tag = uuid4().hex[:8]
    _note(store, w, [], bastion=("db-" + tag, "bastion-" + tag))
    _seal(runtime_db, "db-" + tag)
    _seal(runtime_db, "bastion-" + tag)
    _bound_root(runtime_db, w)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    assert set(mine.refs) == {"db-" + tag, "bastion-" + tag} and mine.complete
    _purge_core(runtime_db, "runtime", w, runs.closure)
    assert _purge(runtime_db, w, store).sealed == 2
    assert _refs(runtime_db, "db-" + tag, "bastion-" + tag) == []


def test_the_fail_closed_switch_refuses_a_shared_credential_with_nothing_written(runtime_db, tmp_path, monkeypatch):
    store, w, other, refs = _world(runtime_db, tmp_path)
    before = _refs(runtime_db, *refs.values())
    monkeypatch.setattr(policy, "SHARED_REFERENCE_POLICY", "refuse")
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, w, store)
    assert refused.value.custodian == "credentials" and set(refused.value.shared) == {refs["shared"], refs["theirs"]}
    with pytest.raises(GuardViolation):
        runtime_db.run(lambda engine: _retire(engine, w, store))
    assert _lifecycle(runtime_db, w)["state"] == "active" and _refs(runtime_db, *refs.values()) == before


def test_another_workspace_whose_files_cannot_be_read_refuses(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    _note(store, other, [refs["shared"]], corrupt=True)
    with pytest.raises(policy.CustodyRefused) as refused:
        _census(runtime_db, w, store)
    assert refused.value.residue == (other.workspace_id,) and "cannot be read" in refused.value.reason


def test_a_workspace_of_another_tenant_does_not_count_as_a_reference(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    foreign = _workspace(store, tenant="t2")
    _note(store, foreign, [refs["own"]])  # the same ref name, another tenant's credential namespace
    assert _census(runtime_db, w, store).refs == (refs["own"],)


def test_a_reference_added_after_the_census_keeps_the_credential_at_the_purge(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    _purge_core(runtime_db, "runtime", w, runs.closure)
    _note(store, other, [refs["shared"], refs["own"]])  # the other workspace starts using it meanwhile
    assert _purge(runtime_db, w, store) == credential_erasure.CredentialsPurge(sealed=0, kept=1)
    assert refs["own"] in _refs(runtime_db, refs["own"])


def test_a_credential_stored_after_the_retirement_is_not_deleted_without_its_frozen_identity(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    _purge_core(runtime_db, "runtime", w, runs.closure)
    late = "late-" + uuid4().hex[:6]
    _seal(runtime_db, late)
    _purge(runtime_db, w, store)
    assert _refs(runtime_db, late) == [late], "only frozen identities are deleted"


@pytest.mark.parametrize("drop", ["member"])
def test_a_manifest_missing_a_credential_never_commits(runtime_db, tmp_path, drop):
    store, w, other, refs = _world(runtime_db, tmp_path)
    with pytest.raises(GuardViolation, match="manifest"):
        runtime_db.run(lambda engine: _retire(engine, w, store, tamper=lambda members: tuple(
            m for m in members if m.custodian != "credentials")))
    assert _lifecycle(runtime_db, w)["state"] == "active" and _refs(runtime_db, refs["own"]) == [refs["own"]]


def test_purges_refuse_before_the_retirement_commit_and_inside_its_transaction(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    with pytest.raises(GuardViolation, match="retir"):
        _purge(runtime_db, w, store)

    async def same_transaction(engine):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, w.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, w)
            runs = await runtime.run_census(decision, w)
            mine = await credential_erasure.credentials_census(decision, w, store)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=w, coverage_digest="a" * 64, custodians=("runtime", "credentials"),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in mine.members)))
            await runtime.write_run_receipts(permit, runs.closure)
            await credential_erasure.purge_credentials(decision, w, store)
    with pytest.raises(GuardViolation, match="commit"):
        runtime_db.run(same_transaction)
    assert _refs(runtime_db, refs["own"]) == [refs["own"]]
    mine = _census(runtime_db, w, store)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await credential_erasure.check_credentials_manifest(uow, mine, store)
    with pytest.raises(GuardViolation, match="permit"):
        runtime_db.run(plain)


def test_a_crash_inside_the_purge_rolls_everything_back(runtime_db, tmp_path, monkeypatch):
    store, w, other, refs = _world(runtime_db, tmp_path)
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    _purge_core(runtime_db, "runtime", w, runs.closure)

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError("synthetic crash after the first credential DELETE")
                return result
            monkeypatch.setattr(uow.session, "execute", execute)
            await credential_erasure.purge_credentials(uow, w, store)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        runtime_db.run(crashing)
    assert _refs(runtime_db, refs["own"]) == [refs["own"]]


def test_foreign_tenant_and_client_credentials_are_never_touched(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    _seal(runtime_db, refs["own"], tenant="t2")
    _seal(runtime_db, refs["own"], client="c2")
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    _purge_core(runtime_db, "runtime", w, runs.closure)
    _purge(runtime_db, w, store)
    left = runtime_db.execute(select(sealed.c.client_id, sealed.c.tenant_id).where(sealed.c.ref == refs["own"]))
    assert sorted(tuple(row) for row in left) == [("c1", "t2"), ("c2", "t1")]


def test_connection_refs_parse_exactly(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    w = _workspace(store)
    assert credential_erasure.connection_refs(store, w.workspace_id) == frozenset(), "no note names nothing"
    _note(store, w, ["a", "b"], bastion=("c", "d"))
    assert credential_erasure.connection_refs(store, w.workspace_id) == frozenset("abcd")
    _note(store, w, ["a"], corrupt=True)
    with pytest.raises(GuardViolation, match="not JSON"):
        credential_erasure.connection_refs(store, w.workspace_id)
    (store._find(w.workspace_id) / "connections.md").write_text("```json\n[1]\n```\n", encoding="utf-8")
    with pytest.raises(GuardViolation, match="without a ref"):
        credential_erasure.connection_refs(store, w.workspace_id)


# ------------------------------------------------------------------ 05.56 invite links (migration 0036)

def _link(db, ref, *, owner="u1", live=True, used=False, revoked=False, client="c1", tenant="t1"):
    """One `cap_credentials.invites` row; `live=False` makes it expired. Returns its id."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    invite_id = uuid4().hex
    created = now - timedelta(hours=30 if not live else 1)
    db.execute(insert(invites).values(client_id=client, tenant_id=tenant, invite_id=invite_id, ref=ref,
        owner_subject_id=owner, kind="http", need={"service": "svc"}, label=None, language="en", key_id="k1",
        created_at=created, expires_at=created + timedelta(hours=24), used_at=now if used else None,
        revoked_at=now if revoked else None))
    return invite_id


def _links(db, *ids):
    return sorted(row.invite_id for row in db.execute(select(invites.c.invite_id).where(invites.c.invite_id.in_(list(ids)))))


def test_links_follow_the_credentials_they_could_bring_back(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    gone = {"sealed_live": _link(runtime_db, refs["own"]),
            "unsealed_live": _link(runtime_db, refs["unsealed"]),
            "unsealed_used": _link(runtime_db, refs["unsealed"], used=True, live=False),
            "unsealed_revoked": _link(runtime_db, refs["unsealed"], revoked=True)}
    kept = {"shared_live": _link(runtime_db, refs["shared"]),
            "theirs_live": _link(runtime_db, refs["theirs"], owner="someone-else"),
            "other_owner_live": _link(runtime_db, refs["unsealed"], owner="someone-else")}
    quiet = {"shared_expired": _link(runtime_db, refs["shared"], live=False),
             "unnamed": _link(runtime_db, "named-by-nobody-" + uuid4().hex[:6])}
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    assert mine.counts == {"sealed": 1, "invites": 4} and not mine.complete
    assert set(mine.shared) == {refs["shared"], refs["theirs"],
                                f"invite:{kept['shared_live']}", f"invite:{kept['theirs_live']}",
                                f"invite:{kept['other_owner_live']}"}, "only LIVE links of kept refs are listed"
    assert _links(runtime_db, *gone.values()) == sorted(gone.values()), "the retirement transaction deletes nothing"
    _purge_core(runtime_db, "runtime", w, runs.closure)
    result = _purge(runtime_db, w, store)
    assert result == credential_erasure.CredentialsPurge(sealed=1, invites=4)
    assert _links(runtime_db, *gone.values()) == []
    assert _links(runtime_db, *kept.values(), *quiet.values()) == sorted([*kept.values(), *quiet.values()])
    assert _purge(runtime_db, w, store) == credential_erasure.CredentialsPurge(0), "a replay deletes nothing more"


def test_a_value_a_helper_saved_through_a_frozen_link_after_the_decision_is_erased_too(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    link = _link(runtime_db, refs["unsealed"])  # the credential does not exist yet: nothing sealed to freeze
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    assert _refs(runtime_db, refs["unsealed"]) == []
    _seal(runtime_db, refs["unsealed"])  # the helper used the link between COMMIT and the purge
    _purge_core(runtime_db, "runtime", w, runs.closure)
    assert _purge(runtime_db, w, store).sealed == 2  # own + the one that appeared
    assert _refs(runtime_db, refs["unsealed"]) == [] and _links(runtime_db, link) == []


def test_a_link_made_after_the_census_stops_the_retirement(runtime_db, tmp_path):
    from datetime import datetime, timedelta, timezone
    store, w, other, refs = _world(runtime_db, tmp_path)

    async def late(engine):  # the owner makes a link while the decision is being taken (committed on its own connection)
        now = datetime.now(timezone.utc)
        async with engine.begin() as conn:
            await conn.execute(insert(invites).values(client_id="c1", tenant_id="t1", invite_id=uuid4().hex,
                ref=refs["unsealed"], owner_subject_id="u1", kind="http", need={}, language="en", key_id="k1",
                created_at=now, expires_at=now + timedelta(hours=24)))
    with pytest.raises(GuardViolation, match="census differs"):
        runtime_db.run(lambda engine: _retire(engine, w, store, after_census=late))
    assert _lifecycle(runtime_db, w)["state"] == "active"


def test_a_link_of_a_ref_another_workspace_names_by_the_purge_is_kept(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    link = _link(runtime_db, refs["unsealed"])
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    _purge_core(runtime_db, "runtime", w, runs.closure)
    _note(store, other, [refs["shared"], refs["unsealed"]])  # the other workspace starts naming it meanwhile
    result = _purge(runtime_db, w, store)
    assert result.invites == 0 and result.kept >= 1 and _links(runtime_db, link) == [link]


def test_links_of_another_tenant_or_client_are_never_touched(runtime_db, tmp_path):
    store, w, other, refs = _world(runtime_db, tmp_path)
    foreign = [_link(runtime_db, refs["own"], tenant="t2"), _link(runtime_db, refs["own"], client="c2")]
    runs, mine = runtime_db.run(lambda engine: _retire(engine, w, store))
    _purge_core(runtime_db, "runtime", w, runs.closure)
    _purge(runtime_db, w, store)
    assert _links(runtime_db, *foreign) == sorted(foreign)
