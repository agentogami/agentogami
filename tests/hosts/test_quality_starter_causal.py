"""04.98 causal guard tests found by plant checks: stored claim identity, fresh target
principal and routed-runtime ownership. The provider is the only fake; claims, runs,
leases and routing are the actual writers. Hermes@0a374d167 kanban_db_dispatch.py:dispatch_once
re-reads claim state before launching; reference@bc909070 chat_run_manager.py:start_run rechecks ownership."""
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_client
from test_api import no_network
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture, _published
from test_quality_starter_review import brain_api_db, _empty_case
from agentogami.contracts import GuardViolation
from agentogami.hosts.task_start_schema import starts
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_quality_causal_pending_claim_tamper_is_refused_by_the_bound_host(brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        from agentogami.hosts.task_starter import _digest
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    async def crash(claim):
                        raise OSError('crash after the claim commit, before root admission')
                    with monkeypatch.context() as patch:
                        patch.setattr(case.target.runtime, '_start_task', crash)
                        with pytest.raises(OSError, match='crash after'):
                            await case.start()
                    async with kernel.host.engine.begin() as conn:
                        row = dict((await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).mappings().one())
                        assert row['status'] == 'pending'
                        # Keep the fingerprint internally valid so only the bound
                        # host's frozen-case comparison can refuse the replay.
                        row['input'] = 'TAMPERED CASE INPUT'
                        frozen = {key: value for key, value in row.items() if key not in
                            {'fingerprint', 'retired_by', 'retired_at', 'retirement_reason'}}
                        await conn.execute(update(starts).where(starts.c.request_key == row['request_key']).values(
                            input=row['input'], fingerprint=_digest(frozen)))
                    with pytest.raises(GuardViolation, match='differs from frozen case'):
                        await case.start()
            assert not model.requests
    run_async(scenario())


@pytest.mark.postgres
def test_quality_causal_target_principal_is_read_fresh_before_any_allocation(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    actual, narrowed = case.target_authority, []
                    class Authority:
                        async def current(self, *args):
                            current = await actual.current(*args)
                            if not narrowed:
                                return current
                            scopes = frozenset(sorted(current.principal.scopes)[1:])
                            return replace(current, principal=current.principal.model_copy(update={'scopes': scopes}))
                    case.target_authority = Authority()
                    narrowed.append(1)
                    with pytest.raises(GuardViolation, match='target (authority|principal) changed'):
                        await case.start()
                    await _empty_case(kernel, job)
                    narrowed.clear()
                    run_id = await case.start()
                    await case.target.runtime.cancel(run_id, case.principal)
            assert not model.requests
    run_async(scenario())


@pytest.mark.postgres
def test_quality_causal_ordinary_host_and_its_routed_runtime_cannot_take_an_evaluation_lease(
        brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', [Text('Never requested')])
    async def scenario():
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=model) as http:
                async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                    run_id = await case.start()
                    assert await kernel.runtime.claim('ordinary-production-worker', 1) == []
                    [lease] = await case.target.runtime.claim('evaluation-worker', 1)
                    assert lease.run_id == run_id
                    # The ordinary host routes the persisted target spec to its own
                    # per-spec runtime; that runtime must carry the same ownership.
                    with pytest.raises(GuardViolation, match='belongs to another host'):
                        await kernel.runtime.execute(lease)
                    await case.target.runtime.release(lease)
                    await case.target.runtime.cancel(run_id, case.principal)
            assert not model.requests
    run_async(scenario())
