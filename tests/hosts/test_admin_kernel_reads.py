"""05.21 bounded admin reads: real host, identity boundary and PostgreSQL rows.

The legacy cross-tenant static token is intentionally not authority here.
Port privacy, read-only and alias precautions from test_admin_read_contract.
"""

from contextlib import asynccontextmanager
from datetime import timedelta
import asyncio

import httpx
import pytest
from sqlalchemy import delete, select, update
from test_api import (
    ALICE, BOB, CAROL, OPS, TABLE, Clock, api_client, api_db, no_network,
    on_the_host, serving, token_entry, with_tokens,
)
from wiring_harness import settings_for

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.kernel.budget.scopes import principal_key
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


PRIVATE = "ADMIN-PRIVATE-CONTENT-CANARY"


async def settle_admin_exports(api):
    """Finish the real relay's independent writes before asserting GET purity."""
    async def drain():
        while True:
            await api.kernel.relay.run_once()
            async with api.host.engine.connect() as conn:
                pending = (await conn.execute(select(tables.outbox_events.c.event_id).where(
                    tables.outbox_events.c.client_id == api.host.settings.client_id,
                    tables.outbox_events.c.exported_at.is_(None)).limit(1))).first()
            if pending is None:
                return
    await asyncio.wait_for(drain(), timeout=5)


