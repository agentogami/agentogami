"""05.59 page choice, through the real kernel, spill and routes.

The brain maps a site with `propose_pages` (a big plan is spilled to an artifact, as in production), then names the pages it would
read with `suggest_pages`. The card the client ticks on is `GET /api/workspaces/{ws}/designer/page-choice`:

* it is the plan the call actually produced, found in the saved conversation or its spilled artifact, grouped like the overview;
* it is owner-only: another person, no token, or another workspace never gets this plan;
* `suggest_pages` refuses an address that is not in this run's plan and creates no selection (the card only pre-ticks);
* the selection is made only by the client's own request, and the card then shows it.
"""
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.capabilities.knowledge.store import KnowledgeStore
from agentogami.contracts import BlobRef, TenantScope
from agentogami.kernel.policy import scope_of
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.brain_page_choice import PlanCall, plan_text
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.hosts.test_brain_connection_services import on_the_host
from tests.hosts.test_brain_designer_tools_native import with_designer_tool

pytestmark = pytest.mark.postgres
from brain.kernel import BRAIN_KNOWLEDGE_INDEX  # noqa: E402
INDEX = BRAIN_KNOWLEDGE_INDEX   # The brain's own index, the one it offers selections for
SITE = 'https://cafe.example'
ESTIMATE = {'tokens': 1000, 'amount': 3, 'currency': 'USD', 'estimated': True}
PATHS = ['/', '/contact', '/menu'] + [f'/blog/post-{n}' for n in range(250)] + [f'/tools/tool-{n}' for n in range(5)]


