"""A document the client removes in Studio leaves the agent: the next build simply does not include it.

Final end-to-end test (2026-12-11): the client added a small file, the agent was built with it pinned, then the client pressed
"Remove from the agent" and confirmed. The designer deleted its text under the client's removal selection, but the draft still
pinned the file, so every build was refused (`pinned-document-changed`), and the designer's batch that left it out was refused
too: the guard that keeps the MODEL from dropping a client's document looked the document's name up in the index, where it no
longer was, and compared the client's words with the source id. The agent was stuck.

Now the removal the real person confirmed (the host-issued selection, consumed by `remove_source`) is the evidence: the platform
drops the document from the draft in the same action, and an agent already stuck this way is put right at its designer's next
call. Real kernel, routes, composer, run loop and pgvector store; the model is the scripted census transport. No live model, no
network.
"""
import json
import re

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.capabilities.knowledge.store import KnowledgeStore
from agentogami.contracts import TenantScope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from brain import designer_ops as ops
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool
from tests.hosts.test_pinned_designer_journey import CATALOGUE, INDEX, RULES, batch, results_of, seed, sid

pytestmark = pytest.mark.postgres
# What Studio's Knowledge tab sends when the person confirms the removal (ui/src/i18n knowledge.handoff.remove)
HANDOFF = f'I confirmed removing {RULES} from my agent’s knowledge. Please remove it.'


def _with_build_scope(root):
    with_designer_tool(root)
    path = root / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')


def _draft(products, actor, wid):
    return ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))


async def _turn(api, kernel, key, words, *, removal=None):
    """One message of the person; with `removal`, Studio's confirmed removal of that source rides on the same run."""
    started = await api.post(f'/api/sessions/{key[0]}/runs', headers=_headers(), json={'input': words, 'request_key': key[1]})
    assert started.status_code == 202, started.text
    selected = None
    if removal is not None:
        chosen = await api.post('/api/knowledge/selections/removals', headers=_headers(),
                                json={'index': INDEX, 'run_id': started.json()['run_id'], 'source': removal})
        assert chosen.status_code == 200, chosen.text
        selected = chosen.json()['job_id']
    return selected


def _journey(brain_api_db, brain_client, tmp_path, name, script, *, hook=True, during=None):
    """design (the rules pinned, the catalogue searched), then the person's confirmed removal of the rules, then `script`'s turns.
    `script(holder, products, actor, wid)` -> the scripted model steps after the design and the removal's own steps."""
    from tests.hosts.test_brain_connection_services import on_the_host
    _with_build_scope(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / name)
    actor = _who(settings.client_id)
    wid = products.create(actor)
    holder = {'asked': {}}
    steps, turns = script(holder, products, actor, wid)
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
                                          ToolCall('propose_agent_ops', batch([RULES])), Text('Drafted.'), *steps])
    holder['model'] = model

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                if not hook:      # the code before this fix: nothing dropped the document from the draft at the removal
                    kernel.knowledge.removed = None
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                await seed(kernel, wid)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    session = f'brain:{wid}'
                    await _turn(api, kernel, (session, 'design'), f'{WORDS}. Please design it.')
                    [lease] = await kernel.runtime._claim_for_worker('design', 1)
                    await kernel.runtime.execute(lease)
                    holder['designed'] = _draft(products, actor, wid)
                    chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                           json={'profile': 'act', 'expected_revision': 0})
                    assert chosen.status_code == 200, chosen.text
                    for key, words, removal in turns:
                        job = await _turn(api, kernel, (session, key), words, removal=removal)
                        if job is not None:
                            holder['asked'].update(index=INDEX, selection=job, source_id=sid(wid, RULES))
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        if during is not None and removal is not None:
                            await during(kernel, wid, kernel.runtime.execute(lease), holder)
                        else:
                            await kernel.runtime.execute(lease)
                    holder['approvals'] = (await api.get('/api/approvals', headers=_headers())).json()
                    scope = TenantScope(client_id=settings.client_id, tenant_id='t1')
                    holder['left'] = [row['source'] for row in await KnowledgeStore(kernel.host.engine).own_sources(
                        INDEX, scope=scope, workspace_id=wid)]
    on_the_host(brain_client, scenario())
    return holder, products, actor, wid


def _build(holder, products, actor, wid):
    async def step(_):
        holder.setdefault('before_build', _draft(products, actor, wid))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + _draft(products, actor, wid).spec_hash})
    return step


