"""Live gate 2 (d-faq on be339c07): P9 and P10.

P9: the one-card UI has no Composition step, so the stored profile stays the untouched default `assist`; a design that
needs approvals was refused at preparation ("approval-under-assist") and no card ever appeared. An untouched default is
now prepared with the value the design needs (act), shown on the card as the default; only a profile the client
explicitly chose is refused, by a fact.
P10: an eval_run that a policy asks a card for ended "outcome uncertain (GuardViolation)" after the click; a batch of
build + stage + eval must leave nothing uncertain; a second set publication under the build approval named no version, and
nothing showed the published versions. No live model: the designer is scripted.
"""
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card, build_call, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.quality.tables import versions
from agentogami.contracts import PolicyApprovalSpec, ReviewersSpec, SpecRef
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

SET = {'cases': [CASE], 'settings': {}}
LIMITS = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=500_000)


async def _work(api, wid):
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200


async def _ops(kernel, **where):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.operations).where(
            *(tables.operations.c[name] == value for name, value in where.items())))).mappings().all()


def _evaluating(client):
    """The owner may start a self-test (workspace.evaluate on the token and the client role), as in the live stack."""
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate')})
    roles = client.spec.policy.roles
    return replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**roles, 'client': tuple(dict.fromkeys((*roles['client'], 'workspace.evaluate')))}})}))


def _eval(products, wid):
    async def call(_):
        return ToolCall('eval_run', dict(workspace_id=wid, set_version='0' * 64, set_sha256='0' * 64,
            fixture_version='0' * 64, fixture_sha256='0' * 64,
            agent_version=products.store().status(wid).get('spec_ref') or {'client_id': products.store().status(wid)[
                'principal']['client_id'], 'name': wid, 'version': '0' * 64, 'spec_hash': '0' * 64},
            total_limits=LIMITS, case_limits=LIMITS))
    return call


@pytest.mark.postgres
def test_an_untouched_default_profile_of_a_read_only_design_stays_assist_on_the_card_and_its_approval_builds(
        brain_api_db, brain_client, tmp_path):
    """P9, as D5 (e2e golden bakery) left it: no Composition click; the design carries the deployment's approval rules, but
    they are about the deployment's own tools and this design's are all reads, so the card shows profile assist as the
    default (not chosen, needed by nothing); approving it builds the agent as assist and records the shown value as the
    client's choice."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            stored = products.store().build_profile(wid)
            assert (stored['profile'], stored['revision'], stored['actor']) == ('assist', 0, None)
            run = await _turn(api, kernel, wid, 'default-build')
            pending = (await api.get('/api/approvals', headers=_headers())).json()
            assert len(pending) == 1, json.dumps(_results(model)[-1])
            card = json.loads(pending[0]['description'])['card']
            assert card['profile'] == {'value': 'assist', 'allowed': ['assist', 'act'], 'default': True, 'revision': 0,
                'needed_by_design': False, 'rule': None, 'needs_client_choice': False}
            await approve_card(api, kernel, run, 'default-card')
            status = products.store().status(wid)
            assert status.get('spec_ref'), 'the card built'
            built = await kernel.composer._snapshot(SpecRef.model_validate(status['spec_ref']))
            assert built.profile.value == 'assist'
            recorded = products.store().build_profile(wid)
            assert (recorded['profile'], recorded['revision'], recorded['actor']['subject_id']) == ('assist', 1, 'u1')
    run_async(scenario())


@pytest.mark.postgres
def test_a_profile_the_client_chose_as_assist_builds_a_read_only_design_with_the_deployments_approval_rules(
        brain_api_db, brain_client, tmp_path):
    """D5 (e2e golden bakery; P9 refused this): the deployment's approval rules are about its own tools, so an explicit
    assist choice for a design whose tools are all reads is no refusal: the card appears."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'assist', 'expected_revision': 0})
            assert chosen.status_code == 200, chosen.text
            await _turn(api, kernel, wid, 'assist-build')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert json.loads(pending['description'])['card']['profile']['value'] == 'assist'
    run_async(scenario())


def test_default_overrides_change_only_untouched_choices_and_only_for_their_own_rules():
    from agentogami.hosts.buildspec_destination import _default_overrides
    default_p = {'profile': 'assist', 'revision': 0, 'actor': None}
    default_a = {'audience': 'customer', 'revision': 0, 'actor': None}
    chose_p = {'profile': 'assist', 'revision': 1, 'actor': {'subject_id': 'u1'}}
    chose_a = {'audience': 'customer', 'revision': 1, 'actor': {'subject_id': 'u1'}}
    assist = {'refusals': [{'rule': 'approval-under-assist', 'message': 'policy asks for an approval'}]}
    internal = {'refusals': [{'rule': 'knowledge-audience', 'message': 'knowledge ingest requires an explicitly internal audience'}]}
    other = {'refusals': [{'rule': 'spend', 'message': 'over budget'}]}
    assert _default_overrides(assist, default_p, default_a) == {'profile': 'act'}
    assert _default_overrides(internal, default_p, default_a) == {'audience': 'internal'}
    assert _default_overrides({'refusals': assist['refusals'] + internal['refusals']}, default_p, default_a) == {
        'profile': 'act', 'audience': 'internal'}
    assert _default_overrides(assist, chose_p, default_a) is None, 'the client chose assist'
    assert _default_overrides(internal, default_p, chose_a) is None, 'the client chose customer'
    assert _default_overrides(other, default_p, default_a) is None


def test_the_packaged_brain_asks_no_card_for_the_self_test():
    """P10a: eval_run and run_agent_test run under the build approval: the packaged brain lists no reviewer rule for
    them (the live gate's card came from a stack generator that adds one, not from the product)."""
    from brain.kernel import brain_agentspec
    approvals = brain_agentspec().policy.approvals
    assert not {'eval_run', 'run_agent_test'} & set(approvals), sorted(approvals)