def results(model):
    return [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
            for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']


def big_plan():
    pages = [{'url': SITE + path, 'noise': [], 'suggested': False, 'estimate': ESTIMATE} for path in PATHS]
    return {'overview': ['Site: ' + SITE], 'pages': pages, 'tree': {'children': {}}, 'source': 'sitemap', 'note': '',
            'truncated': False, 'untrusted': True, 'estimate': {**ESTIMATE, 'tokens': 0, 'amount': 0}}


def test_the_card_is_the_plan_the_brain_got_with_its_pick_and_only_the_owner_reads_it(brain_api_db, brain_client, tmp_path):
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'choice-1')
    actor = _who(settings.client_id)
    wid, other_wid = products.create(actor), products.create(actor)
    outside = 'https://evil.example/x'
    script = [ToolCall('propose_pages', {'url': SITE}),
              ToolCall('suggest_pages', {'urls': [SITE + '/menu', outside]}),          # refused whole: one address is not in the plan
              ToolCall('suggest_pages', {'urls': [SITE + '/menu', SITE + '/contact']}),
              Text('I suggest the menu and the contact page.'), Text('Reading what you chose.')]
    model = CensusTransport('anthropic', script)
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                async def propose(url, suggested=()):
                    return big_plan()
                kernel._knowledge.discovery.propose_pages = propose
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    card = f'/api/workspaces/{wid}/designer/page-choice'
                    before = await api.get(card, headers=_headers())
                    seen['before'] = (before.status_code, before.json())      # nothing mapped yet
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Read my website', 'request_key': 'c1'})
                    assert started.status_code == 202, started.text
                    seen['run'] = started.json()['run_id']
                    [lease] = await kernel.runtime._claim_for_worker('choice-1', 1)
                    await kernel.runtime.execute(lease)
                    seen['results'] = results(model)
                    answered = await api.get(card, headers=_headers())
                    seen['card'] = (answered.status_code, answered.json())
                    # the plan is far over the inline limit, so the saved conversation holds only the spill block that names it
                    async with kernel.host.engine.connect() as connection:
                        saved = (await connection.execute(select(tables.messages.c.payload).where(
                            tables.messages.c.run_id == seen['run']))).scalars().all()
                    seen['spilled'] = '<persisted-output>' in json.dumps(saved) and len(json.dumps(saved)) < 20_000
                    # A spill block is believed only for the very call, run, tool, owner and hash of its artifact (the guard in plan_text).
                    async with kernel.host.engine.connect() as connection:
                        artifact = (await connection.execute(select(tables.artifacts).where(
                            tables.artifacts.c.run_id == seen['run']))).mappings().one()
                    def block(sha=artifact['sha256']):
                        return f"<persisted-output>\nFull output saved to: artifact {artifact['artifact_id']}\nsha256: {sha}\n"
                    own = _who(settings.client_id)
                    stranger = own.model_copy(update={'subject_id': 'u2'})
                    seen['guard'] = {
                        'real': await plan_text(kernel, own, PlanCall(seen['run'], artifact['tool_call_id'], block(), 0)),
                        'other call': await plan_text(kernel, own, PlanCall(seen['run'], 'another-call', block(), 0)),
                        'other run': await plan_text(kernel, own, PlanCall('another-run', artifact['tool_call_id'], block(), 0)),
                        'wrong hash': await plan_text(kernel, own, PlanCall(seen['run'], artifact['tool_call_id'], block('0' * 64), 0)),
                        'other person': await plan_text(kernel, stranger, PlanCall(seen['run'], artifact['tool_call_id'], block(), 0)),
                        'no such artifact': await plan_text(kernel, own, PlanCall(seen['run'], artifact['tool_call_id'],
                            block().replace(artifact['artifact_id'], 'f' * 32), 0))}
                    seen['stranger'] = (await api.get(card, headers=_headers('bob'))).status_code
                    seen['anonymous'] = (await api.get(card)).status_code
                    other = await api.get(f'/api/workspaces/{other_wid}/designer/page-choice', headers=_headers())
                    seen['other_workspace'] = (other.status_code, other.json())
                    seen['stranger_other'] = (await api.get(f'/api/workspaces/{other_wid}/designer/page-choice', headers=_headers('bob'))).status_code
                    # The pick made no selection: the client's own request does, and the card then shows it.
                    scope = TenantScope(client_id=settings.client_id, tenant_id='t1')
                    store = KnowledgeStore(kernel.host.engine)
                    seen['jobs_before'] = await store.blueprint_jobs(scope=scope, owner_subject_id='u1',
                        run_ids=(seen['run'],), index_names=(INDEX,), include_removals=True)
                    second = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'I ticked 2 pages', 'request_key': 'c2'})
                    chosen = await api.post('/api/knowledge/selections/pages', headers=_headers(),
                        json={'index': INDEX, 'run_id': second.json()['run_id'], 'urls': [SITE + '/contact', SITE + '/blog/post-3']})
                    assert chosen.status_code == 200, chosen.text
                    [lease] = await kernel.runtime._claim_for_worker('choice-2', 1)
                    await kernel.runtime.execute(lease)
                    after = await api.get(card, headers=_headers())
                    seen['after'] = after.json()
                    seen['second'], seen['job'] = second.json()['run_id'], chosen.json()['job_id']
    on_the_host(brain_client, scenario())
    assert seen['before'] == (200, None), 'no site mapped yet: no card, and no 404 in the browser console'
    assert seen['spilled'], 'the card must come from the spilled artifact, as in production'
    status, card = seen['card']
    assert status == 200
    assert (card['run_id'], card['site'], card['host'], card['total']) == (seen['run'], SITE, 'cafe.example', len(PATHS))
    assert [(s['route'], s['total']) for s in card['sections']] == [('/', 3), ('/blog', 250), ('/tools', 5)]
    assert card['per_page'] == ESTIMATE and card['source'] == 'sitemap' and card['selection'] is None
    # the brain's pick is the second suggest_pages call; the first (an address outside the plan) was refused whole
    assert card['brain_pick'] == 2
    assert [p['url'] for s in card['sections'] for p in s['pages'] if p['suggested']] == [SITE + '/contact', SITE + '/menu']
    assert 'evil.example' not in json.dumps(card)
    # the tool itself refused the first call (the guard is in the tool, not only in the card), and took the second
    refused, taken = json.loads(seen['results'][1]), json.loads(seen['results'][2])
    assert refused['ok'] is False and refused['not_in_the_plan'] == [outside] and 'Nothing was recorded' in refused['error']
    assert taken['ok'] is True and taken['suggested'] == 2 and taken['of'] == len(PATHS)
    guard = seen['guard']
    assert json.loads(guard['real'])['pages'], 'the real block gives the plan'
    assert {name: value for name, value in guard.items() if name != 'real'} == {name: None for name in guard if name != 'real'}
    assert seen['stranger'] in (403, 404) and seen['anonymous'] == 401
    assert seen['other_workspace'] == (200, None) and seen['stranger_other'] in (403, 404), "another workspace never gets this plan"
    assert seen['jobs_before'] == [], 'suggest_pages created no selection'
    assert seen['after']['selection'] == {'job_id': seen['job'], 'run_id': seen['second'], 'state': 'selected',
                                          'urls': [SITE + '/contact', SITE + '/blog/post-3']}


