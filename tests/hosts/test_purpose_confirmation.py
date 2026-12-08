"""T05.37e / real human purpose proof, exact bytes, inert confirmation."""
import hashlib
import json

import pytest
from test_api import ALICE, BOB, CAROL, OPS, TABLE, api_client, api_db, no_network, on_the_host, serving, token_entry, with_tokens
from wiring_harness import settings_for

from agentogami.hosts.product import ProductServices
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.census.models import CensusTransport


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


def purpose_ref(text):
    return 'sha256:' + hashlib.sha256(text.encode('utf-8')).hexdigest()


def seed_needs(store, wid, text):
    store.write_file(wid, 'needs/user-needs.md', text, authority='brain')
    # Deliberately seed exact bytes: legacy text writes translate newlines on
    # Windows, while this interface must attest the persisted document bytes.
    with store.writer(wid):
        store._proposal_path(wid, 'needs/user-needs.md').write_bytes(text.encode('utf-8'))


async def purpose_workspace(api, root):
    from agentogami.hosts.auth import authenticator_for
    from starlette.requests import Request
    actor = (await authenticator_for(api.kernel)).authenticate(Request({
        'type': 'http', 'headers': [(b'authorization', ALICE['Authorization'].encode())], 'query_string': b''}))
    products = ProductServices(root / 'workspaces')
    wid = products.create(actor)
    store = products.owned(actor, wid)
    return products, store, wid, actor


