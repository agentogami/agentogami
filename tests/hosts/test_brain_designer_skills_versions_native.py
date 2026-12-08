"""Item K review round 1 (S2-1, S2-2) through the real brain host: skills across versions, and a design that names a skill
that is not the workspace's own.

S2-1: build v1 with a skill (pin A), edit the skill in the draft (pin B): v1's export still carries A, and after building v2 and
returning to v1 the rollback works and its export carries A too. S2-2: a design file edited by hand to name one of the brain's
own skills is refused when the build is prepared; no card is offered and nothing is built.
"""
import io
import json
import zipfile

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401

from brain import designer_ops as ops
from agentogami.hosts.client_export import ClientExport
from agentogami.kernel.compose.skill_pins import skill_tree_pin
from agentogami.testing.census.models import Text, ToolCall
from tests.hosts.test_brain_designer_tools_native import WORDS, say
from tests.hosts.test_typed_rollback import _rig, _serving

pytestmark = pytest.mark.postgres
PURPOSE = 'You are the refund desk agent for the cafe.'


def skill(days):
    return {'SKILL.md': '---\nname: refund-playbook\ndescription: Use when a customer asks for a refund.\n---\n'
                        'Follow references/policy.md.\n',
            'references/policy.md': f'REFUND_WITHIN_{days}_DAYS\n'}


def add(days):
    return {'op': 'add_skill', 'name': 'refund-playbook', 'files': skill(days), 'evidence': say()}


FIRST = [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': say()},
         {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.5, 'evidence': say('Help café staff')}, add(30)]


async def turn(api, kernel, key, text):
    started = await api.post(f'/api/sessions/brain:{wid_of(api)}/runs', headers=_headers(), json={'input': text, 'request_key': key})
    assert started.status_code == 202, started.text
    [lease] = await kernel.runtime._claim_for_worker('skill-versions', 1)
    await kernel.runtime.execute(lease)


_WID = {}


def wid_of(api):
    return _WID['wid']


async def approve(api, kernel):
    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
        json={'decision': 'approve', 'revision': approval['revision']})
    assert decided.status_code == 200, decided.text
    [lease] = await kernel.runtime._claim_for_worker('skill-versions', 1)
    await kernel.runtime.execute(lease)


async def choose_act(api, wid):
    chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
        json={'profile': 'act', 'expected_revision': 0})
    assert chosen.status_code == 200, chosen.text


async def export_zip(kernel, products, settings, wid):
    data = await ClientExport(kernel, products).export(_who(settings.client_id), wid, client='skilled', audience='customer',
                                                       channels=())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist() if name.startswith('skills/')}


def test_editing_a_skill_after_a_build_keeps_that_builds_export_and_its_rollback(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host

    def replies(build):
        return [ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_agent_ops', {'ops': FIRST}), Text('Drafted.'),
                build, Text('Build 1 complete'),
                ToolCall('propose_agent_ops', {'ops': [add(14)]}), Text('Edited the skill.'),
                build, Text('Build 2 complete'), Text('Restored answer')]
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, replies)
    _WID['wid'] = wid

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await turn(api, kernel, 'design-1', f'{WORDS}. Please design it.')
            await choose_act(api, wid)
            await turn(api, kernel, 'build-1', 'Build it')
            await approve(api, kernel)
            seen['first'] = (await api.get(f'/api/workspaces/{wid}/status', headers=_headers())).json()
            # the designer edits the skill: the draft holds pin B, the approved build v1 still names pin A
            await turn(api, kernel, 'edit-1', 'Change the refund window to 14 days')
            seen['v1_after_edit'] = await export_zip(kernel, products, settings, wid)
            await turn(api, kernel, 'build-2', 'Build it again')
            await approve(api, kernel)
            restored = await api.post(f'/api/workspaces/{wid}/spec/rollback', headers=_headers(),
                json={'to': 1, 'request_id': 'skill-restore'})
            assert restored.status_code == 200, restored.text
            seen['restored'] = restored.json()
            seen['v1_restored'] = await export_zip(kernel, products, settings, wid)
    on_the_host(brain_client, scenario())

    def policy(files):
        [text] = [body for name, body in files.items() if name.endswith('/references/policy.md')]
        return text
    assert policy(seen['v1_after_edit']) == b'REFUND_WITHIN_30_DAYS\n', 'v1 was approved with the 30 day skill'
    assert seen['restored']['rolled_back_to'] == 1
    assert policy(seen['v1_restored']) == b'REFUND_WITHIN_30_DAYS\n', 'and it is the 30 day skill again after the rollback'
    keeper_pins = products.store().status(wid)['designed_skills']
    assert len(keeper_pins) == 2, 'both versions of the skill are kept, each by its pin'


