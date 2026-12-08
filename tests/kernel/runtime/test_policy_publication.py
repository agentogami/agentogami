"""T03.09: deployment operators publish durable, scoped pause controls on the host."""

from __future__ import annotations

import hashlib
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from agentogami.contracts import ApprovalStatus, Principal
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import current_revision, record_revision
from agentogami.kernel.state import SqlUnitOfWorkFactory
from test_dispatch_admission import resume, write_rig
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres
URL = "/api/policy/revisions"


def operator(rig, **changes):
    return rig.principal().model_copy(update={"subject_id": "deployment-operator", "scopes": frozenset({"operator"}), **changes})


def host(rig, engine, principal: Principal, *, current: Principal | None = None, revoked=False, clock=None):
    token = "policy-publication-test-bearer-0123456789"
    auth = Authenticator([(hashlib.sha256(token.encode()).digest(), principal)], identities=[] if revoked else [
        CurrentIdentity(principal if current is None else current, frozenset()),
    ])

    def forbidden_artifact(*args, **kwargs):
        pytest.fail("policy publication invoked the artifact store")

    # The one app also constructs credential/attachment routes. These policy
    # requests have credentials disabled and must never use the artifact store.
    kernel = SimpleNamespace(client=SimpleNamespace(deploy=SimpleNamespace(credentials=None)),
        host=SimpleNamespace(units=SqlUnitOfWorkFactory(engine),
        artifacts=SimpleNamespace(put=forbidden_artifact, open=forbidden_artifact,
                                  collect_unreferenced=forbidden_artifact), settings=SimpleNamespace(
        client_id=rig.client_id, max_body_bytes=1_000_000)), clock=clock or rig.clock,
        root_scope=SimpleNamespace(tools=()), runtime=SimpleNamespace(), _spec_routes=None, _brain_services=None)
    return create_app(kernel, auth), {"Authorization": f"Bearer {token}"}