@pytest.mark.postgres
def test_t0521_admin_detail_reports_only_verified_workspace_root_budget_usage(api_db, tmp_path_factory):
    from test_workspace_run_attribution import workspace_client

    tmp = tmp_path_factory.mktemp("ad")
    root = api_client(tmp)
    transport = CensusTransport("anthropic", [Text("measured admin answer")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=transport) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                other = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                admitted = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                    json={"input": PRIVATE, "request_key": "admin-measured"})
                assert admitted.status_code == 202, admitted.text
                run_id = admitted.json()["run_id"]
                [lease] = await api.kernel.runtime.claim("admin-measured-worker", 1)
                await api.kernel.runtime.execute(lease)
                measured = (await client.get(f"/api/runs/{run_id}", headers=ALICE)).json()["usage"]
                assert measured["settled"]["amount"] > 0
                # A child tree member must not charge its root a second time.
                # Hostile foreign root rows may reuse the owner's subject id.
                async with api.host.engine.begin() as conn:
                    original = dict((await conn.execute(select(tables.runs).where(
                        tables.runs.c.run_id == run_id))).mappings().one())
                    for boundary in ("child", "client_id", "tenant_id"):
                        hostile = {**original, "run_id": run_id + "-" + boundary}
                        if boundary == "child":
                            hostile["parent_run_id"] = run_id
                        else:
                            hostile["root_run_id"] = hostile["run_id"]
                            if boundary != "subject_id":
                                hostile[boundary] = "foreign"
                            hostile["principal"] = {**original["principal"], boundary: "foreign"}
                        await conn.execute(tables.runs.insert().values(**hostile))
                for session in (f"brain:{other}", "ordinary-admin-run"):
                    queued = await client.post(f"/api/sessions/{session}/runs", headers=ALICE,
                        json={"input": PRIVATE, "request_key": session})
                    assert queued.status_code == 202, queued.text
                await settle_admin_exports(api)
                before = await admin_control_snapshot(api)
                response = await client.get(f"/api/admin/workspaces/{wid}/detail", headers=OPS,
                    params={"tenant_id": "t2", "subject_id": "u2", "run_id": queued.json()["run_id"]})
                assert response.status_code == 200, response.text
                assert response.json()["usage"] == {"state": "available", "data": {
                    "source": "kernel_root_budgets", "runs": [
                        {"run_id": run_id, "status": "completed", "usage": measured}],
                }}
                assert PRIVATE not in response.text
                for auth in (ALICE, BOB, CAROL):
                    refused = await client.get(f"/api/admin/workspaces/{wid}/detail", headers=auth)
                    absent = await client.get("/api/admin/workspaces/ws_000000000000/detail", headers=auth)
                    assert refused.status_code == absent.status_code == 404
                    assert refused.content == absent.content
                empty = await client.get(f"/api/admin/workspaces/{other}/detail", headers=OPS)
                assert empty.json()["usage"]["data"]["runs"][0]["status"] == "admitted"
                assert await admin_control_snapshot(api) == before

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["remove-token", "remove-operator"])
def test_t0521_admin_reads_recheck_current_deployment_authority_after_restart(api_db, tmp_path_factory, change):
    from test_workspace_run_attribution import workspace_client

    tmp = tmp_path_factory.mktemp("ad")
    root = api_client(tmp)

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                products.store().record_feedback(wid, rating="down", comment=PRIVATE)
                paths = ["/api/admin/inbox", "/api/admin/tenants", f"/api/admin/workspaces/{wid}/detail",
                    f"/api/admin/workspaces/{wid}/transcripts/brain"]
                for path in paths:
                    response = await client.get(path, headers=OPS)
                    assert response.status_code == 200, response.text
                before = await admin_control_snapshot(api)
        entries = list(TABLE[:3])
        if change == "remove-operator":
            entries.append(token_entry("ops", "t1", "u9", "text.read"))
        with_tokens(root, *entries)
        # Deployment identity is immutable within one process. Restart is
        # the supported revocation boundary; no fake mutable auth service.
        async with serving(settings_for(api_db, tmp, root), root) as api:
            for path in paths:
                refused = await api.client.get(path, headers=OPS)
                assert refused.status_code == (401 if change == "remove-token" else 404), refused.text
                assert PRIVATE not in refused.text
            assert await admin_control_snapshot(api) == before

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("fault", ["request", "workspace-subject", "missing-budget", "foreign-budget-client", "foreign-budget-tenant", "unbound"])
def test_t0521_admin_detail_isolates_unverifiable_usage_without_partial_success(api_db, tmp_path_factory, caplog, fault):
    from test_workspace_run_attribution import workspace_client

    tmp = tmp_path_factory.mktemp("ad")
    root = api_client(tmp)
    transport = CensusTransport("anthropic", [Text("first measured answer")])

    async def scenario():
        async with serving(settings_for(api_db, tmp, root), root, model=transport) as api:
            async with workspace_client(api, root) as (client, products):
                wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
                url = f"/api/sessions/brain:{wid}/runs"
                first = await client.post(url, headers=ALICE, json={"input": "first", "request_key": "admin-first"})
                assert first.status_code == 202, first.text
                [lease] = await api.kernel.runtime.claim("admin-corrupt-worker", 1)
                await api.kernel.runtime.execute(lease)
                second = await client.post(url, headers=ALICE, json={"input": PRIVATE, "request_key": "admin-second"})
                assert second.status_code == 202, second.text
                run_id = second.json()["run_id"]
                products.store().record_feedback(wid, rating="up", comment="independent retained evidence")
                async with api.host.engine.begin() as conn:
                    if fault == "request":
                        await conn.execute(update(tables.run_requests).where(tables.run_requests.c.run_id == run_id)
                            .values(fingerprint=PRIVATE))
                    elif fault in {"workspace-subject", "unbound"}:
                        events = tables.outbox_events
                        payload = dict((await conn.execute(select(events.c.payload).where(
                            events.c.run_id == run_id, events.c.type == "run.admitted"))).scalar_one())
                        if fault == "unbound":
                            payload.pop("workspace")
                        else:
                            payload["workspace"] = {**payload["workspace"], "subject_id": PRIVATE}
                        await conn.execute(update(events).where(events.c.run_id == run_id,
                            events.c.type == "run.admitted").values(payload=payload))
                    else:
                        budgets = tables.budget_scopes
                        target = (budgets.c.key == run_id, budgets.c.kind == "root_run")
                        if fault == "missing-budget":
                            await conn.execute(delete(budgets).where(*target))
                        else:
                            boundary = "client_id" if fault == "foreign-budget-client" else "tenant_id"
                            await conn.execute(update(budgets).where(*target).values(**{boundary: "foreign"}))
                before = await admin_control_snapshot(api)
                response = await client.get(f"/api/admin/workspaces/{wid}/detail", headers=OPS)
                assert response.status_code == 200, response.text
                assert response.json()["usage"] == {"state": "unavailable", "data": None,
                    "reason": "usage evidence is unavailable"}
                assert response.json()["feedback"]["data"]["feedback"][0]["comment"] == "independent retained evidence"
                for auth in (ALICE, CAROL):
                    refused = await client.get(f"/api/admin/workspaces/{wid}/detail", headers=auth)
                    assert refused.status_code == 404
                assert PRIVATE not in response.text and PRIVATE not in caplog.text
                assert await admin_control_snapshot(api) == before

    on_the_host(root, scenario())


