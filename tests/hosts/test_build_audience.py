"""Who the designed agent is for is a person's build-time choice, recorded like the build profile.

Human-only and owner-only: no BuildSpec key, draft, tool or service principal can make an agent internal. The record
travels with the composition check, the build manifest and the rollback metadata. The build-path half is in
test_brain_designer_audience.py."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest

from agentogami.buildspec_schema import load_archetype
from agentogami.contracts import PrincipalKind, Profile
from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.testing.db import run_async
from test_build_profile import HEADERS, fixture

OWNER = {"client_id": "client", "tenant_id": "tenant", "subject_id": "person"}


def test_audience_defaults_to_customer_without_a_write(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("owner", principal=tuple(OWNER.values()))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    record = store.build_audience(wid)
    assert {k: record[k] for k in ("audience", "revision", "actor")} == {"audience": "customer", "revision": 0, "actor": None}
    assert record["content_hash"].startswith("sha256:")
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_audience_cas_binds_the_owner_and_only_one_concurrent_choice_wins(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("owner", principal=tuple(OWNER.values()))
    gate = Barrier(2)

    def choose(audience):
        gate.wait(timeout=5)
        try:
            return WorkspaceStore(tmp_path).set_build_audience(wid, expected_revision=0, audience=audience, principal=OWNER)
        except WorkspaceError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(choose, ("internal", "customer")))
    winners = [record for record in results if record is not None]
    assert len(winners) == 1 and winners[0]["revision"] == 1 and winners[0]["actor"] == OWNER
    assert store.build_audience(wid) == winners[0]
    with pytest.raises(WorkspaceError, match="changed"):
        store.set_build_audience(wid, expected_revision=0, audience="internal", principal=OWNER)


@pytest.mark.parametrize("audience,revision,actor", [
    ("public", 0, OWNER), ("INTERNAL", 0, OWNER), ({"audience": "internal"}, 0, OWNER),
    ("internal", True, OWNER), ("internal", -1, OWNER),
    ("internal", 0, {**OWNER, "subject_id": "somebody-else"}),
    ("internal", 0, {**OWNER, "scopes": ["workspace.build"]}),
])
def test_audience_rejects_untyped_or_foreign_choices_without_change(tmp_path, audience, revision, actor):
    store = WorkspaceStore(tmp_path)
    wid = store.create("owner", principal=tuple(OWNER.values()))
    before = store.status(wid)
    with pytest.raises(WorkspaceError):
        store.set_build_audience(wid, expected_revision=revision, audience=audience, principal=actor)
    assert store.status(wid) == before


def test_an_owner_chooses_internal_and_the_check_and_the_next_read_say_so(tmp_path):
    app, store, _, _, wid = fixture(tmp_path)
    store.write_file(wid, "design/proposed-spec.json", json.dumps(load_archetype("browser")), "brain")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition"
            assert (await client.get(path + "/audience", headers=HEADERS)).json()["audience"] == "customer"
            before = await client.get(path, headers=HEADERS)
            assert before.json()["build_audience"]["audience"] == "customer"
            chosen = await client.put(path + "/audience", headers=HEADERS, json={"audience": "internal", "expected_revision": 0})
            assert chosen.status_code == 200, chosen.text
            assert chosen.json()["audience"] == "internal" and chosen.json()["revision"] == 1
            assert (await client.get(path + "/audience", headers=HEADERS)).json() == chosen.json()
            after = await client.get(path, headers=HEADERS)
            assert after.json()["build_audience"] == chosen.json()
            stale = await client.put(path + "/audience", headers=HEADERS, json={"audience": "customer", "expected_revision": 0})
            assert stale.status_code == 409
    run_async(scenario())
    assert store.build_audience(wid)["audience"] == "internal"


def test_the_check_compiles_with_the_chosen_audience(tmp_path, monkeypatch):
    """The check hands the compiler the person's recorded audience: customer by default, internal once chosen."""
    from agentogami.hosts import buildspec_validation as module
    app, store, _, _, wid = fixture(tmp_path)
    store.write_file(wid, "design/proposed-spec.json", json.dumps(load_archetype("browser")), "brain")
    seen = []
    real = module._validate_buildspec

    def spy(content, meta, *args, **kwargs):
        seen.append(meta.audience)
        return real(content, meta, *args, **kwargs)
    monkeypatch.setattr(module, "_validate_buildspec", spy)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition"
            assert (await client.get(path, headers=HEADERS)).status_code == 200
            await client.put(path + "/audience", headers=HEADERS, json={"audience": "internal", "expected_revision": 0})
            assert (await client.get(path, headers=HEADERS)).status_code == 200
    run_async(scenario())
    assert seen == ["customer", "internal"]


@pytest.mark.parametrize("options,status", [
    ({"kind": PrincipalKind.SERVICE}, 403), ({"kind": PrincipalKind.TRIGGER}, 403),
    ({"scopes": ()}, 403), ({"current_scopes": ()}, 403),
])
def test_a_non_human_or_unauthorised_caller_cannot_choose_the_audience(tmp_path, options, status):
    app, store, _, _, wid = fixture(tmp_path, **options)
    before = store.status(wid)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition/audience"
            assert (await client.put(path, headers=HEADERS, json={"audience": "internal", "expected_revision": 0})).status_code == status
            assert (await client.get(path, headers=HEADERS)).status_code == status
    run_async(scenario())
    assert store.status(wid) == before


@pytest.mark.parametrize("field,value", [("client_id", "other-client"), ("tenant_id", "other-tenant"), ("subject_id", "other-person")])
def test_a_non_owner_is_refused_and_nothing_changes(tmp_path, field, value):
    app, store, products, principal, wid = fixture(tmp_path)
    foreign = products.create(principal.model_copy(update={field: value}))
    before = store.status(foreign)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{foreign}/composition/audience"
            assert (await client.get(path, headers=HEADERS)).status_code == 404
            assert (await client.put(path, headers=HEADERS, json={"audience": "internal", "expected_revision": 0})).status_code == 404
    run_async(scenario())
    assert store.status(foreign) == before


@pytest.mark.parametrize("body", [
    {"audience": "public", "expected_revision": 0}, {"audience": "internal", "expected_revision": True},
    {"audience": "internal", "expected_revision": 0, "actor": {"subject_id": "forged"}},
])
def test_a_malformed_choice_is_refused_without_echo_or_write(tmp_path, body):
    app, store, _, _, wid = fixture(tmp_path)
    before = store.status(wid)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(f"/api/workspaces/{wid}/composition/audience", headers=HEADERS, json=body)
            assert response.status_code == 422 and "forged" not in response.text
    run_async(scenario())
    assert store.status(wid) == before


def test_the_client_can_choose_the_audience_before_any_design_exists_and_the_check_says_why_it_is_early(tmp_path):
    """G4 run 3 / G3 runs 5-6 (2026-10-22): on turn 1 a fresh workspace has no design/proposed-spec.json. The audience
    record needs none, so the choice works at once; the composition check, which does, answers 409 with the reason and
    the next step, not the generic 400 'workspace operation refused'."""
    app, _, _, _, wid = fixture(tmp_path)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition"
            early = await client.get(path, headers=HEADERS)
            assert early.status_code == 409, early.text
            assert "design" in early.json()["detail"] and "audience" in early.json()["detail"]
            record = await client.get(path + "/audience", headers=HEADERS)
            assert record.status_code == 200 and record.json()["revision"] == 0
            chosen = await client.put(path + "/audience", headers=HEADERS, json={"audience": "internal", "expected_revision": 0})
            assert chosen.status_code == 200 and chosen.json()["audience"] == "internal"
    run_async(scenario())
