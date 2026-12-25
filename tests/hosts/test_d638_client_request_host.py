"""on the real host: the brain's stage_quality_set gets the platform's case from the client's own words, the approval binds it,
the brain cannot stage one itself, and only the client's retire card drops it.

The designer is scripted (CensusTransport) and so is the judge's reply to the writer's one request (`QualityCriticRunner._ask`); the
writer's governed run is the real one (review 1 (1): a stub of `ClientRequestWriter.run` hid that the build's improvement task did
not exist yet at its first staging, so the writer never ran); the reads are the host's own: the person's messages of the design conversation
from the run rows, the committed build's improvement task, the workspace ledger, the case versions. Postgres, offline.
"""
import hashlib
import json
from dataclasses import replace

import httpx

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import BUILD_CONTENT, approve_card, build_call, built, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import draft_key
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.hosts import quality_client_requests, quality_critic_run
from agentogami.testing.census.models import CensusTransport, Error, Text, ToolCall
from agentogami.testing.db import run_async

ASK = 'Sometimes we only need the first email for one named lead, without waiting for a whole batch.'
QUESTION = 'Please write the first email for Priya Shah at Brightwell.'


async def _say(api, kernel, wid, key, text):
    result = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': text, 'request_key': key})
    assert result.status_code == 202, result.text
    [lease] = await kernel.runtime.claim('d638-' + key, 1)
    await kernel.runtime.execute(lease)
    return lease.run_id


