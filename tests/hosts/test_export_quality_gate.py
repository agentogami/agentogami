"""The client's ZIP export follows Go live: a version is exported once the client's Go live of it was recorded.

(round A defect: the export was a second way to take an agent into use with no check) made the export ask the designer's own
gate (`DesignerFlow.export_gate`). (owner, 2026-11-27): the final test is a report, never a condition, so the gate the export
follows is the client's Go live click alone: before it the export is refused by name and the refusal is recorded on the workspace
ledger, whatever the test found (passed or not); after it the export goes through, also for a version whose test failed, and its
manifest carries the stored report as a report. Nothing a model or a tool can write opens it. Postgres, offline (the rig).
"""
import httpx
import pytest
from fastapi import FastAPI

from agentogami.hosts.brain_designer import EXPORT_BEFORE_GO_LIVE, DesignerFlow, designer_router
from agentogami.hosts.client_export import ClientExport
from agentogami.hosts.client_export_routes import client_export_router
from agentogami.hosts.spec_approval import record_spec_decision
from brain.ext.workspace import WorkspaceError
from tests.capabilities.test_quality_report_rollup import V1, evaluate
from tests.hosts.test_brain_designer_review import Facts
from tests.hosts.test_d650_client_request_gate_host import UC22, pins_of, stored_case
from tests.hosts.test_quality_named_risk import committed, host, owned  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres

ALICE = {'Authorization': 'Bearer alice'}
BODY = {'client': 'agent', 'audience': 'customer', 'channels': ['authenticated_api']}


class Auth:
    def __init__(self, alice):
        from tests.hosts.test_quality_named_risk import Authority
        self.alice, self.inner = alice, Authority(alice)

    def authenticate(self, request, allow_query_token=False):
        from agentogami.hosts.auth import Unauthorized
        if request.headers.get('authorization') != 'Bearer alice':
            raise Unauthorized('no token')
        return self.alice

    async def current(self, client, tenant, subject):
        return await self.inner.current(client, tenant, subject)


def app_of(engine, products, alice):
    evaluation = host(engine, products, alice)
    evaluation.authority = Auth(alice)
    flow = DesignerFlow(evaluation, units=evaluation.units, facts=Facts())
    app = FastAPI()
    app.include_router(designer_router(flow, evaluation.authority))
    app.include_router(client_export_router(None, products, evaluation.authority, gate=flow.export_gate))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')


@pytest.fixture
def exported(monkeypatch):
    """What reached the packager (the real one is covered by test_client_export; this rig has no kernel to package with)."""
    calls = []

    async def export(self, principal, wid, **kwargs):
        calls.append(kwargs)
        return b'PK-zip'
    monkeypatch.setattr(ClientExport, 'export', export)
    return calls


def refusals(store, wid):
    return [event['payload'] for event in store._events(wid) if event.get('type') == 'export_refused']


def _deliver(client, wid):
    return client.post(f'/api/workspaces/{wid}/designer/deliver', headers=ALICE,
                       json={'spec_hash': V1.spec_hash, 'request_id': 'go-live'})


def test_a_version_not_taken_live_is_not_exported_whatever_its_test_found_and_the_refusal_is_recorded(state_db, owned,
                                                                                                       monkeypatch, exported):
    """The attack closed stays closed: before the client's Go live click, never tested, failing and passing alike."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')   # The build approval

    async def scenario(engine):
        async with app_of(engine, products, alice) as client:
            untested = await client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert untested.status_code == 409 and 'press Go live' in untested.json()['detail'], untested.text
            await evaluate(engine, pins_of(wid), V1, UC22)
            await stored_case(engine, wid)
            failing = await client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert failing.status_code == 409, failing.text
            await evaluate(engine, pins_of(wid), V1)
            passing = await client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert passing.status_code == 409, 'a passing test does not take the version live either'
        assert exported == []
        recorded = refusals(store, wid)
        assert [item['spec_hash'] for item in recorded] == [V1.spec_hash] * 3
        assert all(item['reasons'] == [EXPORT_BEFORE_GO_LIVE] for item in recorded)
    state_db.run(scenario)


def test_a_model_or_tool_cannot_open_the_export(state_db, owned, monkeypatch, exported):
    """Every writer a model or a tool reaches: a generic ledger event (a forged confirmation of the Go live click or of a risk is
    refused outright; any other type sets nothing), a workspace file the brain writes, and a flag in the request body."""
    from agentogami.hosts.spec_approval import DELIVER_SUBJECT
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        for forged in ({'subject': 'quality-risk', 'gates': ['client_requests']}, {'subject_ref': 'x', 'request_id': 'forged'}):
            with pytest.raises(WorkspaceError):
                store.record_event(wid, 'user_confirmed', forged, subject=DELIVER_SUBJECT)
        store.record_event(wid, 'export_allowed', {'spec_hash': V1.spec_hash, 'eligible': True})
        store.record_event(wid, 'go_live_clicked', {'spec_hash': V1.spec_hash})
        store.write_file(wid, 'design/self-test-report.json', '{"eligible": true, "delivered": true}', authority='brain')
        async with app_of(engine, products, alice) as client:
            flagged = await client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json={**BODY, 'delivered': True})
            assert flagged.status_code == 422, flagged.text
            refused = await client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert refused.status_code == 409, refused.text
        assert exported == []
    state_db.run(scenario)


def test_after_the_clients_go_live_a_version_whose_test_failed_is_exported_and_the_manifest_carries_the_report(
        state_db, owned, monkeypatch, exported):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        _, first, _ = await evaluate(engine, pins_of(wid), V1, UC22)
        await stored_case(engine, wid)
        async with app_of(engine, products, alice) as client:
            live = await _deliver(client, wid)
            assert live.status_code == 200, live.text
            card = live.json()['gates']
            response = await client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert response.status_code == 200 and response.content == b'PK-zip', response.text
        [call] = exported
        assert call['expected'] == V1, 'the export packages the build the gate read, or refuses (B3-08)'
        assert call['quality'] == {'evaluation_id': first.evaluation_id, 'report_sha256': card['report_sha256'],
                                   'eligible': False, 'accepted_risks': [], 'delivered': True}
        assert refusals(store, wid) == []
    state_db.run(scenario)