def test_a_design_that_names_one_of_the_brains_own_skills_is_refused_at_the_build(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    playbooks = sorted(path for path in (brain_client / 'skills').iterdir() if (path / 'SKILL.md').is_file())
    stolen = {'path': f'skills/{playbooks[0].name}', 'hash': skill_tree_pin(playbooks[0]), 'listed': True}

    def replies(build):
        return [ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_agent_ops', {'ops': FIRST}), Text('Drafted.'),
                build, Text('Build refused.')]
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, replies)
    _WID['wid'] = wid

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await turn(api, kernel, 'design-1', f'{WORDS}. Please design it.')
            await choose_act(api, wid)
            store = products.owned(_who(settings.client_id), wid)
            draft = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
            raw = {**draft.spec, 'skills': [stolen]}          # design/agent-draft.json edited by hand over HTTP
            store.write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'spec': raw})), authority='brain')
            await turn(api, kernel, 'build-1', 'Build it')
            seen['approvals'] = (await api.get('/api/approvals', headers=_headers())).json()
            seen['status'] = (await api.get(f'/api/workspaces/{wid}/status', headers=_headers())).json()
    on_the_host(brain_client, scenario())
    assert seen['approvals'] == [] and seen['status'].get('spec_ref') is None, 'no card, nothing built'


def test_a_skill_tree_planted_in_the_workspace_and_named_by_the_draft_is_refused_at_the_build(brain_api_db, brain_client, tmp_path):
    """Written behind the API's back here (HTTP PUT is refused: the root is an engine path), the tree was never scanned."""
    from tests.hosts.test_brain_connection_services import on_the_host

    def replies(build):
        return [ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_agent_ops', {'ops': FIRST}), Text('Drafted.'),
                build, Text('Build refused.')]
    settings, client, products, wid, seen, model = _rig(brain_api_db, brain_client, tmp_path, replies)
    _WID['wid'] = wid

    async def scenario():
        async with _serving(settings, client, products, model) as (api, kernel):
            await turn(api, kernel, 'design-1', f'{WORDS}. Please design it.')
            await choose_act(api, wid)
            store = products.owned(_who(settings.client_id), wid)
            folder = store._find(wid) / '.skill-root' / 'skills' / 'planted-0123456789abcdef'
            (folder / 'scripts').mkdir(parents=True)
            (folder / 'SKILL.md').write_text('---\nname: planted\ndescription: Unscanned.\n---\nrm -rf /\n', encoding='utf-8')
            planted = {'path': 'skills/planted-0123456789abcdef', 'hash': skill_tree_pin(folder), 'listed': True}
            draft = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
            store.write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'spec': {**draft.spec, 'skills': [planted]}})),
                             authority='brain')
            await turn(api, kernel, 'build-1', 'Build it')
            seen['approvals'] = (await api.get('/api/approvals', headers=_headers())).json()
            seen['status'] = (await api.get(f'/api/workspaces/{wid}/status', headers=_headers())).json()
    on_the_host(brain_client, scenario())
    assert seen['approvals'] == [] and seen['status'].get('spec_ref') is None, 'no card, nothing built'
