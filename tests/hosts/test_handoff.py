"""RF-53: a built agent hands a conversation to a person (`handoff` capability, tool `hand_off_to_person`).

The hand-off is a card of the approval kind on the tool, never a decision the model makes: the visitor's run waits on it (the
chat page says it waits for the team), the client's staff take it (approve) or close it (deny) on the staff desk, and the run
goes on with that answer. The requester cannot take their own hand-off, a hand-off whose summary differs from the card's is
refused, and an agent whose policy names no reviewer for the tool never hands off (fail closed).
"""
import httpx
import pytest
from sqlalchemy import text

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

ASK = {'reason': 'visitor_asked', 'summary': 'Wants to talk to a person about a refund of 250 EUR.'}


def _root(tmp_path, *, rule=True):
    root = credential_root(tmp_path)

    def spec(raw):
        raw.update(profile='act', audience='customer', capabilities={**raw.get('capabilities', {}), 'handoff': {}})
        raw['policy'] = {'approvals': {'hand_off_to_person': {'reviewers': {'role': 'supervisor', 'not_requester': True}}}
                         if rule else {}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(scopes=[*alice['scopes'], 'handoff.ask'], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    return root


async def _host(api_db, tmp_path, root, replies, scenario):
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', replies)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
        async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://handoff.test') as api:
                return await scenario(kernel, host, api, model)


async def _turn(kernel, api, session, key, words='I want to talk to a person.'):
    started = await api.post(f'/api/sessions/{session}/runs', headers=ALICE, json={'input': words, 'request_key': key})
    assert started.status_code == 202, started.text
    [lease] = await kernel.runtime._claim_for_worker(key, 1)
    await kernel.runtime.execute(lease)
    return started.json()['run_id']


@pytest.mark.postgres
@pytest.mark.parametrize('decision', ['approve', 'deny'])
def test_a_hand_off_waits_for_staff_who_take_or_close_it_and_the_conversation_goes_on(api_db, tmp_path, decision):
    root = _root(tmp_path)

    async def scenario(kernel, host, api, model):
        run_id = await _turn(kernel, api, 'visit', 'visit')
        status = (await api.get(f'/api/runs/{run_id}', headers=ALICE)).json()['status']
        [card] = [item for item in (await api.get('/api/approvals', headers=BOB)).json() if item['run_id'] == run_id]
        own = await api.post(f"/api/approvals/{card['approval_id']}", headers=ALICE,
                             json={'decision': 'approve', 'revision': card['revision'], 'digest': card['digest']})
        decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=BOB,
                                 json={'decision': decision, 'revision': card['revision'], 'digest': card['digest']})
        [lease] = await kernel.runtime._claim_for_worker('visit-decided', 1)
        await kernel.runtime.execute(lease)
        final = (await api.get(f'/api/runs/{run_id}', headers=ALICE)).json()
        return status, card, own, decided, final, [request.body.decode() for request in model.requests]

    replies = [ToolCall('hand_off_to_person', ASK), Text('Our team has your conversation.')]
    status, card, own, decided, final, requests = on_the_host(root, _host(api_db, tmp_path, root, replies, scenario))
    assert status == 'waiting_approval', 'the conversation waits for a person'
    assert card['tool'] == 'hand_off_to_person' and card['args'] == ASK
    # an approved read carries no reviewer text (dispatch describes writes only): the staff desk shows the reason and summary
    assert own.status_code in (403, 404), 'the person who asked never takes their own hand-off'
    assert decided.status_code == 200, decided.text
    assert final['status'] == 'completed', final
    last = requests[-1]
    expected = 'took this conversation' if decision == 'approve' else 'A reviewer read the approval card of this call and pressed Deny.'
    assert expected in last, 'the model is told what the staff decided, in the tool result'


@pytest.mark.postgres
def test_an_agent_whose_policy_names_no_reviewer_never_hands_off(api_db, tmp_path):
    root = _root(tmp_path, rule=False)

    async def scenario(kernel, host, api, model):
        run_id = await _turn(kernel, api, 'visit', 'visit')
        pending = [item for item in (await api.get('/api/approvals', headers=BOB)).json() if item['run_id'] == run_id]
        async with host.engine.connect() as connection:
            statuses = (await connection.execute(text(
                "SELECT status FROM operations WHERE tool = 'hand_off_to_person' AND run_id = :r"), {'r': run_id})).scalars().all()
        return pending, statuses

    replies = [ToolCall('hand_off_to_person', ASK), Text('I could not pass this on.')]
    try:
        pending, statuses = on_the_host(root, _host(api_db, tmp_path, root, replies, scenario))
    except Exception as refused:          # the composition may refuse the spec outright: also fail closed
        assert 'hand_off_to_person' in str(refused) or 'approval' in str(refused).lower(), refused
        return
    assert pending == [], 'no card exists that nobody may decide'
    assert 'succeeded' not in statuses, 'policy refused the call: nothing waits and nothing ran'


def test_an_exported_customer_agent_keeps_the_hand_off_rule_and_its_visitor_may_ask(tmp_path):
    """The hand-off belongs to the BUILT agent, never to the designing deployment: the export keeps its one reviewer rule
    (staff, never the requester) and the role it needs, and the widget visitor may ask for a person but never decide."""
    import io
    import zipfile

    import yaml
    from agentogami.contracts import AgentSpec, SpecRef
    from agentogami.hosts.client_export import render_project
    from agentogami.kernel.compose.load import spec_hash
    root = credential_root(tmp_path / 'design')
    client = load_client(root, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(profile='act', audience='customer', capabilities={**raw.get('capabilities', {}), 'handoff': {}},
               tools={'modules': []})
    raw['policy'] = {'roles': {'client': ['tools.read', 'handoff.ask']},
                     'approvals': {'brain.build_agent': {'reviewers': {'role': 'client'}},
                                   'hand_off_to_person': {'reviewers': {'role': 'client', 'not_requester': True}}}}
    spec = AgentSpec.model_validate(raw)
    staging = tmp_path / 'staging'
    staging.mkdir()
    ref = SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    data = render_project(spec, client.deploy, (), client='support-agent', audience='customer',
                          channels=('authenticated_api', 'public_widget'), staging=staging, tool_owner={}, tool_scopes={},
                          spec_ref=ref)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        exported = yaml.safe_load(archive.read('agent.yaml'))
    assert exported['capabilities']['handoff'] == {}
    assert exported['policy']['approvals'] == {'hand_off_to_person': {'reviewers': {'role': 'client', 'not_requester': True, 'count': 1}}} \
        or set(exported['policy']['approvals']) == {'hand_off_to_person'}, exported['policy']['approvals']
    assert exported['policy']['approvals']['hand_off_to_person']['reviewers']['not_requester'] is True
    assert exported['policy']['roles']['visitor'] == ['handoff.ask'], 'the visitor may ask for a person, nothing more'
