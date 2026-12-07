"""The real product telemetry route, behind the host's bearer boundary."""

from contextlib import asynccontextmanager
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_api import ALICE, BOB, CAROL, OPS, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text


@pytest.fixture(autouse=True)
def preserve_t0510_kernel_telemetry_redaction_registry():
    from agentogami.kernel.events import redact

    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


@asynccontextmanager
async def telemetry_client(api, root):
    services = ProductServices(root / "workspaces")
    authenticator = await authenticator_for(api.kernel)
    app = create_app(api.kernel, authenticator, products=services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test",
    ) as client:
        yield client, services


@pytest.mark.postgres
def test_t0510_kernel_telemetry_returns_owned_retained_counts_and_unavailable_usage(api_db, tmp_path_factory):
    # Workspace filenames contain ownership hashes; leave Windows path headroom.
    tmp_path = tmp_path_factory.mktemp("t")
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            async with telemetry_client(api, root) as (client, services):
                created = await client.post("/api/workspaces", json={}, headers=ALICE)
                assert created.status_code == 201, created.text
                wid = created.json()["workspace_id"]
                store = services.store()
                store.write_spec_version(wid, {"v": 1, "toggles": {}})
                store.set_current(wid, 1, reason="build")
                store.append_golden_case(wid, {
                    "kind": "exact", "input": "question", "expected": "answer",
                    "difficulty": "easy", "privacy": "normal",
                }, approved_by="test-user-confirmed")
                store.record_feedback(wid, rating="up", comment="private feedback marker")
                promoted = store.record_feedback(wid, rating="down")
                store.mark_feedback_promoted(wid, promoted)
                store.write_eval_report(wid, {
                    "spec_version": 1, "totals": {"passed": 1, "of": 1}, "still_failing": [],
                })
                response = await client.get(f"/api/workspaces/{wid}/telemetry", headers=ALICE)
                assert response.status_code == 200, response.text
                assert response.json() == {
                    "workspace_id": wid, "client_agent_id": None, "spec_current": 1,
                    "usage": None, "usage_total": None,
                    "availability": {
                        "usage": False, "usage_total": False,
                        "reason": "trusted_workspace_run_binding_unavailable",
                    },
                    "golden_cases": 1, "eval_reports": 1,
                    "feedback": {"total": 2, "up": 1, "down": 1, "promoted": 1},
                }
                assert "private feedback marker" not in response.text

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_kernel_telemetry_get_preserves_records_and_never_repairs_eval_reports(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("t")
    root = api_client(tmp_path)
    transport = CensusTransport("anthropic", [Text("recorded answer")])

    async def kernel_records(api):
        result = {}
        async with api.host.engine.connect() as connection:
            for table in (tables.runs, tables.run_requests, tables.run_segments, tables.messages,
                          tables.budget_scopes, tables.reservations, tables.message_tool_calls,
                          tables.operations, tables.approvals, tables.outbox_events, tables.event_sequences):
                rows = await connection.execute(select(table).where(
                    table.c.client_id == api.host.settings.client_id,
                ).order_by(*table.primary_key.columns))
                result[table.name] = [dict(row) for row in rows.mappings()]
        return result

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=transport) as api:
            async with telemetry_client(api, root) as (client, services):
                wid = (await client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
                # The real authenticated runtime accepts this exact name. Its
                # spelling still cannot prove a workspace attribution.
                admitted = await client.post(f"/api/sessions/brain:{wid}/runs", headers=ALICE,
                                             json={"input": "answer", "request_key": "telemetry-exact"})
                assert admitted.status_code == 202, admitted.text
                run_id = admitted.json()["run_id"]
                [lease] = await api.kernel.runtime.claim("telemetry-worker", 1)
                assert lease.run_id == run_id
                await api.kernel.runtime.execute(lease)
                recorded = (await client.get(f"/api/runs/{run_id}", headers=ALICE)).json()
                assert recorded["usage"]["settled"]["amount"] > 0, recorded
                assert len(transport.requests) == 1
                for index, session in enumerate((f"spoof-brain:{wid}-suffix", "unbound-telemetry-session")):
                    queued = await client.post(f"/api/sessions/{session}/runs", headers=ALICE,
                                               json={"input": "stay queued", "request_key": f"telemetry-{index}"})
                    assert queued.status_code == 202, queued.text

                store = services.store()
                report_ref = store.write_eval_report(wid, {
                    "spec_version": 1, "totals": {"passed": 1, "of": 1}, "still_failing": [],
                })
                folder = store._find(wid)
                report_path = folder / "eval" / "reports" / f"{report_ref}.json"
                report = json.loads(report_path.read_text(encoding="utf-8"))
                del report["report_event"]  # crash after durable event, before projection repair
                report_path.write_text(json.dumps(report), encoding="utf-8")
                # This orphan must not count as a completed eval report.
                (report_path.parent / "v1-1234567890123456789-12345678.json").write_text("{}", encoding="utf-8")
                transcript = Path(store.brain_transcript_path(wid))
                transcript.parent.mkdir()
                transcript.write_text("not a kernel transcript", encoding="utf-8")
                (services.root / ".platform" / "usage.sqlite3").write_bytes(b"not a legacy ledger")

                files_before = {str(p.relative_to(services.root)): p.read_bytes()
                                for p in services.root.rglob("*") if p.is_file() and p.name != ".writer.lock"}
                rows_before = await kernel_records(api)
                response = await client.get(f"/api/workspaces/{wid}/telemetry", headers=ALICE)
                assert response.status_code == 200, response.text
                assert response.json()["usage"] is None
                assert response.json()["usage_total"] is None
                assert response.json()["availability"]["reason"] == "trusted_workspace_run_binding_unavailable"
                assert response.json()["eval_reports"] == 1
                assert len(transport.requests) == 1
                assert await kernel_records(api) == rows_before
                files_after = {str(p.relative_to(services.root)): p.read_bytes()
                               for p in services.root.rglob("*") if p.is_file() and p.name != ".writer.lock"}
                assert files_after == files_before, "telemetry GET must not repair or change retained records"

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_kernel_telemetry_auth_and_workspace_owner_precede_retained_reads(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("t")
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            async with telemetry_client(api, root) as (client, services):
                wid = (await client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
                url = f"/api/workspaces/{wid}/telemetry"
                denied = await client.get(url)
                assert denied.status_code == 401, denied.text
                assert denied.headers["www-authenticate"] == "Bearer"
                assert (await client.get(url, headers=ALICE)).status_code == 200
                # If an unauthorized read reaches the retained store, parsing
                # this hostile evidence raises instead of producing a refusal.
                store = services.store()
                folder = store._find(wid)
                (folder / "feedback" / "items.jsonl").parent.mkdir()
                (folder / "feedback" / "items.jsonl").write_text("private corrupt evidence", encoding="utf-8")
                before = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
                for headers, suffix, expected in (
                    ({}, "", 401),
                    ({"Authorization": "Bearer unknown-test-value"}, "", 401),
                    (ALICE, "?access_token=test-query-value", 401),
                    (BOB, "", 404), (CAROL, "", 404), (OPS, "", 404),
                ):
                    refused = await client.get(url + suffix, headers=headers)
                    assert refused.status_code == expected, refused.text
                    assert "private corrupt evidence" not in refused.text
                assert (await client.get("/api/workspaces/ws_000000000000/telemetry", headers=ALICE)).status_code == 404
                unbound = store.create("unbound-owner")
                assert (await client.get(f"/api/workspaces/{unbound}/telemetry", headers=ALICE)).status_code == 404
                assert before == {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
        # A different real host client with the same tenant and subject must
        # still fail the persisted workspace client binding.
        async with serving(settings_for(api_db, tmp_path, root), root) as foreign_api:
            async with telemetry_client(foreign_api, root) as (client, _):
                refused = await client.get(url, headers=ALICE)
                assert refused.status_code == 404, refused.text

    on_the_host(root, scenario())