def test_suggest_pages_without_a_plan_in_the_run_is_refused_and_records_nothing(brain_api_db, brain_client, tmp_path):
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'choice-2')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('suggest_pages', {'urls': [SITE + '/menu']}), Text('Mapping first.')])
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Read my website', 'request_key': 'n1'})
                    [lease] = await kernel.runtime._claim_for_worker('choice-3', 1)
                    await kernel.runtime.execute(lease)
                    body = json.loads(model.requests[-1].body)
                    seen['result'] = [block['content'][0]['text'] for message in body['messages'] for block in message.get('content', [])
                                      if isinstance(block, dict) and block.get('type') == 'tool_result']
                    card = await api.get(f'/api/workspaces/{wid}/designer/page-choice', headers=_headers())
                    seen['card'] = (card.status_code, card.json())
                    scope = TenantScope(client_id=settings.client_id, tenant_id='t1')
                    seen['jobs'] = await KnowledgeStore(kernel.host.engine).blueprint_jobs(scope=scope, owner_subject_id='u1',
                        run_ids=(started.json()['run_id'],), index_names=(INDEX,), include_removals=True)
    on_the_host(brain_client, scenario())
    [result] = seen['result']
    # honest about why: no plan of THIS run is here (an earlier turn, another worker or a restart), so map again
    assert '"ok": false' in result and "site map is not available here" in result and 'call propose_pages again' in result
    assert seen['card'] == (200, None) and seen['jobs'] == []


def test_a_later_failed_site_read_does_not_hide_the_plan_the_client_is_choosing_from(brain_api_db, brain_client, tmp_path):
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'choice-3')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('propose_pages', {'url': SITE}), Text('Mapped.'),
                                          ToolCall('propose_pages', {'url': 'https://down.example'}), Text('That site did not answer.')])
    seen = {'calls': 0}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                async def propose(url, suggested=()):
                    seen['calls'] += 1
                    if seen['calls'] > 1:
                        raise ValueError('bad url')
                    return big_plan()
                kernel._knowledge.discovery.propose_pages = propose
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    card = f'/api/workspaces/{wid}/designer/page-choice'
                    for key in ('f1', 'f2'):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': 'Read it', 'request_key': key})
                        seen[key] = started.json()['run_id']
                        [lease] = await kernel.runtime._claim_for_worker(f'choice-{key}', 1)
                        await kernel.runtime.execute(lease)
                        seen[key + '-card'] = (await api.get(card, headers=_headers()))
                    async with kernel.host.engine.connect() as connection:
                        seen['saved'] = json.dumps((await connection.execute(select(tables.messages.c.payload).where(
                            tables.messages.c.run_id == seen['f2']))).scalars().all())
    on_the_host(brain_client, scenario())
    assert seen['calls'] == 2 and 'bad url' in seen['saved'], 'the second read failed and is in the saved conversation'
    assert seen['f1-card'].status_code == 200
    again = seen['f2-card']
    assert again.status_code == 200, 'a failed later read must not take the card away'
    assert again.json()['run_id'] == seen['f1'] and again.json()['total'] == len(PATHS)


