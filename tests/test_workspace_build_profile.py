"""Human candidate metadata through the sole workspace writer."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore


OWNER = {"client_id": "client", "tenant_id": "tenant", "subject_id": "person"}


def test_t0518_profile_default_is_stable_assist_without_a_write(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("owner", principal=tuple(OWNER.values()))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert callable(getattr(store, "build_profile", None)), "human-owned profile read is missing"
    record = store.build_profile(wid)
    payload = {"workspace_id": wid, "profile": "assist", "revision": 0, "actor": None}
    expected_hash = "sha256:" + hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert record == {"profile": "assist", "revision": 0, "actor": None, "content_hash": expected_hash}
    assert WorkspaceStore(tmp_path).build_profile(wid) == record
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_t0518_profile_cas_binds_actor_and_only_one_concurrent_choice_wins(tmp_path, monkeypatch):
    now = ["2026-10-15T11:46:48Z"]
    monkeypatch.setattr("brain.ext.workspace._now", lambda: now[0])
    store = WorkspaceStore(tmp_path)
    wid = store.create("owner", principal=tuple(OWNER.values()))
    original = store.status(wid)
    assert original["updated_at"] == "2026-10-15T11:46:48Z"
    now[0] = "2026-10-15T11:46:49Z"
    assert callable(getattr(store, "set_build_profile", None)), "human-owned profile CAS is missing"
    gate = Barrier(2)

    def choose(profile):
        gate.wait(timeout=5)
        try:
            return WorkspaceStore(tmp_path).set_build_profile(
                wid, expected_revision=0, profile=profile, principal=OWNER)
        except WorkspaceError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(choose, ("act", "assist")))
    winners = [record for record in results if record is not None]
    assert len(winners) == 1
    chosen = winners[0]
    assert chosen["revision"] == 1 and chosen["actor"] == OWNER
    assert store.build_profile(wid) == chosen
    with pytest.raises(WorkspaceError, match="changed"):
        store.set_build_profile(wid, expected_revision=0, profile="act", principal=OWNER)
    updated = store.status(wid)
    assert updated["updated_at"] == "2026-10-15T11:46:49Z"
    assert {key: value for key, value in updated.items() if key not in {"build_profile", "updated_at"}} == {
        key: value for key, value in original.items() if key != "updated_at"}


@pytest.mark.parametrize("profile,revision,actor", [
    ("operator", 0, OWNER), ("ACT", 0, OWNER), ({"profile": "act"}, 0, OWNER),
    ("act", True, OWNER), ("act", -1, OWNER),
    ("act", 0, {**OWNER, "tenant_id": "foreign"}),
    ("act", 0, {**OWNER, "scopes": ["workspace.build"]}),
])
def test_t0518_profile_rejects_untyped_or_foreign_metadata_without_change(tmp_path, profile, revision, actor):
    store = WorkspaceStore(tmp_path)
    wid = store.create("owner", principal=tuple(OWNER.values()))
    before = store.status(wid)
    assert callable(getattr(store, "set_build_profile", None)), "human-owned profile CAS is missing"
    with pytest.raises(WorkspaceError):
        store.set_build_profile(wid, expected_revision=revision, profile=profile, principal=actor)
    assert store.status(wid) == before
