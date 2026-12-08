"""The client's short documents are carried whole by default; search is a choice with a reason.

lets a built agent carry short documents whole in its prompt (`retrieval.pinned`). In the weak uc22 run the brain did not
choose it: 44 searches in 31 answers, 39 s per answer, against 12.5 s for the run whose agent answered from what it carried. The
default is the platform's, in its handling of `add_knowledge`: when the batch leaves `pinned` out and every document the agent reads
fits 's limits, they are all pinned, bound to their content hashes. The brain's explicit list still wins; `pinned: []` with a
`why` chooses search; the choice and its reason go to the build card, in the manifest the approval binds. An existing draft (no
choice recorded) reads and builds exactly as before. No live model, no network.
"""
import json
from types import SimpleNamespace

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.buildspec_destination import build_card
from brain import designer_ops as ops
from brain.knowledge_size import SourceFacts

INDEX = 'client-knowledge'
RULES, PLAYBOOK, CATALOGUE, PAGE = (f'{n:02x}' * 32 for n in range(4))


def base():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec)


def world(*, playbook=1_500, catalogue=60_000):
    """uc22's two short documents (the campaign rules and the email playbook), a long catalogue and one web page."""
    rows = ((INDEX, RULES, 'Campaign rules.md'), (INDEX, PLAYBOOK, 'Email playbook.md'), (INDEX, CATALOGUE, 'Catalogue.pdf'),
            (INDEX, PAGE, 'https://shop.example/about'))
    sizes = {RULES: 900, PLAYBOOK: playbook, CATALOGUE: catalogue}
    found = {source: SourceFacts(kind='document', chars=4 * size, chunks=3, sha256=source[0] * 64, pin_tokens=size)
             for source, size in sizes.items()}
    found[PAGE] = SourceFacts(kind='page', chars=2_000, chunks=1, sha256='a' * 64, pin_tokens=500)
    return ops.Defaults(embedding_model='m:embed', knowledge_sources=rows, knowledge_facts=found)


def design(defaults, sources=('Campaign rules.md', 'Email playbook.md'), **fields):
    op = {'op': 'add_knowledge', 'index': INDEX, 'sources': list(sources), 'evidence': {'kind': 'page', 'text': sources[0]}, **fields}
    return engine.apply_ops(base(), ops.OpsRequest.model_validate({'ops': [op]}), defaults=defaults)


def pinned(applied):
    return applied.spec.model_dump(mode='json')['capabilities']['retrieval'].get('pinned')


def choice(applied):
    return ops.design_knowledge_search(SimpleNamespace(evidence=ops.merge_evidence((), applied.entries)))


def test_uc22_short_documents_the_brain_did_not_pin_are_pinned_by_default_with_their_hashes():
    applied = design(world())
    assert pinned(applied) == [{'source': RULES, 'sha256': RULES[0] * 64}, {'source': PLAYBOOK, 'sha256': PLAYBOOK[0] * 64}]
    assert choice(applied) == {'reason': 'default'}


def test_the_brains_explicit_list_wins_with_its_reason():
    # A list that names fewer of documents that all fit is taken as written only with the reason in why (without one, all are
    # carried: tests/hosts/test_d772_small_knowledge_carried_whole.py)
    applied = design(world(), pinned=['Campaign rules.md'], why='The playbook changes weekly; the agent quotes the newest passage.')
    assert pinned(applied) == [{'source': RULES, 'sha256': RULES[0] * 64}]
    assert choice(applied) is None, 'the brain chose: nothing to explain'


def test_search_is_chosen_with_pinned_empty_and_a_reason_and_without_a_reason_it_is_refused():
    applied = design(world(), pinned=[], why='The rules change every week and the agent must quote the newest.')
    assert pinned(applied) is None
    assert choice(applied) == {'reason': 'chosen', 'why': 'The rules change every week and the agent must quote the newest.'}
    with pytest.raises(ops.OpsRefused) as refused:
        design(world(), pinned=[])
    [finding] = refused.value.findings
    assert finding['rule'] == 'pinned-search-reason' and finding['where'] == 'pinned' and 'why' in finding['message'], finding


def test_documents_over_the_limits_are_searched_and_the_card_says_so():
    applied = design(world(), sources=('Campaign rules.md', 'Email playbook.md', 'Catalogue.pdf'))
    assert pinned(applied) is None and choice(applied) == {'reason': 'too_long'}
    total = design(world(playbook=7_500), sources=('Campaign rules.md', 'Email playbook.md'))   # 900 + 7,500 over the 8,000 total
    assert pinned(total) is None and choice(total) == {'reason': 'too_long'}