def test_each_guard_on_a_spilled_plan_stands_alone(brain_api_db, brain_client, tmp_path):
    """plan_text believes a spill block only when the artifact is the caller's, is the result of THIS call of THIS run, of the plan tool,
    has the hash the block names and is within the size cap. Each case below breaks exactly one of them (the others hold), so removing
    any one clause of the guard fails exactly its case."""
    from agentogami.hosts.brain_page_choice import MAX_PLAN_BYTES
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'choice-4')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('propose_pages', {'url': SITE}), ToolCall('propose_pages', {'url': SITE + '/'}),
                                          ToolCall('suggest_pages', {'urls': [SITE + '/menu']}), Text('Done.')])
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                async def propose(url, suggested=()):
                    return big_plan()
                kernel._knowledge.discovery.propose_pages = propose
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': 'Read it', 'request_key': 'g1'})
                    run = started.json()['run_id']
                    [lease] = await kernel.runtime._claim_for_worker('choice-g', 1)
                    await kernel.runtime.execute(lease)
                    async with kernel.host.engine.begin() as connection:
                        artifacts = (await connection.execute(select(tables.artifacts).where(tables.artifacts.c.run_id == run)
                            .order_by(tables.artifacts.c.created_at))).mappings().all()
                        calls = {row['tool_name']: row['tool_call_id'] for row in (await connection.execute(select(tables.message_tool_calls).where(
                            tables.message_tool_calls.c.run_id == run))).mappings().all()}
                        first, second = artifacts[0], artifacts[1]
                        suggest = calls['suggest_pages']

                        data = await kernel.host.artifacts.open(BlobRef(name=first['name'], sha256=first['sha256'], size=first['size']))

                        async def clone(**change):
                            # the same bytes under a name of their own, so that only the named property differs from the real row
                            ref = await kernel.host.artifacts.put(scope_of(_who(settings.client_id)), data, first['media_type'])
                            row = {**dict(first), 'artifact_id': uuid4().hex, 'name': ref.name, **change}
                            await connection.execute(tables.artifacts.insert().values(**row))
                            return row['artifact_id']
                        tool_clone = await clone(tool_call_id=suggest)                       # a result of ANOTHER tool, same bytes
                        size_clone = await clone(size=MAX_PLAN_BYTES + 1, tool_call_id=first['tool_call_id'])   # right call, too big
                    own = _who(settings.client_id)

                    def block(artifact_id, sha=first['sha256']):
                        return f"<persisted-output>\nFull output saved to: artifact {artifact_id}\nsha256: {sha}\n"
                    seen['cases'] = {
                        'real': await plan_text(kernel, own, PlanCall(run, first['tool_call_id'], block(first['artifact_id']), 0)),
                        # only the owner differs
                        'owner': await plan_text(kernel, own.model_copy(update={'subject_id': 'u2'}), PlanCall(run, first['tool_call_id'], block(first['artifact_id']), 0)),
                        # only the call differs: the other plan call of the same run, a plan tool, so its own tool name is right
                        'call': await plan_text(kernel, own, PlanCall(run, second['tool_call_id'], block(first['artifact_id']), 0)),
                        # only the run differs
                        'run': await plan_text(kernel, own, PlanCall('another-run', first['tool_call_id'], block(first['artifact_id']), 0)),
                        # only the hash differs
                        'hash': await plan_text(kernel, own, PlanCall(run, first['tool_call_id'], block(first['artifact_id'], '0' * 64), 0)),
                        # only the tool differs: the artifact row says it is suggest_pages' result
                        'tool': await plan_text(kernel, own, PlanCall(run, suggest, block(tool_clone), 0)),
                        # only the size differs
                        'size': await plan_text(kernel, own, PlanCall(run, first['tool_call_id'], block(size_clone), 0))}
    on_the_host(brain_client, scenario())
    cases = seen['cases']
    assert json.loads(cases['real'])['pages'], 'the real block gives the plan'
    assert {name: value for name, value in cases.items() if name != 'real'} == {name: None for name in cases if name != 'real'}, cases