@asynccontextmanager
async def admin_host(schema, tmp_path, root):
    clock = Clock()
    async with serving(settings_for(schema, tmp_path, root), root, clock=clock) as api:
        auth = await authenticator_for(api.kernel)
        app = create_app(api.kernel, auth)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
            api.client = client
            yield api, clock


async def seed_admin_rows(api, clock):
    """Actual persisted metadata and private payloads, including hostile scope joins."""
    client = api.host.settings.client_id
    now = clock()
    owners = [(client, "t1", "u1"), (client, "t1", "u2"),
              (client, "t2", "u1"), (client + "-foreign", "t1", "u1"),
              (client, "t1", "u1"), (client, "t1", "u1")]
    async with api.host.engine.begin() as conn:
        for n, (client_id, tenant_id, subject_id) in enumerate(owners):
            run_id, op_id, approval_id = (f"admin-{kind}-{client}-{n}" for kind in ("run", "op", "approval"))
            principal = Principal(client_id=client_id, tenant_id=tenant_id, subject_id=subject_id,
                                  kind=PrincipalKind.USER, scopes=frozenset({"text.read"}))
            await conn.execute(tables.runs.insert().values(
                client_id=client_id, tenant_id=tenant_id, run_id=run_id, session_id=run_id,
                root_run_id=run_id, status="waiting_approval" if n < 4 else "completed", spec_hash="synthetic",
                core_release="1.0.0", principal=principal.model_dump(mode="json"), scope={"private": PRIVATE},
                deadline=now + timedelta(days=1), policy_revision=1, input=PRIVATE, result={"secret": PRIVATE},
                active_time_s=0.0, cancel_requested=False, generation=0, revision=0,
                resume_requested=False, policy_denials=0, created_at=now,
            ))
            await conn.execute(tables.operations.insert().values(
                client_id=client_id, tenant_id=tenant_id, op_id=op_id, run_id=run_id,
                tool_call_id=f"call-{n}", tool="text.words", tool_version="1", effect="read",
                args={"nested": {"token": PRIVATE}}, preconditions={"private": PRIVATE},
                description=PRIVATE, digest=f"digest-{n}", status="awaiting_approval" if n < 4 else "rejected",
                approval_id=approval_id, reason=PRIVATE, created_at=now,
            ))
            await conn.execute(tables.approvals.insert().values(
                client_id=client_id, tenant_id=tenant_id, approval_id=approval_id, op_id=op_id,
                run_id=run_id, tool="text.words", tool_version="1", digest=f"digest-{n}",
                requested_by=subject_id, reviewers={"roles": ["not-an-operator-role"]}, note=PRIVATE,
                policy_revision=1, expires_at=now + timedelta(hours=1 if n != 1 else -1),
                revision=0, status="pending" if n < 4 else ("denied" if n == 4 else "expired"),
                status_reason=PRIVATE, created_at=now,
            ))
        for tenant, kind, key, amount in [("t1", "principal", principal_key("t1", "u1"), 100),
                                          ("t2", "principal", principal_key("t2", "u1"), 900),
                                          ("*", "deployment", client, 800)]:
            await conn.execute(tables.budget_scopes.insert().values(
                client_id=client, tenant_id=tenant, kind=kind, key=key, period="2001-02-03",
                currency="USD", allowance=1000, settled=amount, held=7,
                model_requests=2, tool_calls=3, created_at=now,
            ))
    return client