def test_operator_publication_appends_and_preserves_policy(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    assert rig.execute().error is None
    [base] = runtime_db.rows("policy_revisions", "client_id=:c", {"c": rig.client_id})

    async def check(engine):
        app, headers = host(rig, engine, operator(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            control = {"mode": "emergency_stop", "tenant_id": "t1", "tool": "probe.write"}
            responses = []
            for controls in ([control], [control], [], [control]):
                reply = await client.post(URL, headers=headers, json={"controls": controls})
                assert reply.status_code == 200, reply.text
                responses.append(reply.json())
            assert [r["revision"] for r in responses] == [2, 2, 3, 4]
            assert responses[0] == responses[1]
            assert responses[0]["content"]["approvals"] == base["content"]["approvals"]
            assert responses[0]["author"] == "deployment-operator"
            assert responses[0]["tenant_id"] == "*"

    runtime_db.run(check)
    rows = runtime_db.rows("policy_revisions", "client_id=:c", {"c": rig.client_id})
    assert len(rows) == 4 and rows[0] == base
    assert rig.probe.looked == []


def test_current_policy_includes_publication_after_transaction_opened(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    assert rig.execute().error is None

    async def check(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(scope_of(rig.principal())) as admission_unit:
            opened_at = (await admission_unit.session.execute(select(func.now()))).scalar_one()
            async with engine.connect() as connection:
                published_at = (await connection.execute(select(func.clock_timestamp()))).scalar_one()
            assert published_at > opened_at
            app, headers = host(rig, engine, operator(rig), clock=lambda: published_at)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                reply = await client.post(URL, headers=headers, json={"controls": [{"mode": "read_only"}]})
                assert reply.status_code == 200, reply.text
                current = await current_revision(admission_unit)
                assert current.revision == reply.json()["revision"] == 2

    runtime_db.run(check)


def test_emergency_stop_denies_approved_pending_write(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)

    async def stop(engine):
        app, headers = host(rig, engine, operator(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post(URL, headers=headers, json={"controls": [{"mode": "emergency_stop"}]})
            assert reply.status_code == 200, reply.text

    runtime_db.run(stop)
    resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert operation["status"] == "rejected"
    assert approval["status"] == "approved"
    assert rig.probe.looked == []
    events = rig.events(run_id)
    assert len([event for event in events if event["type"] == "operation.rejected"]) == 1
    assert not [event for event in events if event["type"] in {"operation.attempt", "operation.outcome"}]


@pytest.mark.parametrize("attack", ["nonoperator", "revoked", "lost_scope", "other_client"])
def test_policy_publication_requires_current_deployment_operator(runtime_db, monkeypatch, attack):
    rig, _ = write_rig(runtime_db, monkeypatch)
    assert rig.execute().error is None
    before = runtime_db.rows("policy_revisions", "true", {})
    principal = operator(rig)
    current = None
    if attack == "nonoperator":
        principal = rig.principal()
    if attack == "lost_scope":
        current = principal.model_copy(update={"scopes": frozenset()})
    if attack == "other_client":
        principal = operator(rig, client_id="foreign-deployment")

    async def check(engine):
        app, headers = host(rig, engine, principal, current=current, revoked=attack == "revoked")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post(URL, headers=headers, json={"controls": [{"mode": "emergency_stop"}]})
            assert reply.status_code == 403, reply.text

    runtime_db.run(check)
    assert runtime_db.rows("policy_revisions", "true", {}) == before
    assert rig.probe.looked == []


@pytest.mark.parametrize("narrowing", ["tenant", "tool", "client"])
def test_published_controls_preserve_unmatched_admission(runtime_db, monkeypatch, narrowing):
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    decide(rig, first.lease.run_id, ApprovalStatus.APPROVED)
    target = rig
    control = {"mode": "read_only"}
    if narrowing == "tenant":
        control["tenant_id"] = "other-tenant"
    if narrowing == "tool":
        control["tool"] = "other.tool"
    if narrowing == "client":
        target = replace(rig, client_id=rig.client_id + "-other")

    async def publish(engine):
        if narrowing == "client":
            async with SqlUnitOfWorkFactory(engine)(scope_of(target.principal())) as uow:
                await record_revision(uow, target.client_id, rig.agent.policy,
                                      author="other-deployment", effective_at=rig.clock())
        app, headers = host(target, engine, operator(target))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post(URL, headers=headers, json={"controls": [control]})
            assert reply.status_code == 200, reply.text

    runtime_db.run(publish)
    resume(rig, first.lease.run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": first.lease.run_id})
    assert operation["status"] == "succeeded"
    assert len(rig.probe.looked) == 1


def test_operator_route_rejects_identity_and_rule_injection(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    assert rig.execute().error is None
    before = runtime_db.rows("policy_revisions", "true", {})

    async def check(engine):
        app, headers = host(rig, engine, operator(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post(URL, content="{broken")).status_code == 401
            for body in ({}, {"controls": None}, {"controls": [{"mode": "allow"}]},
                         {"controls": [{"mode": "read_only", "tenant_id": ""}]},
                         {"controls": [{"mode": "read_only", "client_id": "foreign"}]}):
                assert (await client.post(URL, headers=headers, json=body)).status_code == 422
            for field in ("client_id", "author", "approvals", "roles", "effective_at"):
                reply = await client.post(URL, headers=headers, json={"controls": [], field: "forged-private-value"})
                assert reply.status_code == 422
                assert "forged-private-value" not in reply.text

    runtime_db.run(check)
    assert runtime_db.rows("policy_revisions", "true", {}) == before


def test_concurrent_operator_publication_serializes_revision_numbers(runtime_db, monkeypatch):
    rig, _ = write_rig(runtime_db, monkeypatch)
    assert rig.execute().error is None

    async def check(engine):
        app, headers = host(rig, engine, operator(rig))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            responses = await asyncio.gather(*[
                client.post(URL, headers=headers, json={"controls": [{"mode": mode}]})
                for mode in ("emergency_stop", "read_only")
            ])
            assert [response.status_code for response in responses] == [200, 200]
            assert sorted(response.json()["revision"] for response in responses) == [2, 3]

    runtime_db.run(check)
    assert len(runtime_db.rows("policy_revisions", "client_id=:c", {"c": rig.client_id})) == 3
