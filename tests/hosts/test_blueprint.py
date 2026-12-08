"""05.26: authenticated blueprint facts, never prose or legacy gate authority."""
import hashlib
import json

import pytest
from sqlalchemy import select
from test_api import ALICE, BOB, CAROL, OPS, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.buildspec_schema import load_archetype
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]


def test_t0526_purpose_verification_requires_exact_crlf_utf8_confirmation(api_db, tmp_path):
    root = api_client(tmp_path)
    content = 'Help customers choose café supplies.\r\nKeep their own words.  '
    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
            store = ProductServices(root / 'workspaces').store()
            store.write_file(wid, 'needs/user-needs.md', content, authority='brain')
            path = store._proposal_path(wid, 'needs/user-needs.md')
            assert path.read_bytes() == content.encode('utf-8'), 'supported writes preserve CRLF and trailing spaces'
            assert store.read_file(wid, 'needs/user-needs.md') != content, 'text reads normalize supported CRLF'
            async def purpose():
                response = await api.client.get(f'/api/workspaces/{wid}/blueprint', headers=ALICE)
                assert response.status_code == 200, response.text
                return next(tile['state'] for tile in response.json()['tiles'] if tile['key'] == 'purpose')
            def confirm(raw, key):
                kept = store.record_user_confirmation(wid, subject='needs',
                    subject_ref='sha256:' + hashlib.sha256(raw).hexdigest(), decision='confirm', request_id=key)
                store.remember_result(wid, key, kept)
            confirm(content.encode('utf-8'), 'exact-crlf')
            assert await purpose() == 'verified', 'a genuine exact-byte CRLF confirmation must verify'
            confirm(content.replace('\r\n', '\n').encode('utf-8'), 'normalized-crlf')
            assert await purpose() == 'drafted', 'normalized bytes cannot confirm a different stored statement'
            confirm(content.encode('utf-8'), 'exact-crlf-restored')
            assert await purpose() == 'verified'
    on_the_host(root, scenario())


def test_t0526_blueprint_is_owned_read_only_and_rebuilt_from_current_checks(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('bp')
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
            url = f'/api/workspaces/{wid}/blueprint'
            assert (await api.client.get(url)).status_code == 401
            for who in (BOB, CAROL, OPS):
                response = await api.client.get(url, headers=who)
                assert response.status_code == 404 and response.json() == {'detail': 'unknown workspace'}
            response = await api.client.get(url, headers=ALICE)
            assert response.status_code == 200, 'owned blueprint read must exist'
            empty = response.json()
            assert [tile['key'] for tile in empty['tiles']] == ['purpose', 'knowledge', 'connections', 'actions', 'guardrails', 'model']
            assert all(tile['state'] == 'not_started' for tile in empty['tiles'])
            content = json.dumps(load_archetype('browser'))
            await api.client.put(f'/api/workspaces/{wid}/files/design/proposed-spec.json',
                headers=ALICE, json={'content': content})
            products = ProductServices(root / 'workspaces')
            store = products.store()
            # Legacy flags and text cannot certify purpose, Test or Live.
            store.write_file(wid, 'needs/user-needs.md', 'Answer privately.', authority='brain')
            store.record_event(wid, 'sandbox_tests_passed', {})
            store.record_user_confirmation(wid, subject='needs', subject_ref='sha256:wrong-content',
                decision='confirm', request_id='wrong-needs')
            store.record_user_confirmation(wid, subject='eval-report', subject_ref='legacy-report',
                decision='confirm', request_id='legacy-eval')
            assert store.status(wid)['gates']['needs_confirmed']['state'] == 'passed'
            assert store.status(wid)['gates']['eval_accepted']['state'] == 'passed'
            before = {str(path.relative_to(root)): path.read_bytes() for path in (root / 'workspaces').rglob('*') if path.is_file()}
            async with api.host.engine.connect() as connection:
                runs_before = (await connection.execute(select(tables.runs.c.run_id))).all()
            checked = await api.client.get(url, headers=ALICE)
            assert checked.status_code == 200, checked.text
            data = checked.json()
            assert data['source_hash'] == 'sha256:' + hashlib.sha256(content.encode()).hexdigest()
            tiles = {tile['key']: tile for tile in data['tiles']}
            assert tiles['purpose']['state'] == 'drafted'
            assert all(tiles[name]['state'] == 'verified' for name in ('actions', 'guardrails', 'model'))
            assert all(tiles[name]['state'] != 'verified' for name in ('knowledge', 'connections'))
            assert data['ready_count'] == 3
            assert data['steps'][-2:] == [
                {'key': 'test', 'state': 'unavailable', 'summary': 'A current passing agent test report is not available.'},
                {'key': 'live', 'state': 'unavailable', 'summary': 'Not live yet.'}]
            assert (await api.client.get(url, headers=ALICE)).json() == data
            after = {str(path.relative_to(root)): path.read_bytes() for path in (root / 'workspaces').rglob('*') if path.is_file()}
            assert after == before, 'blueprint GET cannot write workspace truth'
            async with api.host.engine.connect() as connection:
                assert (await connection.execute(select(tables.runs.c.run_id))).all() == runs_before
            needs_ref = 'sha256:' + hashlib.sha256(b'Answer privately.').hexdigest()
            confirmed = store.record_user_confirmation(wid, subject='needs', subject_ref=needs_ref,
                decision='confirm', request_id='exact-needs')
            assert (await api.client.get(url, headers=ALICE)).json()['tiles'][0]['state'] == 'drafted', 'pending human request is not complete proof'
            store.remember_result(wid, 'exact-needs', confirmed)
            assert (await api.client.get(url, headers=ALICE)).json()['tiles'][0]['state'] == 'verified'
            store.record_user_confirmation(wid, subject='needs', subject_ref=needs_ref,
                decision='reject', request_id='rejected-needs')
            assert (await api.client.get(url, headers=ALICE)).json()['tiles'][0]['state'] == 'drafted', 'later rejection invalidates older confirmation'
            changed = json.loads(content)
            changed['toggles']['invented_capability'] = True
            await api.client.put(f'/api/workspaces/{wid}/files/design/proposed-spec.json', headers=ALICE,
                json={'content': json.dumps(changed)})
            stale = (await api.client.get(url, headers=ALICE)).json()
            assert stale['fingerprint'] != data['fingerprint']
            assert all(tile['state'] != 'verified' for tile in stale['tiles'])
            assert stale['spec_hash'] is None

    on_the_host(root, scenario())