@pytest.mark.postgres
def test_the_staged_set_holds_the_clients_request_case_the_brain_cannot_forge_it_and_only_the_client_retires_it(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    # the owner as production's deploy file has them: a build's host-made tasks run under tasks.write or workspace.evaluate
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write'), 'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client': (*client.spec.policy.roles['client'], 'workspace.evaluate')}})}))
    wid = products.create(_who(settings.client_id))
    briefs = []

    async def scripted(self, deps, child, model):
        briefs.append((self.task_id, child.brief))
        return json.dumps({'cases': [{'for': 'assistant', 'quote': ASK, 'question': QUESTION, 'request': f'Does what the client asked: "{ASK}"', 'criteria': ['Gives the email itself.']}]})
    monkeypatch.setattr(quality_critic_run.QualityCriticRunner, '_ask', scripted)
    # a build made before review 1's fix: the build made no improvement task, so the first staging waits ("not yet")
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination

    async def no_task(self, action, receipt):
        return None
    monkeypatch.setattr(_KernelBuildDestination, '_improvement_task', no_task)
    shared = {}

    def by_sha(tool, name, revision=0, **extra):
        async def call(_):
            async with shared['kernel'].host.engine.connect() as conn:
                row = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', name)))).mappings().one()
            shared[name] = row
            return ToolCall(tool, {'workspace_id': wid, 'draft_id': name, 'expected_revision': revision, 'sha256': row['sha256'],
                                   **extra})
        return call

    async def retire(_):
        return ToolCall('transition_quality_case', {'workspace_id': wid, 'version_id': shared['platform_id'], 'state': 'retired'})
    forged = {**CASE, 'input': 'Is batch 1 approved?', 'source': 'client_request', 'quote': ASK}
    base = {'workspace_id': wid, 'expected_revision': None}
    model = CensusTransport('anthropic', [Text('Noted'), build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {**base, 'draft_id': 'early', 'payload': {'cases': [CASE], 'settings': {}}}), Text('Early'),
        ToolCall('stage_quality_set', {**base, 'draft_id': 'one', 'payload': {'cases': [CASE], 'settings': {}}}), Text('Staged'),
        ToolCall('stage_quality_set', {**base, 'draft_id': 'forged', 'payload': {'cases': [CASE, forged], 'settings': {}}}),
        Text('Refused'),
        ToolCall('stage_quality_set', {**base, 'draft_id': 'blank', 'payload': {'cases': [
            {**CASE, 'input': 'Is the [item] in stock?'}], 'settings': {}}}), Text('Blank'),
        by_sha('approve_quality_set', 'one'), Text('Published'),
        retire, Text('Asked'),
        ToolCall('stage_quality_set', {**base, 'draft_id': 'two', 'payload': {'cases': [], 'settings': {}}}), Text('Restaged')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await _say(api, kernel, wid, 'ask', ASK)
            build = await built(api, kernel, wid, 'd638-build')
            from agentogami.hosts.build_approval import committed_build_keys
            from agentogami.hosts.improvement_task import MAX_ROUNDS, committed_improvement_task, improvement_fact, improvement_task
            from agentogami.hosts.task_schema import tasks
            from agentogami.kernel.policy import scope_of
            who = _who(settings.client_id)
            # review 1 (1), a build from before the fix: until the self-test admission made its improvement task, a staging runs no writer and records
            # nothing ("not yet"), so the next staging tries again (before: a refusal recorded for the build, never retried)
            await _turn(api, kernel, wid, 'd638-early')
            receipt = json.loads(_results(model)[-1]['content'][0]['text'])
            assert receipt['client_request_cases']['in_draft'] == 0 and briefs == []
            assert quality_client_requests._events(products.owned(who, wid), wid) == []
            # the self-test admission's own call (quality_evaluation._admission): the same approval and card cap
            manifest = committed_build_keys(products, who, wid, client_root=kernel.client.root)[1]
            async with kernel.host.units(scope_of(who)) as uow:
                made = await improvement_task(uow, await uow.runs.get(build['run_id']), build['approval_id'],
                                              spend_limit=manifest['self_test_cap']['amount'])
            assert made == await committed_improvement_task(kernel, products, who, wid, authority=kernel.composer._authority)
            await _turn(api, kernel, wid, 'd638-stage')
            staged = json.dumps(_results(model)[-1])
            [(task, brief)] = briefs
            assert task == made
            # review 1 (2): the writer's claim is no round of the loop, and the task holds the loop's rounds whole (and the
            # writer's two claims, its request and one retry)
            from agentogami.hosts.improvement_task import LOOK_CLAIMS, WRITER_CLAIMS
            async with kernel.host.engine.connect() as conn:
                assert await improvement_fact(conn, scope_of(who), task) == (task, 0, MAX_ROUNDS)
                assert (await conn.execute(select(tasks.c.max_runs).where(tasks.c.task_id == task))).scalar_one() == MAX_ROUNDS + WRITER_CLAIMS + LOOK_CLAIMS   # And the second looks'
            assert ASK in brief.payload, 'the writer read the person\'s own message from the run rows'
            assert 'Answer the supplied case.' not in brief.payload and 'Review the design' in brief.payload
            receipt = json.loads(_results(model)[-1]['content'][0]['text'])
            assert receipt['client_request_cases']['in_draft'] == 1, staged
            await _turn(api, kernel, wid, 'd638-forged')
            assert 'client_request_platform_only' in json.dumps(_results(model)[-1])
            # a question that leaves a blank: refused with what to do, nothing stored, the refusal in the engine's own record
            asked = await _turn(api, kernel, wid, 'd638-blank')
            refused = json.loads(_results(model)[-1]['content'][0]['text'])
            assert refused['code'] == 'blank_in_question' and 'cases[0] asks with the blank [item]' in refused['error'], refused
            from agentogami.kernel.state import tables
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(drafts.c.sha256).where(drafts.c.draft_key == draft_key(wid, 'set', 'blank')))).all() == []
                [row] = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == asked))).mappings()
            assert row['tool'] == 'stage_quality_set' and row['status'] == 'failed', dict(row)
            await _turn(api, kernel, wid, 'd638-approve')
            held = shared['one']['payload']['cases']
            [platform] = [case for case in held if case['source'] == 'client_request']
            assert platform['quote'] == ASK and platform['input'] == QUESTION
            shared['platform_id'] = digest(platform)
            async with kernel.host.engine.connect() as conn:
                state = (await conn.execute(select(versions.c.state).where(versions.c.workspace_id == wid,
                    versions.c.kind == 'case', versions.c.version_id == shared['platform_id']))).scalar_one()
            assert state == 'approved', 'the approval of the draft by its sha256 published the platform case with it'
            # the Next move's fact: a failed platform case is quoted from its stored version, never from the brain's words
            from agentogami.hosts.brain import client_request_unmet
            row = {'id': shared['platform_id'], 'source': 'client_request', 'result': 'failed', 'name': QUESTION}
            assert await client_request_unmet(kernel, _who(settings.client_id), wid, [row]) == ASK
            assert await client_request_unmet(kernel, _who(settings.client_id), wid, [{**row, 'result': 'passed'}]) is None
            # The same read names a case the check could not decide, only when asked for that outcome
            undecided = {**row, 'result': 'indeterminate'}
            assert await client_request_unmet(kernel, _who(settings.client_id), wid, [undecided]) is None
            assert await client_request_unmet(kernel, _who(settings.client_id), wid, [undecided], outcome='undecided') == ASK
            assert await client_request_unmet(kernel, _who(settings.client_id), wid, [row], outcome='undecided') is None
            run = await _turn(api, kernel, wid, 'd638-retire')
            card = await approve_card(api, kernel, run, 'd638-retire-card')
            # the client decides seeing the question, what happens to it in one plain sentence and, for a case from their own words, the
            # quote (it was "Updating a test question" and nothing else; the bound states stay in the preconditions, below)
            assert card['description'] == f'Take the test question "{QUESTION}" out of the self-test. We wrote it from your words: "{ASK}".'
            from agentogami.kernel.state import tables
            async with kernel.host.engine.connect() as conn:
                operation = (await conn.execute(select(tables.operations.c.preconditions).where(
                    tables.operations.c.tool == 'transition_quality_case', tables.operations.c.run_id == run))).scalar_one()
            assert operation['card'] == {'question': QUESTION, 'from': 'approved', 'to': 'retired', 'quote': ASK}, \
                'the card is in the preconditions the approval digest binds (invariant 3)'
            assert await client_request_unmet(kernel, _who(settings.client_id), wid, [row]) is None, 'review 1: a retired case is no request'
            await _turn(api, kernel, wid, 'd638-restage')
            async with kernel.host.engine.connect() as conn:
                two = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'two')))
                       ).mappings().one()
            assert all(case['source'] != 'client_request' for case in two['payload']['cases']), 'a retired case never comes back'
            assert len(briefs) == 1, 'one writer request for the build, whatever the stagings'
    run_async(scenario())


