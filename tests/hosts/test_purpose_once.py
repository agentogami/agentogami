"""The purpose is confirmed once. The confirmation is keyed to the purpose statement only (what the agent is
for and who it serves: the first need, S1), never to the whole needs file, so new or changed needs never ask again and a real
change of the purpose does."""
import hashlib
import json

import pytest
from test_api import ALICE, api_client, api_db, on_the_host, serving
from test_purpose_confirmation import purpose_workspace, seed_needs
from wiring_harness import settings_for

from brain import records
from brain.designer_destination import needs_reference, purpose_reference


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


def ref(text):
    return 'sha256:' + hashlib.sha256(text.encode('utf-8')).hexdigest()


def reseed(store, wid, text):
    """The governed brain writer replaces and removes needs; write the bytes the way it does."""
    with store.writer(wid):
        store._proposal_path(wid, 'needs/user-needs.md').write_bytes(text.encode('utf-8'))


PURPOSE = 'Answer shoppers\' questions about Acme\'s delivery times.'


def test_purpose_of_is_the_first_statement_only_and_legacy_text_is_whole():
    needs = f'- [S1] {PURPOSE}\n- [S2] Answer briefly\n'
    assert records.purpose_of(needs.encode()) == (PURPOSE, ref(PURPOSE))
    more = needs + '- [S3] Ask before refunds\n'
    changed_other = needs.replace('Answer briefly', 'Answer in detail')
    assert records.purpose_of(more.encode()) == records.purpose_of(changed_other.encode()) == (PURPOSE, ref(PURPOSE))
    assert records.purpose_of(needs.replace('delivery', 'refund').encode())[1] != ref(PURPOSE)
    legacy = 'Help customers choose café supplies.\r\nKeep their own words.  '        # no S ids: exact bytes, as before
    assert records.purpose_of(legacy.encode()) == (legacy, ref(legacy))
    assert records.purpose_of(b'  \n') == (None, None)


def test_designer_purpose_reference_ignores_other_needs(tmp_path):
    from brain.ext.workspace import WorkspaceStore
    store = WorkspaceStore(tmp_path)
    wid = store.create('t1')
    store.write_file(wid, 'needs/user-needs.md', f'- [S1] {PURPOSE}\n', 'brain')
    first = purpose_reference(store, wid)
    store.write_file(wid, 'needs/user-needs.md', f'- [S1] {PURPOSE}\n- [S2] Answer briefly\n', 'brain')
    assert purpose_reference(store, wid) == first == ref(PURPOSE)
    assert needs_reference(store, wid)[0] != first        # the blocked-cycle reference still follows every recorded word


@pytest.mark.postgres
def test_purpose_stays_confirmed_after_record_needs_and_asks_again_after_a_purpose_change(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, _ = await purpose_workspace(api, root)
            path = f'/api/workspaces/{wid}/purpose'
            seed_needs(store, wid, f'- [S1] {PURPOSE}\n')
            read = (await api.client.get(path, headers=ALICE)).json()
            assert read['understanding'] == PURPOSE and read['subject_ref'] == ref(PURPOSE)
            first = await api.client.post(path, headers=ALICE, json={'subject_ref': ref(PURPOSE), 'request_id': 'once'})
            assert first.status_code == 200 and first.json()['confirmed'] is True
            # new need, changed need, removed need: still confirmed, no second question
            reseed(store, wid, f'- [S1] {PURPOSE}\n- [S2] Answer briefly\n')
            assert (await api.client.get(path, headers=ALICE)).json()['confirmed'] is True
            reseed(store, wid, f'- [S1] {PURPOSE}\n- [S2] Answer in detail (was: briefly)\n- [S3] Ask before refunds\n')
            assert (await api.client.get(path, headers=ALICE)).json()['confirmed'] is True
            reseed(store, wid, f'- [S1] {PURPOSE}\n')
            assert (await api.client.get(path, headers=ALICE)).json()['confirmed'] is True
            # a real change of the purpose asks once more
            reseed(store, wid, '- [S1] Answer staff questions about payroll.\n- [S2] Answer briefly\n')
            changed = (await api.client.get(path, headers=ALICE)).json()
            assert changed['confirmed'] is False and changed['understanding'] == 'Answer staff questions about payroll.'
            assert len([e for e in store._events(wid) if e['type'] == 'user_confirmed']) == 1

    on_the_host(root, scenario())
