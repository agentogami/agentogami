"""P70 through the production host: a client replaces and removes its own knowledge file.

Real kernel, routes, run loop, pgvector store and governed embedding role (test_knowledge_production_wiring's rig; the model
and the embedding provider are one offline transport). The client's routes issue the selections; the designer run's
`ingest_document` (with `replaces`) and `remove_source` consume them. Another workspace's file of the same name is never
touched, and a removal nobody selected is refused.
Evidence: ~/agentogami-temp/e2e-golden/08-synthetic/S6/run-1/README.md (finding 3).
"""
import json

import pytest

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_knowledge_production_wiring import INDEX, execute, knowledge_rig, last_tool_text, start_turn, untrusted_json
from test_knowledge_scope import owned_chunks, second_workspace, source_ids, upload_and_ingest

from agentogami.contracts import GuardViolation, TenantScope
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres

OURS_V1 = '# Hours\n\nWe open at nine every morning.'
OURS_V2 = '# Hours\n\nWe open at ten every morning.'
THEIRS = '# Hours\n\nAnother agent opens at noon.'


async def issue(api, wid, key, path, body):
    """A run of the designer chat plus the client's selection for it (the host issues it, never the model)."""
    run_id = await start_turn(api, wid, key)
    return run_id, await api.post(path, headers=ALICE, json={'index': INDEX, 'run_id': run_id, **body})