def _card(holder):
    [approval] = holder['approvals']
    return json.loads(approval['description'])['card']


def test_a_document_the_person_removed_in_studio_leaves_the_draft_and_the_next_build_card_offers_the_agent_without_it(
        brain_api_db, brain_client, tmp_path):
    """The hand-off run: the designer deletes the document under the person's selection and asks for the build card. The draft
    no longer reads the document the moment its text is gone, so the card is offered at once, without it, and nothing is refused."""
    def script(holder, products, actor, wid):
        async def after_removal(_):
            text = results_of(holder['model'])[-1]           # untrusted data, in the platform's wrapper
            holder['removed'] = json.loads(text[text.index('{'):text.rindex('}') + 1])
            holder['after_removal'] = _draft(products, actor, wid)
            # the designer builds with the hash the removal told it, never one it read elsewhere
            return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': holder['removed']['removed']['build_hash']})

        async def done(_):
            holder['built'] = results_of(holder['model'])[-1]
            return Text('Removed. The build card is ready.')
        return ([ToolCall('remove_source', holder['asked']), after_removal, done],
                [('remove', HANDOFF, RULES)])

    holder, products, actor, wid = _journey(brain_api_db, brain_client, tmp_path, 'removal-workspaces', script)
    designed = holder['designed'].spec['capabilities']['retrieval']
    assert designed['pinned'] == [{'source': sid(wid, RULES), 'sha256': f'{1:064x}'}], 'the rules were pinned before the removal'
    assert holder['removed']['removed']['source_id'] == sid(wid, RULES) and holder['left'] == [CATALOGUE], 'its text is deleted'
    after = holder['after_removal']
    retrieval = after.spec['capabilities']['retrieval']
    assert retrieval['sources'] == [sid(wid, CATALOGUE)] and 'pinned' not in retrieval, retrieval
    assert after.knowledge_names == {sid(wid, CATALOGUE): CATALOGUE}
    assert holder['removed']['removed']['build_hash'] == 'sha256:' + after.spec_hash and 'no longer reads' in holder['removed']['removed']['draft']
    # the card waits for the person, so the run ends there; the code before this fix was refused and went on to its reply
    assert 'pinned-document-changed' not in holder.get('built', ''), holder['built']
    card = _card(holder)
    assert card['knowledge_sources'] == [CATALOGUE] and not card.get('pinned_knowledge'), card


def test_an_agent_already_stuck_after_a_removal_builds_at_its_next_turn_without_special_words(brain_api_db, brain_client, tmp_path):
    """The state the test copy is left in: the text deleted under the person's removal, the draft still pinning it (the code before
    this fix). At the next turn, whatever the person writes, the designer's call finds the draft without the removed document, and
    the build card is offered. The designer still holds the hash of the draft as it was, so its first build is told the current
    one (the platform's ordinary refusal of a stale hash) and its second call gets the card."""
    def script(holder, products, actor, wid):
        async def stuck(_):
            holder['stuck'] = _draft(products, actor, wid)
            return Text('Removed.')

        async def again(_):
            holder['told'] = told = results_of(holder['model'])[-1]
            current = re.search(r'its hash is (sha256:[0-9a-f]{64})', told)
            return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': current.group(1) if current else 'none'})

        async def done(_):
            holder['built'] = results_of(holder['model'])[-1]
            return Text('Something went wrong.')
        return ([ToolCall('remove_source', holder['asked']), stuck, _build(holder, products, actor, wid), again, done],
                [('remove', HANDOFF, RULES), ('next', 'Build it please', None)])

    holder, products, actor, wid = _journey(brain_api_db, brain_client, tmp_path, 'stuck-workspaces', script, hook=False)
    assert holder['left'] == [CATALOGUE]
    stuck = holder['stuck'].spec['capabilities']['retrieval']
    assert sid(wid, RULES) in stuck['sources'] and stuck['pinned'], 'the stuck state: the removed document still pinned'
    assert 'pinned-document-changed' not in holder['told'] + holder.get('built', ''), (holder['told'], holder.get('built'))
    assert _card(holder)['knowledge_sources'] == [CATALOGUE]
    assert sid(wid, RULES) not in _draft(products, actor, wid).spec['capabilities']['retrieval']['sources']