async def seed_admin_join_probes(api, client):
    """Each row can be in scope while one of its associated rows is foreign."""
    async with api.host.engine.begin() as conn:
        base_run = dict((await conn.execute(select(tables.runs).where(
            tables.runs.c.run_id == f"admin-run-{client}-0"))).mappings().one())
        base_op = dict((await conn.execute(select(tables.operations).where(
            tables.operations.c.op_id == f"admin-op-{client}-0"))).mappings().one())
        base_approval = dict((await conn.execute(select(tables.approvals).where(
            tables.approvals.c.approval_id == f"admin-approval-{client}-0"))).mappings().one())
        for entity in ("approval", "operation", "run"):
            for boundary, foreign in (("client_id", client + "-foreign"), ("tenant_id", "t2")):
                suffix = f"{entity}-{boundary}"
                op = {**base_op, "op_id": f"probe-op-{client}-{suffix}", "tool_call_id": suffix}
                approval = {**base_approval, "approval_id": f"probe-approval-{client}-{suffix}", "op_id": op["op_id"]}
                op["approval_id"] = approval["approval_id"]
                if entity == "run":
                    run = {**base_run, "run_id": f"probe-run-{client}-{suffix}",
                           "session_id": f"probe-session-{client}-{suffix}", boundary: foreign}
                    run["principal"] = {**run["principal"], boundary: foreign}
                    await conn.execute(tables.runs.insert().values(**run))
                    op["run_id"] = approval["run_id"] = run["run_id"]
                elif entity == "operation":
                    op[boundary] = foreign
                else:
                    approval[boundary] = foreign
                await conn.execute(tables.operations.insert().values(**op))
                await conn.execute(tables.approvals.insert().values(**approval))


