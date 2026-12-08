"""P69 through the production host: a catalog CSV's internal columns never reach the served agent's knowledge.

Real kernel, routes, run loop, pgvector store and governed embedding role (test_knowledge_production_wiring's rig; the
model and the embedding provider are one offline transport). The client's upload card marks `cost_price` and `Supplier`
internal; the designer run ingests the document with that selection; the embedding wire, the chunks, the sources, the
tool's result and a later search carry none of the private columns.
Evidence: ~/agentogami-temp/e2e-golden/08-synthetic/S6/run-1/README.md (GAP 1).
"""
import json

import pytest
from sqlalchemy import select

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_knowledge_production_wiring import (INDEX, execute, knowledge_rig, last_tool_text, passages_of, start_turn,
                                              untrusted_json)

from agentogami.capabilities.knowledge.store import chunk_rows, sources
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres

CATALOG = (
    "SKU,Name,Price,cost_price,Supplier,Notes\n"
    "PE-1001,Single-pole switch,185000,121000,Tehran Supply Co,\n"
    "PE-1002,Earthed socket,212000,140000,Nurtak Iran,ok\n"
)
PRIVATE = ("cost_price", "Supplier", "121000", "140000", "Tehran Supply", "Nurtak Iran")


def no_private(value):
    text = json.dumps(value, ensure_ascii=False, default=str)
    for private in PRIVATE:
        assert private not in text, private


def test_internal_columns_marked_on_the_upload_card_reach_no_chunk_embedding_result_or_search(api_db, tmp_path):
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=('knowledge', 'retrieval'))
    seen = {}

    async def scenario():
        job = {}
        ingest = CensusTransport('anthropic', [ToolCall('ingest_document', job), Text('Indexed')])
        async with serve(ingest) as (api, kernel, wire):
            upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=ALICE,
                                    files=[('files', ('catalog.csv', CATALOG.encode(), 'text/csv'))])
            assert upload.status_code == 201, upload.text
            artifact = upload.json()[0]['artifact_ref']
            run_id = await start_turn(api, wid, 'catalog')
            ticked = await api.post('/api/knowledge/selections/documents', headers=ALICE, json={
                'index': INDEX, 'run_id': run_id, 'artifact_id': artifact, 'internal_columns': ['COST_PRICE', ' supplier']})
            assert ticked.status_code == 200, ticked.text
            job.update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
            await execute(kernel)
            seen['result'] = json.loads(untrusted_json(last_tool_text(ingest)))
            seen['embedded'] = wire.embedded
            async with kernel.host.engine.connect() as conn:
                seen['chunks'] = [dict(row) for row in (await conn.execute(select(chunk_rows.c.text))).mappings()]
                seen['sources'] = [dict(row) for row in (await conn.execute(select(sources))).mappings()]
        search = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': 'Single-pole switch', 'top_k': 5}), Text('Found')])
        async with serve(search) as (api, kernel, wire):
            await start_turn(api, wid, 'search')
            await execute(kernel)
            seen['search'] = last_tool_text(search)
            seen['passages'] = passages_of(search)
    on_the_host(root, scenario())
    result = seen['result']
    assert result['state'] == 'complete' and result['pages_skipped'] == []
    assert result['internal_columns'] == ['COST_PRICE', 'supplier']        # the tool tells the brain which names were cut
    no_private({key: value for key, value in result.items() if key != 'internal_columns'})
    assert seen['embedded'] and 'Single-pole switch' in json.dumps(seen['embedded'])
    no_private(seen['embedded'])
    no_private(seen['chunks'])
    no_private(seen['sources'])
    assert 'Single-pole switch' in seen['search'] and seen['passages']
    no_private(seen['search'])