def test_a_saved_plan_that_cannot_be_read_now_is_an_error_the_studio_shows_never_a_quiet_no_card(brain_api_db, brain_client, tmp_path):
    """Owner bug 2026-11-01: the brain said "I pre-ticked 18 pages on the card under this message" and the person saw no card. The
    route answered 404 ("nothing mapped") both when the brain had mapped no site and when it had but the plan could not be read
    (its spilled artifact unreadable), so Studio could only draw nothing. A plan the conversation holds but the host cannot read
    now is 503, which Studio says with a Retry; once the store reads again the same card comes back."""
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'choice-5')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('propose_pages', {'url': SITE}), Text('Mapped.')])
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                async def propose(url, suggested=()):
                    return big_plan()
                kernel._knowledge.discovery.propose_pages = propose
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    card = f'/api/workspaces/{wid}/designer/page-choice'
                    before = await api.get(card, headers=_headers())
                    seen['before'] = (before.status_code, before.json())
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': 'Read it', 'request_key': 'u1'})
                    seen['run'] = started.json()['run_id']
                    [lease] = await kernel.runtime._claim_for_worker('choice-u', 1)
                    await kernel.runtime.execute(lease)
                    store = kernel.host.artifacts
                    real_open = store.open

                    async def unreadable(ref):
                        raise OSError('the artifact store is not reachable')
                    store.open = unreadable
                    try:
                        broken = await api.get(card, headers=_headers())
                        seen['broken'] = (broken.status_code, broken.json())
                    finally:
                        store.open = real_open
                    again = await api.get(card, headers=_headers())
                    seen['again'] = (again.status_code, again.json())
    on_the_host(brain_client, scenario())
    assert seen['before'] == (200, None), 'no site mapped: no card, and not an error'
    status, body = seen['broken']
    assert status == 503, (status, body)
    assert 'could not be read' in body['detail'] and SITE not in json.dumps(body), 'it says so, and gives away nothing of the plan'
    status, body = seen['again']
    assert status == 200 and body['run_id'] == seen['run'] and body['total'] == len(PATHS)



