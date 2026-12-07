import asyncio
import json
import pytest
from test_memory_folders import _memory_harness, _run
from test_memory_index import _blocks

@pytest.mark.postgres
def test_revocation_during_client_volatile_cannot_deliver_loaded_memory(pg_schema, tmp_path, monkeypatch):
    from agentogami.kernel.context.tail import VolatileStateFailed
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    calls = []
    async def client_volatile(identity, messages):
        calls.append('client')
        await asyncio.sleep(0)
        p = identity.principal
        state['revoked'] = {(p.client_id, p.tenant_id, p.subject_id)}
        return 'Client phase: interview'
    monkeypatch.setattr('agentogami.kernel.compose.composer.collect_volatile',
        lambda *args, **kwargs: client_volatile)
    async def scenario(kernel):
        state['kernel'] = kernel
        store.memory_commit(harness.principal, 'user', 'MEMORY.md', 'PRIVATE INDEX BEFORE REVOCATION',
            expected_version=None, key='race-source', run_id='source', check=lambda: None)
        observed = None
        try:
            await _run(harness, kernel, (), session='revocation-after-index')
        except VolatileStateFailed as error:
            observed = error
        bodies = [json.loads(sent.body) for transport in harness._transports.values() for sent in transport.requests]
        blocks = [block for body in bodies for block in _blocks(body)]
        print('RACE_WITNESS=' + json.dumps({'client_calls': calls, 'provider_requests': len(bodies),
            'private_index_delivered': any('PRIVATE INDEX BEFORE REVOCATION' in b for b in blocks),
            'specific_refusal': None if observed is None else str(observed)}), flush=True)
        assert calls == ['client'], 'the later client callback must execute exactly once'
        assert observed is not None and 'GuardViolation' in str(observed), 'required context must refuse current membership loss'
        assert bodies == [], 'no provider call may deliver the revoked index'
    harness._drive(scenario)
