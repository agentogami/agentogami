"""item 10 S10: the owner's workspace deletion over HTTP, on the real coordinator and forward migrations.

`GET /api/workspaces/{id}/deletion` writes nothing and tells the owner what would be erased, what is kept, the
legacy residue and every refusal with its ids; `DELETE /api/workspaces/{id}` answers 200 only when the workspace is
`erased` (a receipt for every custodian and the physical purge), never before. Every answer carries the product's notice."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, select
from test_run_erasure import OWNER, _lifecycle
from test_workspace_retirement_coordinator import _coordinator, _left, _populate, _rig

from agentogami.contracts import NotFound
from agentogami.hosts import workspace_deletion
from agentogami.hosts import workspace_retirement as retirement
from agentogami.hosts.auth import Authenticator

pytestmark = pytest.mark.postgres

NOTICE = ("erased from agentogami; copies already exported or sent, and backups, are not. "
          "Usage records (amounts only, no content) are kept for billing.")
TOKEN = "owner-token-for-the-deletion-routes"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _app(service, principals=None):
    authenticator = Authenticator([(hashlib.sha256(TOKEN.encode()).digest(), OWNER),
                                   *[(hashlib.sha256(token.encode()).digest(), who) for token, who in (principals or {}).items()]])
    app = FastAPI()
    app.include_router(workspace_deletion.workspace_deletion_router(service, authenticator))

    async def not_found(request, error):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "not found"}, status_code=404)
    app.add_exception_handler(NotFound, not_found)
    return app


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def test_the_preview_tells_the_owner_what_would_go_and_writes_nothing(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    before = _left(runtime_db, rig, world)

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            return await client.get(f"/api/workspaces/{rig.wid}/deletion", headers=HEADERS)
    answer = runtime_db.run(go)
    body = answer.json()
    assert answer.status_code == 200 and body["notice"] == NOTICE
    assert body["state"] == "active" and body["can_delete"] is True and body["refusals"] == []
    assert body["erase"]["runtime"]["members"] >= 1 and body["erase"]["vault"]["members"] >= 1
    assert body["kept"] == {} and body["residue"] == {}
    assert _left(runtime_db, rig, world) == before and _lifecycle(runtime_db, rig.binding)["state"] == "active"
    assert rig.store.retirement_state(rig.wid) is None, "a preview prepares nothing"


def test_the_preview_lists_the_shared_rows_kept_and_the_busy_work_with_its_ids(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    runtime_db.execute("UPDATE runs SET status='running' WHERE run_id=:r", {"r": world["root"]})

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            return await client.get(f"/api/workspaces/{rig.wid}/deletion", headers=HEADERS)
    body = runtime_db.run(go).json()
    assert body["can_delete"] is False
    runtime = [item for item in body["refusals"] if item["custodian"] == "runtime"]
    assert runtime and runtime[0]["busy"] == [world["root"]]
    assert body["notice"] == NOTICE


def test_the_preview_lists_a_kept_shared_credential_and_the_legacy_residue(runtime_db, tmp_path):
    from agentogami.hosts.credential_schema import sealed
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    ref = "cred-" + rig.wid
    other = rig.store.create("other", principal=("c1", "t1", "u1"))
    (rig.store._find(other) / "connections.md").write_text(
        "```json\n" + json.dumps({"ref": ref, "service": "s", "kind": "http", "scope": "r"}) + "\n```\n", encoding="utf-8")
    from datetime import datetime, timezone
    runtime_db.execute(insert(sealed).values(client_id="c1", tenant_id="t1", ref=ref, owner_subject_id="u1", revision=0,
        kind="api_key", key_id="k1", nonce=b"n" * 12, ciphertext=b"X", destination=None, created_by="u1",
        created_at=datetime.now(timezone.utc)))

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            return await client.get(f"/api/workspaces/{rig.wid}/deletion", headers=HEADERS)
    body = runtime_db.run(go).json()
    assert body["kept"] == {"credentials": [ref]} and body["can_delete"] is True


def test_delete_answers_200_only_once_the_workspace_is_erased_and_a_repeat_answers_the_same(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            first = await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            again = await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            preview = await client.get(f"/api/workspaces/{rig.wid}/deletion", headers=HEADERS)
            return first, again, preview
    first, again, preview = runtime_db.run(go)
    assert first.status_code == 200 and first.json()["state"] == "erased" and first.json()["complete"] is True
    assert first.json()["notice"] == NOTICE and again.json() == first.json()
    assert _lifecycle(runtime_db, rig.binding)["state"] == "erased"
    assert preview.json()["state"] == "erased" and preview.json()["can_delete"] is False
    assert _left(runtime_db, rig, world) == dict.fromkeys(_left(runtime_db, rig, world), 0)


def test_a_busy_workspace_is_409_with_the_ids_and_nothing_is_decided(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    runtime_db.execute("UPDATE runs SET status='running' WHERE run_id=:r", {"r": world["root"]})
    before = _left(runtime_db, rig, world)

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            return await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
    answer = runtime_db.run(go)
    body = answer.json()
    assert answer.status_code == 409 and body["error"] == "deletion_refused" and body["state"] == "active"
    assert world["root"] in json.dumps(body["refusals"]) and body["notice"] == NOTICE
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active" and _left(runtime_db, rig, world) == before


def test_a_decided_deletion_whose_purge_failed_is_never_reported_as_success_and_resumes(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    world = _populate(runtime_db, rig)
    failing = {"on": True}
    original = rig.artifacts.erase_names

    async def flaky(names):
        if failing["on"]:
            failing["on"] = False
            raise OSError("the disk is read-only")
        return await original(names)
    rig.artifacts.erase_names = flaky

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            first = await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            during = await client.get(f"/api/workspaces/{rig.wid}/deletion", headers=HEADERS)
            second = await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            return first, during, second
    first, during, second = runtime_db.run(go)
    assert first.status_code == 503 and first.json()["error"] == "deletion_incomplete"
    assert first.json()["state"] == "retiring" and first.json()["step"] == "physical" and first.headers["retry-after"]
    assert "OSError" not in first.text and "read-only" not in first.text, "no internal cause reaches the owner"
    assert during.json()["state"] == "retiring" and during.json()["resumable"] is True
    assert second.status_code == 200 and second.json()["state"] == "erased"
    assert all(not (rig.artifacts.root / name).exists() for name in world["names"])


def test_an_unknown_commit_is_503_and_not_a_success(runtime_db, tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    armed = {"on": False, "fired": False}
    real_publish, real_commit = lifecycle.publish_retirement, AsyncSession.commit

    async def publish(permit, **kwargs):
        armed["on"] = True
        return await real_publish(permit, **kwargs)

    async def commit(session):
        if armed["on"] and not armed["fired"]:
            armed["fired"] = True
            await real_commit(session)
            raise ConnectionError("the connection dropped during COMMIT")
        return await real_commit(session)
    monkeypatch.setattr(lifecycle, "publish_retirement", publish)
    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            return await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
    answer = runtime_db.run(go)
    assert answer.status_code == 503 and answer.json()["error"] == "deletion_unknown" and answer.json()["state"] == "unknown"


def test_only_the_owner_may_delete_and_nothing_answers_without_a_token(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    stranger = OWNER.model_copy(update={"subject_id": "u2"})
    service_principal = OWNER.model_copy(update={"kind": "service"})

    async def go(engine):
        app = _app(_coordinator(rig, engine), {"stranger-token": stranger, "service-token": service_principal})
        async with _client(app) as client:
            anonymous = await client.delete(f"/api/workspaces/{rig.wid}")
            wrong = await client.delete(f"/api/workspaces/{rig.wid}", headers={"Authorization": "Bearer nope"})
            other = await client.delete(f"/api/workspaces/{rig.wid}", headers={"Authorization": "Bearer stranger-token"})
            other_preview = await client.get(f"/api/workspaces/{rig.wid}/deletion", headers={"Authorization": "Bearer stranger-token"})
            service = await client.delete(f"/api/workspaces/{rig.wid}", headers={"Authorization": "Bearer service-token"})
            return anonymous, wrong, other, other_preview, service
    anonymous, wrong, other, other_preview, service = runtime_db.run(go)
    assert anonymous.status_code == 401 and wrong.status_code == 401
    assert other.status_code in (403, 404) and other_preview.status_code in (403, 404)
    assert service.status_code == 403 and service.json()["error"] == "deletion_refused"
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active"


def test_a_deployment_that_cannot_prove_its_ports_deletes_nothing_and_says_so():
    app = _app(None)

    async def go():
        async with _client(app) as client:
            return await client.delete("/api/workspaces/ws_x", headers=HEADERS), await client.get(
                "/api/workspaces/ws_x/deletion", headers=HEADERS)
    import asyncio
    deleted, preview = asyncio.run(go())
    assert deleted.status_code == preview.status_code == 503
    assert deleted.json()["error"] == "deletion_unavailable" and deleted.json()["notice"] == NOTICE


def test_the_composition_builds_the_coordinator_from_the_kernels_own_ports(runtime_db, tmp_path):
    rig = _rig(tmp_path)

    async def go(engine):
        units = __import__("test_run_erasure")._units(engine)
        kernel = SimpleNamespace(host=SimpleNamespace(artifacts=rig.artifacts, units=units, engine=engine),
                                 composer=rig.kernel.composer, spill=rig.kernel.spill, _spec_routes=None,
                                 _retirement_ports=SimpleNamespace(sandbox_writes=(), staging_root=None))
        authority = SimpleNamespace()
        service = workspace_deletion.workspace_retirement(kernel, rig.products, authority, attachment_writes=(rig.owned,))
        assert isinstance(service, retirement.WorkspaceRetirement) and service.authority is authority
        assert service.attachment_writes == (rig.owned,) and service.sandbox_writes == ()
        # The coordinator always adds the required `memory` custodian after the caller's extras
        assert [type(item) for item in service.extra] == [retirement.QualityFeedback, retirement.PersonMemory]
        assert isinstance(service.quality, retirement.QualityDeletion) and service.quality.engine is engine
        from agentogami.hosts.exec_erasure import NoExecProbe
        assert type(service.probe) is NoExecProbe and service.staging_root is None
        service._prove(rig.store)  # the proof passes for the owned composition
        assert workspace_deletion.workspace_retirement(SimpleNamespace(host=kernel.host), rig.products, authority) is None
        assert workspace_deletion.workspace_retirement(kernel, None, authority) is None
        kernel._retirement_ports = SimpleNamespace(sandbox_writes=(rig.owned,), staging_root=rig.staging)
        with_sandbox = workspace_deletion.workspace_retirement(kernel, rig.products, authority, attachment_writes=(rig.owned,))
        from agentogami.hosts.exec_erasure import DockerExecProbe
        assert type(with_sandbox.probe) is DockerExecProbe
        with_sandbox._prove(rig.store)
    runtime_db.run(go)


def test_the_sandbox_less_probe_refuses_when_a_row_names_an_exec_resource_it_cannot_check():
    from agentogami.hosts.exec_erasure import NoExecProbe
    probe = NoExecProbe()
    assert probe.present(()) == frozenset() and probe.staging_clear() is True
    with pytest.raises(RuntimeError):
        probe.present((("container", "agentogami-exec-" + "a" * 32),))


def test_a_sandbox_less_probe_is_not_accepted_next_to_a_sandbox(tmp_path):
    from agentogami.hosts.exec_erasure import NoExecProbe
    rig = _rig(tmp_path)
    for options in ({"staging_root": rig.staging}, {"sandbox_writes": (rig.owned,)}):
        with pytest.raises(retirement.RetirementRefused, match="Docker probe"):
            retirement.prove_ports(rig.kernel, rig.products, attachment_writes=(rig.owned,), probe=NoExecProbe(), **options)


def test_the_refusal_view_names_who_refused_and_which_rows_without_content():
    from agentogami.kernel.budget.erasure import BudgetCustodyRefused
    from agentogami.kernel.policy.erasure import CustodyRefused
    view = retirement.refusal_view("runtime", retirement.RetirementRefused(
        "budget", "x", cause=BudgetCustodyRefused(busy=("attempt-2", "attempt-1"))))
    assert view == {"custodian": "budget", "reason": "workspace budget rows cannot be erased completely",
                    "busy": ["attempt-1", "attempt-2"], "residue": [], "shared": []}
    refused = CustodyRefused("tasks", busy=("t2", "t1"), residue=("r1",), reason="x" * 1000)
    view = retirement.refusal_view("tasks", retirement.RetirementRefused("tasks", "m", cause=refused))
    assert view["custodian"] == "tasks" and view["busy"] == ["t1", "t2"] and view["residue"] == ["r1"]
    assert len(view["reason"]) == 300
    many = retirement.refusal_view("runtime", CustodyRefused("runtime", busy=[f"r{n:04d}" for n in range(500)]))
    assert len(many["busy"]) == 200


def test_a_stranger_learns_nothing_of_a_deleted_workspace(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    stranger = OWNER.model_copy(update={"subject_id": "u2"})

    async def current(client_id, tenant_id, subject_id):  # u2 is a real user of the same tenant
        return SimpleNamespace(principal=OWNER if subject_id == "u1" else stranger)

    async def go(engine):
        service = _coordinator(rig, engine, authority=SimpleNamespace(current=current))
        async with _client(_app(service, {"stranger-token": stranger})) as client:
            await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            hers = {"Authorization": "Bearer stranger-token"}
            return (await client.get(f"/api/workspaces/{rig.wid}/deletion", headers=hers),
                    await client.delete(f"/api/workspaces/{rig.wid}", headers=hers))
    preview, deleted = runtime_db.run(go)
    assert preview.status_code in (403, 404) and deleted.status_code in (403, 404)
    assert "erased" not in {value for body in (preview.json(), deleted.json()) for value in body.values() if isinstance(value, str) and value != NOTICE}


def test_a_second_deletion_while_one_runs_is_409_running_and_a_refusal_after_the_commit_is_503_retiring(runtime_db, tmp_path):
    from test_run_erasure import _units

    from agentogami.kernel.state.advisory import advisory_lock
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            async with advisory_lock(_units(engine), f"agentogami:workspace-retirement:c1:t1:{rig.wid}"):
                running = await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            return running
    running = runtime_db.run(go)
    assert running.status_code == 409 and running.json()["error"] == "deletion_running" and "state" not in running.json()
    assert _lifecycle(runtime_db, rig.binding)["state"] == "active"


def test_a_port_refusal_on_a_resumed_deletion_is_503_retiring_not_409_active(runtime_db, tmp_path):
    rig = _rig(tmp_path)
    _populate(runtime_db, rig)
    original = rig.artifacts.erase_names
    state = {"fail": True}

    async def flaky(names):
        if state["fail"]:
            state["fail"] = False
            raise OSError("the disk is read-only")
        return await original(names)
    rig.artifacts.erase_names = flaky

    async def go(engine):
        async with _client(_app(_coordinator(rig, engine))) as client:
            first = await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            rig.kernel.host.artifacts = SimpleNamespace()  # the composition no longer proves its ports
            second = await client.delete(f"/api/workspaces/{rig.wid}", headers=HEADERS)
            return first, second
    first, second = runtime_db.run(go)
    assert first.status_code == 503
    assert second.status_code == 503 and second.json()["error"] == "deletion_incomplete"
    assert second.json()["state"] == "retiring" and second.json()["step"] == "ports"