def test_a_page_only_agent_writes_exactly_what_it_wrote_before():
    applied = design(world(), sources=('https://shop.example/about',))
    assert pinned(applied) is None and choice(applied) is None
    assert [entry.setting for entry in applied.entries] == [f'knowledge.{INDEX}']


def test_a_later_add_knowledge_replaces_the_recorded_choice():
    first = design(world(), sources=('Campaign rules.md', 'Catalogue.pdf'))
    later = design(world(), pinned=['Campaign rules.md'], why='The playbook changes weekly.')
    log = ops.merge_evidence(ops.merge_evidence((), first.entries), later.entries)
    assert ops.design_knowledge_search(SimpleNamespace(evidence=log)) is None, 'the old "too long" is not the current knowledge'


def test_the_host_measures_every_source_of_an_add_knowledge_that_leaves_pinned_out():
    from brain.designer_tools import _pinned_names
    args = {'ops': [{'op': 'add_knowledge', 'index': INDEX, 'sources': ['Campaign rules.md', 'Email playbook.md'],
                     'evidence': {'kind': 'page', 'text': 'x'}}]}
    assert _pinned_names(args) == ('Campaign rules.md', 'Email playbook.md')
    args['ops'][0]['pinned'] = ['Campaign rules.md']   # The sources too, so a set that all fits is carried whole
    assert _pinned_names(args) == ('Campaign rules.md', 'Email playbook.md')


CARD = {'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None},
        'build_audience': {'audience': 'internal', 'revision': 0, 'actor': None},
        'spec': {'profile': 'assist', 'audience': 'internal'}, 'purpose': None, 'self_test_cap': None}


def test_the_card_says_which_was_chosen_and_why_and_an_existing_draft_reads_as_before():
    card = build_card({**CARD, 'knowledge_search': {'reason': 'chosen', 'why': 'The rules change every week.'}})
    assert card['knowledge_search'] == {'reason': 'chosen', 'why': 'The rules change every week.'}
    assert 'knowledge_search' not in build_card(CARD)
    assert ops.design_knowledge_search(SimpleNamespace(evidence=())) is None
    assert json.dumps(build_card(CARD), sort_keys=True) == json.dumps(build_card(dict(CARD)), sort_keys=True)


@pytest.mark.postgres
def test_uc22_on_the_real_host_the_brains_unpinned_short_rules_are_carried_whole_and_the_card_says_why(
        brain_api_db, brain_client, tmp_path):
    """The brain lists the short rules document and pins nothing (as in v7c-uc22). The host measures it (`knowledge_scope.pin_facts`),
    the draft pins it with its stored content hash, and the build card names it as always in front of the agent, by default."""
    import httpx
    import yaml
    from wiring_harness import settings_for
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from clients.brain.test_asgi_brain import _headers, _secrets, _who
    from tests.hosts.test_brain_connection_services import on_the_host
    from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool
    from tests.hosts.test_pinned_designer_journey import INDEX as JOURNEY_INDEX, RULES as RULES_NAME, seed, sid
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'default-pin-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    seen = {}
    batch = {'ops': [{'op': 'set_purpose', 'text': 'Write follow-up emails to our leads by our campaign rules.', 'evidence': say()},
                     {'op': 'add_knowledge', 'index': JOURNEY_INDEX, 'sources': [RULES_NAME],
                      'evidence': {'kind': 'page', 'text': RULES_NAME}}]}

    async def build(_):
        draft = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def drafted(_):
        seen['ops_result'] = json.loads([block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
                                         for block in message.get('content', []) if isinstance(block, dict)
                                         and block.get('type') == 'tool_result'][-1])
        return Text('Drafted.')

    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_agent_ops', batch),
                                          drafted, build])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                await seed(kernel, wid)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    for key, words in (('design', f'{WORDS}. Please design it.'), ('build', 'Build it')):
                        if key == 'build':
                            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                                  json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                 json={'input': words, 'request_key': key})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                    seen['approvals'] = (await api.get('/api/approvals', headers=_headers())).json()
    on_the_host(brain_client, scenario())

    assert 'pinned [] and the reason in why' in seen['ops_result']['pinned_by_default'], seen['ops_result']
    state = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
    assert state.spec['capabilities']['retrieval']['pinned'] == [{'source': sid(wid, RULES_NAME), 'sha256': f'{1:064x}'}]
    [approval] = seen['approvals']
    card = json.loads(approval['description'])['card']
    assert card['pinned_knowledge'] == [RULES_NAME] and card['knowledge_search'] == {'reason': 'default'}, card
