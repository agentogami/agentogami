"""Item 10 of the brain build list: a built agent with knowledge search is shown the map of its library on every request.

The production host (real kernel, run loop, pgvector store, the real composer and its request tail); the model is the offline census
transport, so what the agent was sent is read from the request it made. What is proved:

- the card is in the request's tail (layer 7), after the history, never in the system prompt (the spec and its hash do not change
  when a document is added, and the next request lists the new document);
- attacks: another workspace's document, and a document of the same workspace that is not on the agent's list, are never on it;
- an agent without knowledge search gets no card, however many documents its workspace holds.
"""
import json

import pytest
from sqlalchemy import select

from test_api import api_db, no_network, on_the_host  # noqa: F401
from test_knowledge_production_wiring import DIMENSIONS, INDEX, execute, knowledge_rig, start_turn
from test_knowledge_scope import second_workspace, vector
from wiring_harness import edit_yaml

from agentogami.capabilities.knowledge.ingest import chunk_document
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, selected_source_id
from agentogami.contracts import TenantScope
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres


def source_id(wid, name):
    return selected_source_id({'kind': 'document', 'workspace_id': wid}, name)


async def put(engine, scope, wid, name, *, create=False):
    store = KnowledgeStore(engine)
    if create:
        await store.create_index(INDEX, scope=scope, model_id='embed-test', dimensions=DIMENSIONS)
    chunks = [KnowledgeChunk(f'{source_id(wid, name)[:16]}-{n}', body, vector())
              for n, body in enumerate(chunk_document(name, f'The text of {name}.'), 1)]
    await store.replace_source(INDEX, source_id(wid, name), scope=scope, kind='document', source=name,
                               content_sha256='7' * 64, chunks=chunks, workspace_id=wid)


def system_and_tail(request):
    """(the system prompt, the text blocks of the last message: where the request tail's layer 7 rides)."""
    body = json.loads(request.body)
    system = json.dumps(body.get('system'), ensure_ascii=False)
    last = body['messages'][-1]['content']
    tail = '\n'.join(block['text'] for block in (last if isinstance(last, list) else [{'text': last}])
                     if isinstance(block, dict) and block.get('type', 'text') == 'text')
    return system, tail


def test_the_card_lists_the_workspaces_documents_in_layer_7_and_the_spec_hash_stays_when_one_is_added(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('retrieval',), audience='internal')
    seen = {}

    async def scenario():
        model = CensusTransport('anthropic', [Text('one'), Text('two')])
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            other = second_workspace(tmp_path, kernel.host.settings.client_id)
            await put(kernel.host.engine, scope, wid, 'Leave policy.md', create=True)
            await put(kernel.host.engine, scope, wid, 'Price list.csv')
            await put(kernel.host.engine, scope, other, 'Other workspace secrets.md')
            first = await start_turn(api, wid, 'card-1')
            await execute(kernel)
            await put(kernel.host.engine, scope, wid, 'Opening hours.md')
            second = await start_turn(api, wid, 'card-2')
            await execute(kernel)
            async with kernel.host.engine.connect() as conn:
                seen['hashes'] = dict((await conn.execute(select(tables.runs.c.run_id, tables.runs.c.spec_hash).where(
                    tables.runs.c.run_id.in_([first, second])))).all())
            seen['runs'] = first, second
        seen['requests'] = [system_and_tail(request) for request in model.requests]
    on_the_host(root, scenario())
    (system_1, tail_1), (system_2, tail_2) = seen['requests']
    assert '<knowledge_library documents="2">' in tail_1, tail_1[-800:]
    assert 'name="Leave policy.md"' in tail_1 and 'name="Price list.csv"' in tail_1
    assert 'Opening hours.md' not in tail_1
    assert 'Other workspace secrets' not in tail_1 + tail_2, 'another workspace never shows on the card'
    assert '<knowledge_library documents="3">' in tail_2 and 'name="Opening hours.md"' in tail_2
    assert 'knowledge_library' not in system_1 + system_2, 'the card is per-request text, never the system prompt'
    assert system_1 == system_2, 'adding a document changes no byte of the prompt prefix'
    first, second = seen['runs']
    assert seen['hashes'][first] == seen['hashes'][second], 'the build hash does not move when a document is added'


def test_a_customer_agent_sees_only_the_documents_on_its_own_list(api_db, tmp_path):
    """Attack: the staff wages document sits in the same workspace but is not on this agent's list; another agent (the staff one) may
    read it, this one is never told it exists."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('retrieval',), audience='customer')

    def listed(raw):
        raw['capabilities']['retrieval']['sources'] = [source_id(wid, 'Menu.md')]
    edit_yaml(root / 'agent.yaml', listed)
    seen = {}

    async def scenario():
        model = CensusTransport('anthropic', [Text('hello')])
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            await put(kernel.host.engine, scope, wid, 'Menu.md', create=True)
            await put(kernel.host.engine, scope, wid, 'Staff wages.md')
            await start_turn(api, wid, 'customer-card')
            await execute(kernel)
        seen['tail'] = system_and_tail(model.requests[0])[1]
    on_the_host(root, scenario())
    assert '<knowledge_library documents="1">' in seen['tail'] and 'name="Menu.md"' in seen['tail']
    assert 'Staff wages' not in seen['tail']


def test_an_agent_without_knowledge_search_gets_no_card(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge',), audience='internal')
    seen = {}

    async def scenario():
        model = CensusTransport('anthropic', [Text('hello')])
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            await put(kernel.host.engine, scope, wid, 'Menu.md', create=True)
            await start_turn(api, wid, 'no-card')
            await execute(kernel)
        seen['request'] = system_and_tail(model.requests[0])
    on_the_host(root, scenario())
    assert 'knowledge_library' not in seen['request'][0] + seen['request'][1]