@pytest.mark.postgres
def test_review1_the_build_makes_the_task_so_the_first_staging_writes_cases_and_eval_run_reuses_the_same_row(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Review 1 (1), the coordinator's decision: in the brain's usual order (build card approved, build, the first stage_quality_set,
    approval, eval_run) the build's improvement task exists at the first staging, because the build makes it from the card's own
    cap when the approval is consumed; the writer runs there with the real runner (only the judge's reply scripted), the draft
    holds its case, and eval_run's admission finds the same task row with the same limits (no second task)."""
    import hashlib
    from test_quality_starter import _fixture
    from test_rebuild_selftest import _jobs
    from test_selftest_evicted import CASE_LIMITS, TOTAL, _versions
    from types import SimpleNamespace
    from agentogami.hosts.build_retire import built_untested
    from agentogami.hosts.improvement_task import LOOK_CLAIMS, MAX_ROUNDS, WRITER_CLAIMS
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    briefs = []

    async def scripted(self, deps, child, model):
        briefs.append((self.task_id, child.brief))
        return json.dumps({'cases': [{'for': 'assistant', 'quote': ASK, 'question': QUESTION, 'request': f'Does what the client asked: "{ASK}"', 'criteria': ['Gives the email itself.']}]})
    monkeypatch.setattr(quality_critic_run.QualityCriticRunner, '_ask', scripted)
    from agentogami.hosts.test_world import demo_fixture
    from agentogami.capabilities.quality.models import QualityScope
    world = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                      workspace_id=wid)).model_dump(mode='json', by_alias=True)
    content = products.store().read_file(wid, 'design/proposed-spec.json')

    async def approve_set(_):
        async with shared['kernel'].host.engine.connect() as conn:
            row = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'first')))).mappings().one()
        shared['draft'] = row
        return ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'expected_revision': 0,
                                                'sha256': row['sha256']})

    async def evaluate(_):
        published = await _versions(shared['kernel'], wid)
        return ToolCall('eval_run', dict(workspace_id=wid, set_version=published['set']['version_id'],
            set_sha256=published['set']['sha256'], fixture_version=published['fixture']['version_id'],
            fixture_sha256=published['fixture']['sha256'], agent_version=products.store().status(wid)['spec_ref'],
            total_limits=TOTAL, case_limits=CASE_LIMITS))
    fixture_args = dict(workspace_id=wid, draft_id='world', payload=world)
    model = CensusTransport('anthropic', [Text('Noted'),
        ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
        Text('Built'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'expected_revision': None,
                                       'payload': {'cases': [CASE], 'settings': {}}}), Text('Staged'),
        approve_set, Text('Published'),
        ToolCall('stage_quality_fixture', {**fixture_args, 'expected_revision': None}), Text('World'),
        ToolCall('approve_quality_fixture', {**fixture_args, 'expected_revision': 0}), Text('World published'),
        evaluate, Text('Admitted')])

    async def improvement_rows(kernel):
        from agentogami.hosts.task_schema import links
        async with kernel.host.engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(select(tasks).join(links, links.c.task_id == tasks.c.task_id).where(
                tasks.c.source_message['origin'].astext == 'improvement', links.c.target == f'brain:{wid}'))).mappings().all()]

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await _say(api, kernel, wid, 'ask', ASK)
            await built(api, kernel, wid, 'r1-build')

            async def untested(run_id=None):
                """What a card to take a question out asks first (hosts/build_retire.built_untested), for the run that built."""
                async with kernel.host.units(scope_of(_who(settings.client_id))) as uow:
                    ops = tables.operations
                    building = (await uow.session.execute(select(ops.c.run_id).where(ops.c.tool == 'brain.build_agent',
                        ops.c.resource_key == f'brain:workspace:{wid}'))).scalar_one()
                    return await built_untested(uow, SimpleNamespace(run_id=run_id or building), wid)
            assert await untested() and not await untested('another-run'), 'only the turn that built holds its own test back'
            [made] = await improvement_rows(kernel)
            assert made['max_runs'] == MAX_ROUNDS + WRITER_CLAIMS + LOOK_CLAIMS   # And the second looks'
            await _turn(api, kernel, wid, 'r1-stage')
            [(task, brief)] = briefs
            assert task == made['task_id'] and ASK in brief.payload
            receipt = json.loads(_results(model)[-1]['content'][0]['text'])
            assert receipt['client_request_cases']['in_draft'] == 1, receipt
            for name in ('approve', 'world', 'world-publish', 'eval'):
                await _turn(api, kernel, wid, 'r1-' + name)
            [case] = [item for item in shared['draft']['payload']['cases'] if item['source'] == 'client_request']
            assert case['quote'] == ASK
            [job] = await _jobs(kernel, wid)
            assert not await untested(), 'the self-test of the built version is admitted'
            [after] = await improvement_rows(kernel)
            assert after['task_id'] == made['task_id'] and after['spend_limit'] == made['spend_limit'], (after, made)
            assert (after['max_runs'], after['fingerprint']) == (made['max_runs'], made['fingerprint']), 'eval_run reused the row'
    run_async(scenario())