@pytest.mark.postgres
def test_purpose_confirmed_once_by_client_never_by_model(api_db, tmp_path):
    root = api_client(tmp_path)
    model = CensusTransport('anthropic', [])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model) as api:
            _, store, wid, _ = await purpose_workspace(api, root)
            path = f'/api/workspaces/{wid}/purpose'
            text = 'Help customers choose café supplies.\r\nKeep their own words.  '
            seed_needs(store, wid, text)
            before = store.status(wid)
            read = await api.client.get(path, headers=ALICE)
            assert read.status_code == 200, read.text
            assert read.json() == {'workspace_id': wid, 'understanding': text,
                'subject_ref': purpose_ref(text), 'confirmed': False, 'event_id': None}
            assert store.confirmed_ref(wid, 'needs') is None  # GET cannot produce proof.
            body = {'subject_ref': purpose_ref(text), 'request_id': 'purpose-first'}
            forged = await api.client.post(path, headers=ALICE, json={**body, 'user_confirmed': True})
            assert forged.status_code == 422
            for foreign in (BOB, CAROL):
                assert (await api.client.post(path, headers=foreign, json=body)).status_code == 404
            confirmed = await api.client.post(path, headers=ALICE, json=body)
            assert confirmed.status_code == 200, confirmed.text
            result = confirmed.json()
            assert result['confirmed'] is True and result['subject_ref'] == purpose_ref(text)
            ledger = store.recall_result(wid, 'purpose-first')
            assert ledger['_pending'] is False and ledger['event_id'] == result['event_id']
            assert store.confirmed_ref(wid, 'needs') == purpose_ref(text)
            assert (await api.client.post(path, headers=ALICE, json=body)).json() == result
            repeated = await api.client.post(path, headers=ALICE, json={**body, 'request_id': 'purpose-second-click'})
            assert repeated.json()['event_id'] == result['event_id']
            events = [e for e in store._events(wid) if e['type'] == 'user_confirmed']
            assert len(events) == 1
            assert (await api.client.get(path, headers=ALICE)).json()['confirmed'] is True
            after = store.status(wid)
            assert {k: v for k, v in before.items() if k not in {'gates', 'updated_at'}} == {
                k: v for k, v in after.items() if k not in {'gates', 'updated_at'}}
            assert set(after['gates']) - set(before['gates']) == {'needs_confirmed'}
            changed = text + '\nOnly advise staff.'
            seed_needs(store, wid, changed)
            assert (await api.client.get(path, headers=ALICE)).json()['confirmed'] is False
            assert (await api.client.post(path, headers=ALICE, json=body)).status_code == 409
            reused = await api.client.post(path, headers=ALICE,
                json={'subject_ref': purpose_ref(changed), 'request_id': 'purpose-first'})
            assert reused.status_code == 409
            fresh = await api.client.post(path, headers=ALICE,
                json={'subject_ref': purpose_ref(changed), 'request_id': 'purpose-changed'})
            assert fresh.status_code == 200 and fresh.json()['event_id'] != result['event_id']
            assert len(model.requests) == 0

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('fault', ['event', 'pending', 'completed'])
def test_t0537_purpose_lost_ack_recovers_exact_completed_ledger(api_db, tmp_path, monkeypatch, fault):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, _ = await purpose_workspace(api, root)
            text = 'Answer staff questions using their own uploaded notes.'
            seed_needs(store, wid, text)
            path = f'/api/workspaces/{wid}/purpose'
            body = {'subject_ref': purpose_ref(text), 'request_id': 'lost-purpose-answer'}
            method = {'event': 'record_event', 'pending': 'record_user_confirmation', 'completed': 'remember_result'}[fault]
            original = getattr(WorkspaceStore, method)
            fired = []
            def lose(self, *args, **kwargs):
                result = original(self, *args, **kwargs)
                if not fired:
                    fired.append(True)
                    raise OSError('simulated lost acknowledgement')
                return result
            with monkeypatch.context() as patch:
                patch.setattr(WorkspaceStore, method, lose)
                failed = await api.client.post(path, headers=ALICE, json=body)
            assert failed.status_code == 503, failed.text
            assert fired
            file = store._find(wid) / 'confirmations.json'
            ledger_before = file.read_bytes() if file.exists() else None
            read = await api.client.get(path, headers=ALICE)
            assert read.status_code == 200
            assert read.json()['confirmed'] is (fault == 'completed')
            assert (file.read_bytes() if file.exists() else None) == ledger_before  # GET does no repair.
            retried = await api.client.post(path, headers=ALICE, json=body)
            assert retried.status_code == 200, retried.text
            event_id = retried.json()['event_id']
            assert store.recall_result(wid, body['request_id'])['_pending'] is False
            assert len([e for e in store._events(wid) if e.get('subject') == 'needs']) == 1
            # New store/app instance reads persisted truth after a host reload.
            from agentogami.hosts.api import create_app
            from agentogami.hosts.auth import authenticator_for
            import httpx
            app = create_app(api.kernel, await authenticator_for(api.kernel), products=ProductServices(root / 'workspaces'))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://purpose.test') as fresh:
                assert (await fresh.get(path, headers=ALICE)).json()['event_id'] == event_id
                assert (await fresh.post(path, headers=ALICE, json=body)).json() == retried.json()

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0537_purpose_refuses_service_operator_malformed_and_missing_needs(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, _ = await purpose_workspace(api, root)
            path = f'/api/workspaces/{wid}/purpose'
            # No understanding yet: the card has nothing to ask, and a confirmation has nothing to bind.
            assert (await api.client.get(path, headers=ALICE)).json() == {'workspace_id': wid,
                'understanding': None, 'subject_ref': None, 'confirmed': False, 'event_id': None}
            text = 'Answer staff questions.'
            blank = {'subject_ref': purpose_ref(text), 'request_id': 'no-needs'}
            assert (await api.client.post(path, headers=ALICE, json=blank)).status_code == 409
            seed_needs(store, wid, text)
            good = {'subject_ref': purpose_ref(text), 'request_id': 'refused'}
            for bad in ({**good, 'subject_ref': 'sha256:' + 'A' * 64}, {**good, 'subject_ref': purpose_ref(text)[7:]},
                        {**good, 'request_id': ''}, {**good, 'request_id': 'x' * 201}, {'request_id': 'refused'},
                        {**good, 'decision': 'reject'}):
                assert (await api.client.post(path, headers=ALICE, json=bad)).status_code == 422, bad
            # Another account's operator, the same-id operator of another account and no credential all fail.
            for who, status in ((OPS, 404), (CAROL, 404), ({}, 401)):
                assert (await api.client.get(path, headers=who)).status_code == status
                assert (await api.client.post(path, headers=who, json=good)).status_code == status
            # The owner's identity downgraded to a service principal is not a human answer.
            with_tokens(root, token_entry('alice', 't1', 'u1', kind='service'), *TABLE[1:])
        async with serving(settings_for(api_db, tmp_path, root), root) as restarted:
            for method, kwargs in (('get', {}), ('post', {'json': good})):
                response = await getattr(restarted.client, method)(path, headers=ALICE, **kwargs)
                assert response.status_code in {403, 404}, response.text
            assert store.confirmed_ref(wid, 'needs') is None
            assert [e for e in store._events(wid) if e.get('subject') == 'needs'] == []

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('fault', ['authority', 'changed'])
def test_t0537_purpose_rechecks_after_waiting_for_the_binding_guard(api_db, tmp_path, monkeypatch, fault):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, _ = await purpose_workspace(api, root)
            path = f'/api/workspaces/{wid}/purpose'
            text = 'Answer staff questions.'
            seed_needs(store, wid, text)
            from agentogami.hosts import purpose_confirmation as module
            original = module.PurposeConfirmation.human
            calls = []
            async def human(self, actor, workspace):
                calls.append(workspace)
                if len(calls) == 3:  # the check inside the guard, after every wait
                    if fault == 'changed':
                        seed_needs(store, wid, text + ' Changed while waiting.')
                    else:
                        from agentogami.hosts.auth import Authenticator
                        async def revoked(*args):
                            return None
                        monkeypatch.setattr(Authenticator, 'current', revoked)
                return await original(self, actor, workspace)
            monkeypatch.setattr(module.PurposeConfirmation, 'human', human)
            response = await api.client.post(path, headers=ALICE,
                json={'subject_ref': purpose_ref(text), 'request_id': 'late-answer'})
            assert len(calls) >= 3
            assert response.status_code in ({403} if fault == 'authority' else {409}), response.text
            assert store.confirmed_ref(wid, 'needs') is None
            assert [e for e in store._events(wid) if e.get('subject') == 'needs'] == []
            assert store.recall_result(wid, 'late-answer') is None
            assert store.status(wid)['spec_current'] is None

    on_the_host(root, scenario())