def test_the_client_answers_the_card_in_words_and_the_brain_reticks_it_but_only_their_click_reads(brain_api_db, brain_client, tmp_path):
    """owner bug 2026-11-29: both tester builds on Stack 1 died at this card. The person typed "everything except the blog"
    instead of pressing the button, and the brain could not change the ticks (suggest_pages only knew the plan of its own run), so it
    said "reload the page and look for the card again". Now a later turn's suggest_pages re-ticks the same card, the card follows that
    reply, and the person's earlier choice gives way to it. The words only prepare the card (invariants 1, 3, 6):
    * suggest_pages makes no selection, and the card shows none after it: nothing is read until the person presses the button;
    * a stale click (the person's page still showed the old ticks) chooses what they saw, and the brain cannot make it read the new
      pick: the ingest is refused and stops the run, and nothing is read."""
    from agentogami.contracts import GuardViolation
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'choice-words')
    wid = products.create(_who(settings.client_id))
    not_blog = [SITE + path for path in PATHS if not path.startswith('/blog/')]
    old = [SITE + '/menu', SITE + '/contact']
    stale = {'index': INDEX, 'urls': not_blog}          # the stale click's selection id is filled in once the person has clicked
    model = CensusTransport('anthropic', [
        ToolCall('propose_pages', {'url': SITE}), ToolCall('suggest_pages', {'urls': old}), Text('I suggest the menu and the contact page.'),
        Text('Reading what you chose.'),                                                  # the turn the person's first click started
        ToolCall('suggest_pages', {'urls': not_blog}),                                    # "everything except the blog"
        Text('Done: 8 pages ticked, the blog left out. Press "Read 8 pages" on the card to start.'),
        ToolCall('ingest_pages', stale)])                 # the attack: the stale click's selection, with the brain's new pick
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                async def propose(url, suggested=()):
                    return big_plan()
                kernel._knowledge.discovery.propose_pages = propose
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                scope = TenantScope(client_id=settings.client_id, tenant_id='t1')
                store = KnowledgeStore(kernel.host.engine)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    card = f'/api/workspaces/{wid}/designer/page-choice'

                    async def turn(text, key):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                            json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        return started.json()['run_id']

                    async def click(run_id, urls):
                        chosen = await api.post('/api/knowledge/selections/pages', headers=_headers(),
                            json={'index': INDEX, 'run_id': run_id, 'urls': urls})
                        assert chosen.status_code == 200, chosen.text
                        return chosen.json()['job_id']

                    async def execute(worker):
                        [lease] = await kernel.runtime._claim_for_worker(worker, 1)
                        await kernel.runtime.execute(lease)
                    seen['r1'] = await turn('Read my website', 'w1')
                    await execute('w-1')
                    seen['card1'] = (await api.get(card, headers=_headers())).json()
                    seen['r2'] = await turn('I ticked 2 pages', 'w2')                   # the person's click on the first card
                    seen['job2'] = await click(seen['r2'], old)
                    await execute('w-2')
                    seen['card2'] = (await api.get(card, headers=_headers())).json()
                    seen['r3'] = await turn('everything except the blog', 'w3')        # the words, not the button
                    await execute('w-3')
                    seen['results3'] = results(model)
                    seen['card3'] = (await api.get(card, headers=_headers())).json()
                    seen['r4'] = await turn('I ticked 2 pages', 'w4')                   # a stale page: the old ticks, clicked
                    seen['job4'] = stale['selection'] = await click(seen['r4'], old)
                    with pytest.raises(GuardViolation, match='client selection'):
                        await execute('w-4')
                    seen['card4'] = (await api.get(card, headers=_headers())).json()
                    seen['jobs'] = await store.blueprint_jobs(scope=scope, owner_subject_id='u1', index_names=(INDEX,),
                        run_ids=(seen['r1'], seen['r2'], seen['r3'], seen['r4']), include_removals=True)
    on_the_host(brain_client, scenario())
    first, second, third, fourth = seen['card1'], seen['card2'], seen['card3'], seen['card4']
    ticked = lambda view: sorted(page['url'] for section in view['sections'] for page in section['pages'] if page['suggested'])
    assert ticked(first) == sorted(old) and first['pick']['run_id'] == seen['r1']
    assert second['selection']['job_id'] == seen['job2'], 'the first click is on the card'
    # the words re-ticked the SAME card (the same plan), under the reply that changed it, and the earlier click gave way to them
    assert (third['run_id'], third['call_id']) == (first['run_id'], first['call_id'])
    assert ticked(third) == sorted(not_blog) and third['brain_pick'] == len(not_blog) == 8
    assert third['pick']['run_id'] == seen['r3'] and third['pick']['call_id'] != first['pick']['call_id']
    assert third['selection'] is None, 'the brain re-ticked: nothing is chosen until the person presses the button again'
    taken = json.loads(seen['results3'][-1])
    assert taken['ok'] is True and taken['suggested'] == 8
    # the stale click chose what the person saw; the brain could not make it read its new pick, and nothing was read at all
    assert fourth['selection'] == {'job_id': seen['job4'], 'run_id': seen['r4'], 'state': 'selected', 'urls': old}
    assert sorted((job['job_id'], job['state'], job['pages_read']) for job in seen['jobs']) == sorted(
        [(seen['job2'], 'selected', 0), (seen['job4'], 'selected', 0)]), 'the words made no selection and read nothing'