@pytest.mark.postgres
def test_a_build_a_stage_and_an_eval_in_one_batch_leave_nothing_uncertain(brain_api_db, brain_client, tmp_path):
    """P10b: in one assistant message, before any build is committed: the build waits on its card, the stage writes its
    draft, the eval is a named refusal with no effect. No operation is uncertain and the run is not stuck."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    client = _evaluating(client)
    wid = products.create(_who(settings.client_id))
    build = build_call(products, wid)
    stage = {'workspace_id': wid, 'draft_id': 'batch', 'payload': SET, 'expected_revision': None}

    async def batch(sent):
        call = await _eval(products, wid)(sent)
        return ToolCall(build.name, build.args, also=(('stage_quality_set', stage), (call.name, call.args)))
    model = CensusTransport('anthropic', [batch, Text('Waiting'), Text('Built')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            run = await _turn(api, kernel, wid, 'batch-three')
            statuses = {row['tool']: row['status'] for row in await _ops(kernel, run_id=run)}
            assert statuses == {'brain.build_agent': 'awaiting_approval', 'stage_quality_set': 'succeeded',
                                'eval_run': 'failed'}, statuses
            await approve_card(api, kernel, run, 'batch-three-card')
            assert 'evaluation requires a committed build of this workspace' in json.dumps(_results(model))
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
            assert not [row for row in await _ops(kernel, client_id=settings.client_id) if row['status'] == 'unknown']
    run_async(scenario())


@pytest.mark.postgres
def test_an_eval_a_policy_asks_a_card_for_is_a_named_refusal_after_the_click_not_an_uncertain_outcome(
        brain_api_db, brain_client, tmp_path):
    """P10b: a deployment rule that asks a card for eval_run (the live stack adds one). The self-test runs under the
    build approval, so after the click the admission refuses by name, with no effect; the run goes on."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    client = _evaluating(client)
    policy = client.spec.policy.model_copy(update={'approvals': {**client.spec.policy.approvals,
        'eval_run': PolicyApprovalSpec(reviewers=ReviewersSpec(role='client'))}})
    client = replace(client, spec=client.spec.model_copy(update={'policy': policy}))
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), _eval(products, wid),
                                          Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            await approve_card(api, kernel, await _turn(api, kernel, wid, 'asked-build'), 'asked-build')
            run = await _turn(api, kernel, wid, 'asked-eval')
            await approve_card(api, kernel, run, 'asked-eval')
            assert 'evaluation policy refused' in json.dumps(_results(model)[-1])
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
            [op] = await _ops(kernel, run_id=run)
            assert (op['tool'], op['status']) == ('eval_run', 'failed')
    run_async(scenario())


@pytest.mark.postgres
def test_a_second_set_under_the_build_approval_names_the_published_version_and_the_status_line_shows_it(
        brain_api_db, brain_client, tmp_path):
    """P10c: the refusal states the version already published under the build approval (version_id and sha256), and the
    designer's status line shows the published test set as a fact."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    # review 1 of fix/live-round1b: the second set names the case it replaces (a change keeps every case it does not name)
    from agentogami.capabilities.quality.models import digest, normalize_case
    second = {'cases': [{**CASE, 'expected': {'answer': 'Other'}}], 'settings': {}, 'removes': [digest(normalize_case(CASE))]}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'one', 'payload': SET, 'expected_revision': None}),
        Text('D'),
        ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'one', 'payload': SET, 'expected_revision': 0}),
        Text('P'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'two', 'payload': second, 'expected_revision': None}),
        Text('D'),
        ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'two', 'payload': second, 'expected_revision': 0}),
        Text('R')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            await approve_card(api, kernel, await _turn(api, kernel, wid, 'facts-build'), 'facts-build')
            for name in ('stage-one', 'publish-one', 'stage-two', 'publish-two'):
                await _turn(api, kernel, wid, 'facts-' + name)
            async with kernel.host.engine.connect() as conn:
                [published] = (await conn.execute(select(versions).where(versions.c.workspace_id == wid,
                    versions.c.kind == 'set'))).mappings().all()
            shown = json.dumps(_results(model)[-1])
            assert (f"version already published under this build approval: version_id {published['version_id']}, "
                    f"sha256 {published['sha256']}") in shown, shown
            body = model.requests[-1].body.decode('utf-8')
            assert f"Self-test set: version {published['version_id']} (sha256 {published['sha256']}) published" in body
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('staged,reason', [(False, 'evaluation workspace is unavailable'),
                                           (True, 'approved quality set is unavailable')])
def test_an_eval_naming_a_set_that_is_not_published_is_a_named_refusal_with_no_effect(brain_api_db, brain_client, tmp_path,
                                                                                     staged, reason):
    """P10b: after the build, a self-test naming a set version that does not exist is refused by name (the admission's
    own reads: no quality record in the workspace yet, or no such published set), with no effect; the run goes on."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    client = _evaluating(client)
    wid = products.create(_who(settings.client_id))
    stage = [ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'x', 'payload': SET, 'expected_revision': None}),
             Text('Drafted')] if staged else []
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), *stage, _eval(products, wid),
                                          Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            await approve_card(api, kernel, await _turn(api, kernel, wid, 'unpublished-build'), 'unpublished-build')
            if staged:
                await _turn(api, kernel, wid, 'unpublished-stage')
            run = await _turn(api, kernel, wid, 'unpublished-eval')
            assert reason in json.dumps(_results(model)[-1])
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
            [op] = await _ops(kernel, run_id=run)
            assert (op['tool'], op['status']) == ('eval_run', 'failed')
    run_async(scenario())