def test_a_client_replaces_and_removes_its_own_file_and_nobody_elses(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    jobs = [{}, {}, {}, {}, {}]
    seen = {}
    script = []
    for tool in ('ingest_document', 'ingest_document', 'ingest_document', 'remove_source'):
        script += [ToolCall(tool, jobs[len(script) // 2]), Text('Done')]
    model = CensusTransport('anthropic', script)

    async def scenario():
        async with serve(model) as (api, kernel, wire):
            other = second_workspace(tmp_path, kernel.host.settings.client_id)
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            # 1-2. the same file name in two workspaces of one tenant: two sources
            for number, (workspace, text) in enumerate(((wid, OURS_V1), (other, THEIRS))):
                artifact = await upload_and_ingest(api, kernel, workspace, 'hours.md', text, 'x')
                run_id, ticked = await issue(api, workspace, f'ingest-{number}', '/api/knowledge/selections/documents',
                                             {'artifact_id': artifact})
                assert ticked.status_code == 200, ticked.text
                jobs[number].update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
                await execute(kernel)
            seen['before'] = await owned_chunks(kernel, scope, wid), await owned_chunks(kernel, scope, other)
            ours, theirs = (await source_ids(kernel, scope, wid))['hours.md'], (await source_ids(kernel, scope, other))['hours.md']
            # 3. the weekly refresh: the new file replaces the old one of the same name, in this workspace only
            artifact = await upload_and_ingest(api, kernel, wid, 'hours.md', OURS_V2, 'y')
            _, ticked = await issue(api, wid, 'replace', '/api/knowledge/selections/documents',
                                    {'artifact_id': artifact, 'replaces': 'hours.md'})
            assert ticked.status_code == 200, ticked.text
            jobs[2].update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
            await execute(kernel)
            replaced = json.loads(untrusted_json(last_tool_text(model)))
            seen['replaced'] = replaced
            seen['after_replace'] = await owned_chunks(kernel, scope, wid), await owned_chunks(kernel, scope, other)
            seen['ids'] = ours, await source_ids(kernel, scope, wid), theirs
            # 4. the client removes its file; the designer's tool deletes exactly that. First, what it cannot select: the other
            # workspace's file (by id), a name nobody has, and another person's run
            run_id = await start_turn(api, wid, 'remove')
            async def removal_of(source, who=ALICE):
                return await api.post('/api/knowledge/selections/removals', headers=who,
                    json={'index': INDEX, 'run_id': run_id, 'source': source})
            seen['foreign_id'] = (await removal_of(theirs)).status_code
            seen['unknown'] = (await removal_of('nope.md')).status_code
            seen['other_person'] = (await removal_of('hours.md', BOB)).status_code
            removal = await removal_of('hours.md')
            assert removal.status_code == 200, removal.text
            jobs[3].update(index=INDEX, selection=removal.json()['job_id'], source_id=ours)
            await execute(kernel)
            seen['removed'] = json.loads(untrusted_json(last_tool_text(model)))
            seen['after_remove'] = await owned_chunks(kernel, scope, wid), await owned_chunks(kernel, scope, other)
            seen['sources_after'] = await source_ids(kernel, scope, wid), await source_ids(kernel, scope, other)
    on_the_host(root, scenario())
    (ours_before, theirs_before) = seen['before']
    # replace: the same source, new chunk ids, the other workspace untouched
    ours, ids, theirs = seen['ids']
    assert ids == {'hours.md': ours} and set(ours_before['hours.md']).isdisjoint(seen['after_replace'][0]['hours.md'])
    assert seen['after_replace'][1] == theirs_before
    assert seen['replaced']['state'] == 'complete' and seen['replaced']['replaced'] == 'hours.md'
    # nothing foreign or unknown could be selected, whoever asked
    assert seen['foreign_id'] == 403 and seen['unknown'] == 403 and seen['other_person'] == 404
    # remove: this workspace's file and chunks are gone, the other workspace's file stands
    assert seen['removed']['state'] == 'complete' and seen['removed']['removed']['chunks'] == 1
    assert seen['after_remove'][0] == {} and seen['after_remove'][1] == theirs_before
    assert seen['sources_after'] == ({}, {'hours.md': theirs})


@pytest.mark.parametrize('forgery', ['invented-selection', 'a-reading-selection'])
def test_a_removal_the_model_asks_for_without_the_clients_selection_deletes_nothing(api_db, tmp_path, forgery):
    """The model invents a selection id, or reuses the reading's: neither is a removal the client chose."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    asked = {}
    model = CensusTransport('anthropic', [ToolCall('ingest_document', asked), Text('Indexed'),
                                          ToolCall('remove_source', asked), Text('Removed')])
    seen = {}

    async def scenario():
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            artifact = await upload_and_ingest(api, kernel, wid, 'hours.md', OURS_V1, 'x')
            _, ticked = await issue(api, wid, 'ingest', '/api/knowledge/selections/documents', {'artifact_id': artifact})
            asked.update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
            await execute(kernel)
            [ours] = (await source_ids(kernel, scope, wid)).values()
            reading = ticked.json()['job_id']
            asked.clear()
            asked.update(index=INDEX, selection='a' * 32 if forgery == 'invented-selection' else reading, source_id=ours)
            await start_turn(api, wid, 'forged')
            with pytest.raises(GuardViolation, match='client selection'):
                await execute(kernel)
            seen['after'] = await owned_chunks(kernel, scope, wid)
    on_the_host(root, scenario())
    assert list(seen['after']) == ['hours.md']


def test_the_studio_lists_what_the_agent_has_read_by_name_to_its_owner_only(api_db, tmp_path):
    """The Remove button's list (P70): GET .../designer/knowledge names this workspace's own sources, by id, kind and name, in
    the index the host reports; another workspace's file of the same name is not there, a stranger is refused, and an agent that
    has read nothing lists nothing. No text, hash or chunk is returned."""
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    jobs = [{}, {}]
    model = CensusTransport('anthropic', [ToolCall('ingest_document', jobs[0]), Text('Done'), ToolCall('ingest_document', jobs[1]), Text('Done')])
    seen = {}

    async def scenario():
        async with serve(model) as (api, kernel, wire):
            other = second_workspace(tmp_path, kernel.host.settings.client_id)
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
            seen['empty'] = (await api.get(f'/api/workspaces/{wid}/designer/knowledge', headers=ALICE)).json()
            index = seen['empty']['index']
            for number, (workspace, text) in enumerate(((wid, OURS_V1), (other, THEIRS))):
                artifact = await upload_and_ingest(api, kernel, workspace, 'hours.md', text, 'x')
                run_id, ticked = await issue(api, workspace, f'ingest-{number}', '/api/knowledge/selections/documents',
                                             {'artifact_id': artifact, 'index': index})
                assert ticked.status_code == 200, ticked.text
                jobs[number].update(index=index, selection=ticked.json()['job_id'], artifact_id=artifact)
                await execute(kernel)
            listed = await api.get(f'/api/workspaces/{wid}/designer/knowledge', headers=ALICE)
            seen['listed'] = listed.status_code, listed.json()
            seen['ids'] = await source_ids(kernel, scope, wid)
            seen['stranger'] = (await api.get(f'/api/workspaces/{wid}/designer/knowledge', headers=BOB)).status_code
    on_the_host(root, scenario())
    assert seen['empty']['sources'] == []
    status, body = seen['listed']
    assert status == 200 and list(body['sources']) == [{'source_id': seen['ids']['hours.md'], 'kind': 'document', 'source': 'hours.md', 'index': seen['empty']['index'], 'summary': None, 'ready': True, 'ocr': None, 'corrected_at': None}]
    assert [job['state'] for job in body['jobs']] == ['complete']
    assert seen['stranger'] in (403, 404)
