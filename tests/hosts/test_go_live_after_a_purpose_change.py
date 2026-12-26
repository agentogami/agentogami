"""A build whose card showed the changed purpose, and which the owner approved, can go live.

An owner added documents, so the Brain wrote the agent's purpose again and changed the instructions with an edit. The build was approved on
its card, and Go live stayed closed with "The purpose changed after this design was made", for that build and for every later one: the
design keeps the purpose of the last time its instructions were written whole, and an edit does not move it. The approved card showed
the new purpose, so its approval is the owner's confirmation that this design is for it. Nothing else is: a purpose changed after the
approval, a design changed after the build, and a build another person approved leave the design out of date.

No live model: the Brain and the agent under test are scripted. Postgres tests need the test database.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_after_a_return_the_pages_agree import _after_a_return
from test_autopilot_window import _no_deployment_judge  # noqa: F401
from test_brain_mounting_union import _serve
from test_promised_self_test import _changed
from test_self_test_after_a_rebuild import _agent
from tests.capabilities.test_quality_sets import CASE
from tests.hosts.test_brain_connection_services import on_the_host
from tests.hosts.test_brain_designer_tools_native import WORDS, say
from tests.hosts.test_typed_rollback import FIRST, _go_live, _owner_of, _replies, _return_to, _review, _rig, _serving
from agentogami.contracts import SpecRef
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
NEW = 'Answer the café visitors from the three documents.'
NEWER = 'Answer only the staff.'
MOVED = 'The purpose changed after this design was made'


def _purpose(text):
    return ToolCall('record_needs', {'action': 'replace', 'id': 'S1', 'statements': text})


def _edit(old, new):
    return ToolCall('propose_agent_ops', {'ops': [{'op': 'edit_purpose', 'old': old, 'new': new, 'evidence': say(),
                                                   'why': 'The owner added documents.'}]})


FROM_THE_DOCUMENTS = _edit('cafe guide', 'three documents')
# what the Brain did in the turn of the change, by the order an owner's words can lead to
TURNS = {'purpose-then-edit': [_purpose(NEW), FROM_THE_DOCUMENTS], 'edit-then-purpose': [FROM_THE_DOCUMENTS, _purpose(NEW)],
         'only-the-purpose': [_purpose(NEW)]}


def _script(*changes, returned=False):
    """The Brain's answers: the first build (and, with `returned`, a second one), then the change of the purpose and its build."""
    def replies(build):
        base = _replies(build)[:-1]
        return [*(base if returned else base[:5]), *changes, Text('Changed.'), build, Text('Built again.'), Text('Noted.'), Text('Noted.')]
    return replies


def _why(card, phase):
    [found] = [(item['status'], item['reasons']) for item in card['phases'] if item['phase'] == phase]
    return found


async def _json(api, path):
    found = await api.get(path, headers=_headers())
    assert found.status_code == 200, found.text
    return found.json()


async def _changed_and_built(api, kernel, wid, returned=False):
    """The owner's conversation up to the approved build of the new purpose. Returns (what its card said it changes, turn, approve)."""
    turn, approve = _owner_of(api, kernel, wid)
    await turn('design-1', f'{WORDS}. Please design it.')
    await turn('build-1', 'Build it')
    await approve()
    if returned:
        await turn('design-2', 'Please also mention the weekend hours, and build it again.')
        await turn('build-2', 'Build it')
        await approve()
        for number, to in enumerate((1, 2, 1)):
            await _return_to(api, wid, to, f'return-{number}')
    await turn('change', 'Please answer from the three documents.')
    await turn('build-3', 'Build it')
    [card] = await _json(api, '/api/approvals')
    await approve()
    return card, turn, approve


@pytest.mark.parametrize('returned', [False, True], ids=['never-returned', 'after-returns'])
@pytest.mark.parametrize('order', TURNS)
def test_a_build_approved_on_its_card_for_the_changed_purpose_can_go_live(brain_api_db, brain_client, tmp_path, order, returned):
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, _script(*TURNS[order], returned=returned))

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await _changed_and_built(api, kernel, wid, returned)
            card = await _review(api, wid)
            assert (_why(card, 'design'), card['deliver']['available']) == (('passed', []), True)
            put_live = await _go_live(api, wid, 'the-new-purpose')
            assert put_live.status_code == 200, put_live.text
    on_the_host(brain_client, scenario())