async def _self_test(kernel, wid, phase):
    """This workspace's self-test row as the evaluation journal keeps it (`cap_quality.evaluation_jobs`), at `phase`."""
    from sqlalchemy.dialects.postgresql import insert
    from agentogami.capabilities.quality.tables import evaluation_jobs, workspaces
    client = kernel.host.settings.client_id
    async with kernel.host.engine.begin() as conn:
        await conn.execute(insert(workspaces).values(client_id=client, tenant_id='t1', workspace_id=wid,
            owner_subject_id=_who(client).subject_id, revision=0, state='active').on_conflict_do_nothing())
        await conn.execute(insert(evaluation_jobs).values(client_id=client, tenant_id='t1', op_id=f'op-{wid}', workspace_id=wid,
            evaluation_id=f'ev-{wid}', idempotency_key=f'key-{wid}', digest='d', claim={'run_id': 'run-of-the-build',
            'schedule': []}, claim_sha256='h', revision=0, phase=phase).on_conflict_do_update(
            index_elements=['client_id', 'tenant_id', 'op_id'], set_={'phase': phase}))


def _removing_while_a_self_test_runs(*, finishes):
    """The removal's run, started while the built agent's self-test runs: it is watched until the removal has seen the open
    self-test twice (it is waiting), then the test finishes (`finishes`) or keeps running."""
    import asyncio

    async def during(kernel, wid, running, holder):
        real, seen = kernel.knowledge.self_tests, []

        async def watched(deps, workspace_id):
            seen.append(bool(await real(deps, workspace_id)))
            return await real(deps, workspace_id)
        kernel.knowledge.self_tests = watched
        await _self_test(kernel, wid, 'running')
        task = asyncio.ensure_future(running)
        for _ in range(2000):
            if seen.count(True) >= 2 or task.done():
                break
            await asyncio.sleep(0.005)
        scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
        holder['while_testing'] = [row['source'] for row in await KnowledgeStore(kernel.host.engine).own_sources(
            INDEX, scope=scope, workspace_id=wid)]
        if finishes:
            await _self_test(kernel, wid, 'completed')
        await task
    return during


def test_a_removal_confirmed_while_the_self_test_runs_waits_for_it_then_removes_the_document(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """the removal landed during version 4's self-test and 8 cases came back invalid. It now waits: the self-test reads
    the document to its end, and the document is removed when it has finished."""
    from agentogami.capabilities.knowledge import adapter
    monkeypatch.setattr(adapter, 'REMOVAL_POLL_S', 0.01)

    def script(holder, products, actor, wid):
        async def told(_):
            holder['told'] = results_of(holder['model'])[-1]
            return Text('Removed.')
        return [ToolCall('remove_source', holder['asked']), told], [('remove', HANDOFF, RULES)]

    holder, *_ = _journey(brain_api_db, brain_client, tmp_path, 'waiting-workspaces', script,
                          during=_removing_while_a_self_test_runs(finishes=True))
    assert holder['while_testing'] == [RULES, CATALOGUE], 'the self-test still reads the document while it runs'
    assert '"removed"' in holder['told'] and holder['left'] == [CATALOGUE], holder['told']


def test_a_self_test_that_shows_no_progress_does_not_hold_the_removal_back(brain_api_db, brain_client, tmp_path, monkeypatch):
    """A self-test that waits for a slot or is stuck (no case finishes) is not waited for: the person's removal is never refused
    or held for long by a test."""
    from agentogami.capabilities.knowledge import adapter
    monkeypatch.setattr(adapter, 'REMOVAL_POLL_S', 0.01)
    monkeypatch.setattr(adapter, 'REMOVAL_STALL_S', 0.2)

    def script(holder, products, actor, wid):
        async def told(_):
            holder['told'] = results_of(holder['model'])[-1]
            holder['draft'] = _draft(products, actor, wid)
            return Text('Removed.')
        return [ToolCall('remove_source', holder['asked']), told], [('remove', HANDOFF, RULES)]

    holder, products, actor, wid = _journey(brain_api_db, brain_client, tmp_path, 'stalled-workspaces', script,
                                            during=_removing_while_a_self_test_runs(finishes=False))
    assert holder['while_testing'] == [RULES, CATALOGUE], 'it waited while the test could still move'
    assert '"removed"' in holder['told'] and holder['left'] == [CATALOGUE], holder['told']
    assert holder['draft'].spec['capabilities']['retrieval']['sources'] == [sid(wid, CATALOGUE)]