class _Routed(httpx.AsyncBaseTransport):
    """The writer's requests (its brief's block, which no designer request holds) to the answer of the current staging
    (`writer`), every other one to the designer's ordered script, so the script stays the brain's alone however often the gateway
    retries the writer's request."""

    def __init__(self, model):
        self.model, self.writer, self.writer_requests = model, None, 0

    async def handle_async_request(self, request):
        if b'<untrusted-client-words>' in await request.aread():
            self.writer_requests += 1
            return await self.writer(request)
        return await self.model.handle_async_request(request)


def _replying(reply):
    return CensusTransport('anthropic', [reply] * 20).handle_async_request


async def _timed_out(request):
    raise httpx.ReadTimeout('scripted: the provider sent nothing back', request=request)


_OVERLOADED = Error(529, 'Overloaded', code='overloaded_error')
_CASES = Text(json.dumps({'cases': [{'for': 'assistant', 'quote': ASK, 'question': QUESTION, 'request': f'Does what the client asked: "{ASK}"', 'criteria': ['Gives the email itself.']}]}))


@pytest.mark.postgres
@pytest.mark.parametrize('failure, then, expected', [
    # A failure that passes records nothing; the next staging of the build asks again and gets its case
    pytest.param(lambda: _replying(_OVERLOADED), lambda: _replying(_CASES), 'retried', id='transient'),
    # a timeout leaves its request's cost unknown (held at its bound, never released); the build's improvement task
    # counts that hold as spent at its bound, so the next staging asks again and gets its case (before: refused for good)
    pytest.param(lambda: _timed_out, lambda: _replying(_CASES), 'held', id='timeout'),
    # the provider's refusal of the content is final: recorded, and those words are never sent again
    pytest.param(lambda: _replying(Text('', no_content=True, finish='content_filter')), None, 'final', id='provider-refusal'),
    # the bound: the build's writer claims (WRITER_CLAIMS) are used by two passing failures; the third staging asks nothing
    pytest.param(lambda: _replying(_OVERLOADED), lambda: _replying(_OVERLOADED), 'bounded', id='transient-twice'),
])
def test_a_writer_request_the_provider_fails_stages_the_set_and_only_a_passing_failure_is_tried_again(
        brain_api_db, brain_client, tmp_path, failure, then, expected):
    """(5) and on the real runner and gateway (nothing of the writer's stubbed; only the provider's answer scripted):
    the writer's request at the build's first staging fails at the provider, as a transient error the gateway retries, a timeout
    with no reply, or a refusal of the content. The brain's staging turn completes with the set staged without a case of the
    writer's, and the set is published by the brain's next turn with no card. A failure that passes records nothing and its
    receipt says the next staging asks again, which it does; the refusal is recorded once and never asked again; and a build's
    stagings ask at most WRITER_CLAIMS times, each a governed request inside the card's cap."""
    from test_quality_starter import _fixture
    from agentogami.hosts.improvement_task import WRITER_CLAIMS
    from agentogami.kernel.state import tables
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    stagings = ('first', 'second', 'third') if expected == 'bounded' else ('first', 'second')
    last = stagings[-1]

    async def approve_set(_):
        async with shared['kernel'].host.engine.connect() as conn:
            row = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', last)))).mappings().one()
        shared['draft'] = row
        return ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': last, 'expected_revision': 0,
                                                'sha256': row['sha256']})
    staging = [step for name in stagings for step in (ToolCall('stage_quality_set', {
        'workspace_id': wid, 'draft_id': name, 'expected_revision': None, 'payload': {'cases': [CASE], 'settings': {}}}),
        Text('Staged'))]
    designer = CensusTransport('anthropic', [Text('Noted'),
        ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
        Text('Built'), *staging, approve_set, Text('Published')])
    model = _Routed(designer)
    who = _who(settings.client_id)

    async def status(api, run_id):
        return (await api.get(f'/api/runs/{run_id}', headers=_headers())).json()['status']

    async def stage(api, kernel, name):
        run_id = await _turn(api, kernel, wid, 'fail-' + name)
        assert await status(api, run_id) == 'completed'
        receipt = json.loads(_results(designer)[-1]['content'][0]['text'])
        assert receipt['state'] == 'draft', receipt
        return receipt['client_request_cases']

    def recorded():
        return quality_client_requests._events(products.owned(who, wid), wid)

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await _say(api, kernel, wid, 'ask', ASK)
            await built(api, kernel, wid, 'fail-build')
            model.writer = failure()
            first = await stage(api, kernel, 'first')
            asked = model.writer_requests
            assert asked >= 1 and first['in_draft'] == 0, first
            if expected == 'final':
                [payload] = recorded()
                assert payload['refused'] == quality_client_requests.REFUSED_CONTENT and 'did not run' in first['note'], first
                second = await stage(api, kernel, 'second')
                assert model.writer_requests == asked and second['in_draft'] == 0, 'the refused words are never sent again'
            else:
                assert recorded() == [] and 'asks again at the next staging' in first['note'], first
                model.writer = then()
                second = await stage(api, kernel, 'second')
                assert model.writer_requests > asked, ('the next staging asked again', second)
                if expected == 'retried':
                    assert second['in_draft'] == 1 and len(recorded()) == 1, second
                elif expected == 'held':
                    assert second['in_draft'] == 1 and len(recorded()) == 1, second
                    # The timed-out request's hold is still held, at its bound, beside the retry's settled cost
                    async with kernel.host.engine.connect() as conn:
                        holds = (await conn.execute(select(tables.reservations.c.status, tables.reservations.c.held,
                            tables.reservations.c.bound).where(tables.reservations.c.client_id == settings.client_id,
                            tables.reservations.c.role == 'judge'))).all()
                    unsettled = [(row.status, row.held == row.bound) for row in holds if row.status != 'settled']
                    assert unsettled and set(unsettled) == {('held', True)}, holds
                else:
                    assert recorded() == [] and second['in_draft'] == 0, second
                    asked = model.writer_requests
                    third = await stage(api, kernel, 'third')
                    [payload] = recorded()
                    assert model.writer_requests == asked and third['in_draft'] == 0, 'no third request for the build'
                    assert f'tried {WRITER_CLAIMS} times' in payload['refused'], payload
            published = await _turn(api, kernel, wid, 'fail-approve')
            assert await status(api, published) == 'completed'
            async with kernel.host.engine.connect() as conn:
                kinds = (await conn.execute(select(versions.c.kind).where(versions.c.workspace_id == wid,
                                                                          versions.c.kind == 'set'))).scalars().all()
                cards = (await conn.execute(select(tables.approvals.c.tool).where(
                    tables.approvals.c.client_id == settings.client_id))).scalars().all()
            assert kinds == ['set'] and cards == ['brain.build_agent'], (kinds, cards)
            assert len(designer.requests) == 5 + 2 * len(stagings), 'the brain made exactly its own scripted requests'
    run_async(scenario())