@pytest.mark.parametrize('returned', [False, True], ids=['never-returned', 'after-returns'])
def test_the_card_says_what_the_purpose_was_and_the_files_page_that_the_approval_confirmed_it(brain_api_db, brain_client, tmp_path, returned):
    """After a return the card read "What it is for: from none", and the Files page said of the purpose on the approved card that the client
    has yet to confirm it."""
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path,
                                                        _script(*TURNS['purpose-then-edit'], returned=returned))

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            card, turn, _ = await _changed_and_built(api, kernel, wid, returned)
            [purpose] = [item for item in json.loads(card['description'])['card']['changes'] if item['field'] == 'purpose']
            assert (purpose['from'], purpose['to']) == (WORDS, NEW)
            platform = (await _json(api, f'/api/workspaces/{wid}/project'))['platform']
            assert platform['purpose'] == NEW and platform['purpose_confirmed_at'] is not None
            # the Brain is told the same, so it asks for no confirmation that was given
            await turn('is-it-ready', 'Is it ready?')
            told = model.requests[-1].body.decode()
            for now, before in (('Purpose confirmed by the client.', 'design made for an earlier purpose'),
                                ('confirmed by the client 20', 'not yet confirmed by the client')):
                assert told.rfind(now) > told.rfind(before), f'the newest facts still say: {before}'
    on_the_host(brain_client, scenario())


def _by_somebody_else(store, wid, ref):
    """The ledger as another person's approval of that very build leaves it."""
    from agentogami.hosts.spec_approval import spec_subject_ref
    [said] = [event for event in store._events(wid) if (event.get('payload') or {}).get('subject_ref') == spec_subject_ref(ref)]
    key = said['payload']['request_id']
    kept = store.recall_result(wid, key)
    owner = {**kept['_spec']['owner'], 'subject_id': 'somebody-else'}
    store.remember_result(wid, key, {**kept, '_spec': {**kept['_spec'], 'owner': owner}})


ATTACKS = {   # what the Brain does after the approved build
    'purpose_changed_since': [_purpose(NEWER)],
    'design_and_purpose_changed_since': [_edit('three documents', 'price list'), _purpose(NEWER)],
    'design_changed_since': [_edit('three documents', 'price list')],
}


@pytest.mark.parametrize('attack', [*ATTACKS, 'refused_since', 'another_owner'])
def test_attack_only_the_approval_of_that_very_purpose_and_design_counts(brain_api_db, brain_client, tmp_path, attack):
    """The Brain cannot confirm a purpose: what it writes after the owner's approval was on no card. Nor does a refusal said since, or
    another person's build, stand for the owner's word."""
    from agentogami.hosts.spec_approval import record_spec_decision
    after = ATTACKS.get(attack, [])
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path,
                                                        lambda build: [*_script(*TURNS['purpose-then-edit'])(build)[:-2], *after, Text('Noted.')])
    who = _who(settings.client_id)

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            _, turn, _ = await _changed_and_built(api, kernel, wid)
            assert _why(await _review(api, wid), 'design')[0] == 'passed'
            if after:
                await turn('since', 'One more thing.')
            else:
                store = products.store()
                ref = SpecRef.model_validate(store.status(wid)['spec_ref'])
                if attack == 'refused_since':
                    record_spec_decision(store, wid, who, ref, decision='reject', request_id='no')
                else:
                    _by_somebody_else(store, wid, ref)
            card = await _review(api, wid)
            assert card['deliver']['available'] is False
            if attack == 'design_changed_since':   # for the purpose the owner approved, but not built
                assert _why(card, 'build') == ('out_of_date', ['The design changed after it was built'])
            else:
                assert _why(card, 'design') == ('out_of_date', [MOVED])
            if after:
                refused = await _go_live(api, wid, 'too-early')
                assert refused.status_code == 409, refused.text
    on_the_host(brain_client, scenario())


def test_the_files_page_reads_the_self_test_of_a_version_returned_to(brain_api_db, brain_client, tmp_path):
    """Its header said "none of the current build yet" above a timeline that shows that version's test."""
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built again.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            first, _ = await _after_a_return(api, kernel, products, wid)
            platform = (await _json(api, f'/api/workspaces/{wid}/project'))['platform']
            assert platform['build'] == 1 and (platform['self_test'] or '').endswith(f'(build v1, {first.evaluation_id})')
    run_async(scenario())
