"""What a self-test reads while it holds the client's task lock does not grow with the conversation or with the test set.

The starter proves the source of a test the platform or the Tests page started by verifying the owner's whole conversation. It did so at
every step of every question, one run at a time, inside units that hold the client's `task-controls` lock. After a long conversation, beside
an open page, the lock was held for more than the 2 s its waiters give it: claims were refused busy and questions got no grade. Each case
of the set was another read of its own under the same lock.
"""
import asyncio

import httpx
import pytest
from sqlalchemy import event, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_quality_evaluation_route import _fixture, _jobs, _post, _published
from test_selftest_evicted import _script
from agentogami.contracts import GuardViolation
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


async def _statements(kernel, read):
    """How many statements `read()` sends. Only its own task's: the host's background work uses the same engine at any moment."""
    seen, engine, task = [], kernel.host.engine.sync_engine, asyncio.current_task()

    def sent(conn, cursor, statement, *_):
        if asyncio.current_task() is task:
            seen.append(statement)
    event.listen(engine, 'before_cursor_execute', sent)
    try:
        await read()
    finally:
        event.remove(engine, 'before_cursor_execute', sent)
    return len(seen)


@pytest.mark.postgres
def test_a_long_conversation_adds_no_read_to_a_self_tests_steps(brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.kernel.runtime import workspace_reads
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)[:-2], *[Text('Noted.')] * 6])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'lock-work')
            assert (await _post(api, wid, 'lock-work-1')).status_code == 202
            [job] = await _jobs(kernel, wid)
            owner = _who(settings.client_id)

            async def measured():
                """(statements of the first proof of the conversation, of one more step of the same question)"""
                async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http:
                    async with QualityCaseStarter(kernel, job, products=products).open(http_client=http) as case:
                        async def proof():
                            async with kernel.host.units(scope_of(owner)) as uow:
                                found = await workspace_reads.verified_workspace(uow, await uow.runs.get(job.claim.run_id))
                                assert found.workspace_id == wid

                        async def step():
                            async with case._build_read(), case.target.host.units(scope_of(case.principal)) as uow:
                                await case.current(uow)
                        return await _statements(kernel, proof), await _statements(kernel, step)
            short = await measured()
            assert min(short) > 0, 'the count sees the reads'
            for number in range(6):
                await _turn(api, kernel, wid, f'talk-{number}')
            assert await measured() == short, 'six more turns, and not one more read'

            # the attack: a conversation whose provenance does not hold starts no question; the proof is made once, never left out
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(tables.run_requests).where(tables.run_requests.c.run_id == job.claim.run_id)
                    .values(fingerprint='tampered'))
            with pytest.raises(GuardViolation):
                await measured()
    run_async(scenario())


@pytest.mark.postgres
def test_the_approved_set_is_two_reads_whatever_its_size_and_a_changed_case_is_refused(brain_api_db, brain_client, tmp_path):
    from agentogami.capabilities.quality.store import _approved_set
    from agentogami.capabilities.quality.tables import versions
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    script = _script(products, wid, shared, settings)[:-2]
    for call in script:
        payload = getattr(call, 'args', {}).get('payload', {})
        if 'cases' in payload:
            payload['cases'] = [{**payload['cases'][0], 'input': question} for question in ('What is the status?', 'And now?', 'Is it done?')]
    source = CensusTransport('anthropic', script)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _published(api, kernel, wid, 'set-reads')
            assert (await _post(api, wid, 'set-reads-1')).status_code == 202
            [job] = await _jobs(kernel, wid)
            request = job.claim.request
            found = []

            async def read():
                async with kernel.host.engine.connect() as conn:
                    found.append(await _approved_set(conn, job.claim.scope, request.set_version, request.set_sha256))
            assert await _statements(kernel, read) == 2
            [kept] = found
            assert {case.input for case in kept.cases} >= {'What is the status?', 'And now?', 'Is it done?'}
            for changes in ({'state': 'retired'}, {'state': 'approved', 'payload': {'changed': True}}):
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(update(versions).where(versions.c.kind == 'case',
                        versions.c.version_id == kept.manifest.cases[-1].version_id).values(**changes))
                with pytest.raises(GuardViolation, match='approved quality set is unavailable'):
                    await read()
    run_async(scenario())