@pytest.mark.postgres
def test_admin_reads_scoped_to_principal(api_db, tmp_path):
    root = api_client(tmp_path)
    async def scenario():
        async with admin_host(api_db, tmp_path, root) as (api, clock):
            client = await seed_admin_rows(api, clock)
            response = await api.client.get("/api/admin/inbox", headers=OPS)
            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"approvals", "questions"}
            expected = {f"admin-approval-{client}-0", f"admin-approval-{client}-1"}
            assert {row["approval_id"] for row in body["approvals"]} == expected
            assert {row["expired"] for row in body["approvals"]} == {False, True}
            for row in body["approvals"]:
                assert set(row) == {"approval_id", "op_id", "run_id", "tool", "status", "revision",
                                    "created_at", "expires_at", "expired"}
                assert row["status"] == "pending"
            assert body["questions"]["state"] == "unavailable"
            assert body["questions"]["data"] is None
            assert PRIVATE not in response.text
            other = await api.client.get("/api/admin/inbox", headers=CAROL)
            assert other.status_code == 200
            assert [row["approval_id"] for row in other.json()["approvals"]] == [f"admin-approval-{client}-2"]
            await seed_admin_join_probes(api, client)
            joined = await api.client.get("/api/admin/inbox", headers=OPS)
            assert joined.status_code == 200
            assert {row["approval_id"] for row in joined.json()["approvals"]} == expected

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_admin_routes_are_404_to_a_non_operator_exactly_like_a_route_that_is_not_there(api_db, tmp_path):
    """What a caller may not see reads as not found. A token without the operator scope gets the 404
    of an admin route that does not exist (same status, same bytes), so the surface cannot be probed for what it
    holds or whether it is on; 403 would say "it is here, and you may not". A missing token is 401."""
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            nothing = await api.client.get("/api/admin/no-such-route", headers=ALICE)
            assert nothing.status_code == 404
            for path in ("/api/admin/tenants", "/api/admin/inbox"):
                for auth in (ALICE, BOB):
                    refused = await api.client.get(path, headers=auth)
                    assert (refused.status_code, refused.content) == (nothing.status_code, nothing.content), path
                assert (await api.client.get(path, headers=OPS)).status_code == 200
                assert (await api.client.get(path)).status_code == 401

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0521_admin_tenant_aggregation_uses_measured_scoped_rows(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with admin_host(api_db, tmp_path, root) as (api, clock):
            await seed_admin_rows(api, clock)
            response = await api.client.get("/api/admin/tenants?tenant_id=t2&client_id=foreign", headers=OPS)
            assert response.status_code == 200, response.text
            [tenant] = response.json()["tenants"]
            assert tenant["tenant_id"] == "t1"
            assert tenant["runs"] == [{"status": "completed", "count": 2}, {"status": "waiting_approval", "count": 2}]
            assert tenant["operations"] == [{"status": "awaiting_approval", "count": 2}, {"status": "rejected", "count": 2}]
            assert tenant["approvals"] == [{"status": "denied", "count": 1}, {"status": "expired", "count": 1},
                                           {"status": "pending", "count": 2}]
            assert tenant["pending_approvals"] == 1
            assert tenant["expired_pending_approvals"] == 1
            assert tenant["budget_scopes"] == [{"kind": "principal", "key": principal_key("t1", "u1"), "period": "2001-02-03",
                                                "currency": "USD", "allowance": 1000, "settled": 100, "held": 7}]
            for field in ("ledger", "residency", "admission", "workspaces"):
                assert tenant[field]["state"] == "unavailable"
                assert tenant[field]["data"] is None
                assert isinstance(tenant[field]["reason"], str) and tenant[field]["reason"]
            assert PRIVATE not in response.text
            foreign = await api.client.get("/api/admin/tenants", headers=CAROL)
            [other] = foreign.json()["tenants"]
            assert other["tenant_id"] == "t2"
            assert other["runs"] == [{"status": "waiting_approval", "count": 1}]
            assert other["budget_scopes"][0]["settled"] == 900

    on_the_host(root, scenario())


async def admin_control_snapshot(api):
    async with api.host.engine.connect() as conn:
        return {table.name: [dict(row) for row in (await conn.execute(
            select(table).order_by(*table.primary_key.columns))).mappings()]
            for table in (tables.runs, tables.operations, tables.approvals, tables.budget_scopes,
                          tables.reservations, tables.outbox_events, tables.event_sequences,
                          tables.run_requests, tables.messages)}


@pytest.mark.postgres
def test_t0521_admin_authentication_and_reads_have_no_mutation_aliases(api_db, tmp_path):
    root = api_client(tmp_path)
    # A real deployment token for a non-operator in another tenant, alongside
    # the two local non-operators and local operator.
    with_tokens(root, TABLE[0], TABLE[1], token_entry("carol", "t2", "u1", "text.read"), TABLE[3])

    async def scenario():
        async with admin_host(api_db, tmp_path, root) as (api, clock):
            await seed_admin_rows(api, clock)
            before = await admin_control_snapshot(api)
            for path in ("/api/admin/tenants", "/api/admin/inbox"):
                unauthenticated = await api.client.get(path)
                assert unauthenticated.status_code == 401
                query_token = await api.client.get(path + "?access_token=not-a-real-token", headers=OPS)
                assert query_token.status_code == 401
                for headers in (ALICE, BOB, CAROL):
                    refused = await api.client.get(path, headers=headers)
                    unknown = await api.client.get("/api/admin/does-not-exist", headers=headers)
                    assert refused.status_code == unknown.status_code == 404
                    assert refused.content == unknown.content
                assert (await api.client.get(path, headers=OPS)).status_code == 200
                for method in ("POST", "PUT", "PATCH", "DELETE"):
                    refused = await api.client.request(method, path, headers=OPS,
                        json={"decision": "approve", "path": "../../status.json", "value": PRIVATE})
                    assert refused.status_code == 405
                    assert PRIVATE not in refused.text
            assert await admin_control_snapshot(api) == before

    on_the_host(root, scenario())
