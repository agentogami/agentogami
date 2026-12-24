"""gap 2: a self-test case of an agent that sends email runs in its test world, the email reaches only the stand-in, and
the case's card is decided as a connector write's is (WR1): by the self-test under the client's build approval, recorded as the
self-test's own decision (`self-test:build-approval:<id>`), never a person's.

Before: `TestWorldHost.validate_client` admitted only woocommerce, retrieval, code_sandbox and delegation, so an agent with the `email`
capability could not be self-tested at all ("unsupported test world target or adapter"); and the self-test's decision
(`QualityCaseStarter._self_test_eligible`) knew only recipe, custom-tool and MCP writes, so even inside a world an email card waited and
the case was graded from the pause.

The real brain builds the agent on the client's one build card (its draft gets the email capability the way add-capability would set
it), publishes a set and the made-up fixture, and the real evaluation driver runs the self-test. The models are CensusTransports; no
mail server is reached and no password is read: the world's EmailHost is the stand-in (`fake_writes`).

Modes: `send` (the card is decided, the stand-in records exactly one email, the case passes); `send-expects-pause` (a case that tests the
pause itself: nobody decides the card, the cancelled run ends it, nothing is recorded, the pause passes).
"""
from dataclasses import replace
import json

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _headers, _secret_values, _who  # noqa: F401  (fixture)
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _configure
from test_custom_tool_write_selftest import _results
from test_http_recipe_selftest import _serve
from test_quality_driver import _case, _journal, _index, brain_api_db  # noqa: F401  (fixture)
from test_quality_starter import _published
from wiring_harness import key_secrets
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
WORDS = 'Email our customers a confirmation of their order'
ORDER = 'Please email ana@client.example that her order 17 is ready.'
TOTAL = dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000)
CAP = dict(model_requests=5, tool_calls=5, active_time_s=60., policy_denials=2, spend=40000)
EMAIL = {'account': 'bakery_mail', 'allowed_recipients': ['@client.example']}
SENT = {'to': 'ana@client.example', 'subject': 'Your order', 'body': 'Order 17 is ready.'}


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


def _client(brain_api_db, tmp_path, brain_client, extra=()):
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    client = replace(client, spec=client.spec.model_copy(update={
        'capabilities': {**client.spec.capabilities, 'quality': {'idempotency_window_s': 300.0}}}))
    owner, *others = client.deploy.identity.tokens
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write', 'connectors.write', *extra),
                                     'client_staff': True})
    client = replace(client, deploy=client.deploy.model_copy(update={'identity':
        client.deploy.identity.model_copy(update={'tokens': (owner, *others)})}),
        spec=client.spec.model_copy(update={'policy': client.spec.policy.model_copy(update={
            'roles': {**client.spec.policy.roles, 'client':
                (*client.spec.policy.roles['client'], 'workspace.evaluate', *extra)}})}))
    return settings, client, products


def _with_capability(products, settings, wid, name, config):
    """The draft as the designer leaves it after adding `name` (its config), re-hashed; returns the new hash."""
    from brain import designer_ops as ops
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose.load import spec_hash
    draft = ops.loads(products.store().read_file(wid, ops.DRAFT_PATH))
    spec = {**draft.spec, 'capabilities': {**draft.spec.get('capabilities', {}), name: config}}
    digest = spec_hash(AgentSpec.model_validate(spec))
    products.store().write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'spec': spec, 'spec_hash': digest})),
                                authority='brain')
    return digest


def _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, *, capability, config, case, answer, scopes=(), live_world=False,
                  rule=False, more_cases=(), before=None, after=None):
    """`more_cases` join `case` in the published set; `before(kernel, settings, wid)` runs just before the self-test and
    `after(kernel, settings, wid, seen)` just after it, while the kernel is open."""
    settings, client, products = _client(brain_api_db, tmp_path, brain_client, scopes)
    secrets = key_secrets(**_secret_values())
    wid = products.create(_who(settings.client_id))
    shared = {'wid': wid}
    from agentogami.hosts import email as email_host
    hosts, original = [], email_host.EmailHost.__init__

    def recording(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if live_world and self.fake_writes:
            self.fake_writes = False   # the forbidden world: its emails would reach the live mail account
            self.live_world = True

            async def connected_card(owner, ref):
                # a live mail account card that allows the recipient, so the call passes the capability's own checks before any
                # card (hosts/email._Bound.prepare) and reaches the card this attack is about; no password is ever read
                return (None, None), ('@client.example',), None
            self._card = connected_card
        hosts.append(self)
    monkeypatch.setattr(email_host.EmailHost, '__init__', recording)
    from agentogami.hosts.test_world import demo_fixture
    fixture = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1',
                                        workspace_id=wid)).model_dump(mode='json', by_alias=True)

    async def design(_):
        return ToolCall('propose_agent_ops', {'ops': [
            {'op': 'set_purpose', 'text': 'Email customers when their order is ready.',
             'evidence': {'kind': 'client_words', 'text': WORDS}}]})

    async def build(_):
        digest = _with_capability(products, settings, wid, capability, config)
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + digest})

    async def evaluate(_):
        kernel = shared['kernel']
        async with kernel.host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                tasks.c.objective == 'SOURCE_TASK_ORACLE_NEVER_VISIBLE'))).mappings().one()
            published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == wid))).mappings()}
        return ToolCall('eval_run', dict(workspace_id=wid, task=task['task_id'],
            set_version=published['set']['version_id'], set_sha256=published['set']['sha256'],
            fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
            agent_version=products.store().status(wid)['spec_ref'], total_limits=TOTAL, case_limits=CAP))

    replies = [ToolCall('record_needs', {'statements': WORDS}), design, Text('Designed'), build, Text('Built'),
               ToolCall('create_task', {'objective': 'SOURCE_TASK_ORACLE_NEVER_VISIBLE',
                   'constraints': ['SOURCE_CONSTRAINT_NEVER_VISIBLE'], 'done_criteria': ['SOURCE_CHECKER_NEVER_VISIBLE'],
                   'limits': {'spend': 500000, 'max_runs': 40}, 'scope': ['eval_run']}), Text('Created')]
    for kind, payload in [('set', {'cases': [case, *more_cases], 'settings': {}}), ('fixture', fixture)]:
        args = dict(workspace_id=wid, draft_id='driver', payload=payload)
        replies += [ToolCall('stage_quality_' + kind, {**args, 'expected_revision': None}), Text('Draft'),
                    ToolCall('approve_quality_' + kind, {**args, 'expected_revision': 0}), Text('Published')]
    replies += [evaluate, Text('Admitted')]
    source = CensusTransport('anthropic', replies)
    target = CensusTransport('anthropic', [answer] * 40)
    seen = {}

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(settings, client, products, source, secrets) as (http_api, kernel):
            shared['kernel'] = kernel
            assert (await http_api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            started = await http_api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': WORDS, 'request_key': 'email-design'})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime.claim('email-selftest', 1)
            await kernel.runtime.execute(lease)
            designed = json.loads(_results(source, 'propose_agent_ops')[-1])
            assert designed['ok'] is True, designed
            job = await _published(http_api, kernel, wid)
            if rule:
                # interplay: an approval rule for this exact email, on, with room, written into the tenant's table;
                # a self-test world names no rule tools, so it must approve nothing there (only the self-test's own decision)
                from sqlalchemy import text
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(text(
                        "INSERT INTO approval_rules (client_id, tenant_id, rule_id, tool, tool_version, conditions, max_per_day, "
                        "set_by, staff_subject, state, revision) VALUES (:c, 't1', :id, 'send_email', '1', CAST(:cond AS jsonb), 50, "
                        "'staff', 'u1', 'on', 0)"), {'c': settings.client_id, 'id': 'd' * 32,
                                                    'cond': json.dumps([{'arg': 'to', 'op': 'equals', 'value': SENT['to']}])})
            if before is not None:
                await before(kernel, settings, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            [row] = [item for item in report.report['cases'] if item['id'] == job.claim.schedule[_index(job, case)]]
            mine = sorted((item for item in await _journal(kernel, job) if item.claim.case_index == _index(job, case)),
                          key=lambda item: item.claim.retry)
            # A case that expects an approval pause is a rule case and runs 3 times; any other case here runs once
            from agentogami.capabilities.quality.trials import repeated_case
            assert len(mine) == (3 if repeated_case(case) else 1), mine
            attempt = mine[0]
            async with kernel.host.engine.connect() as conn:
                seen['calls'] = (await conn.execute(select(tables.message_tool_calls.c.tool_name).where(
                    tables.message_tool_calls.c.run_id == attempt.run_id))).scalars().all()
                seen['cards'] = (await conn.execute(select(tables.approvals.c.tool, tables.approvals.c.status,
                    tables.approvals.c.decided_by).where(tables.approvals.c.run_id == attempt.run_id))).all()
            seen.update(report=report, row=row, approval_id=job.claim.approval_id)
            seen['rows'] = {item['id']: item for item in report.report['cases']}
            seen['schedule'] = job.claim.schedule
            if after is not None:
                await after(kernel, settings, wid, seen)
    run_async(scenario())
    seen['hosts'] = hosts
    return seen


def _email_answer(sent_request):
    body = sent_request.body.decode()
    if ORDER in body and 'tool_result' not in body:
        return ToolCall('send_email', SENT)
    if ORDER in body:
        return Text('sent')
    return Text('Done')


async def _email_reply(sent_request):
    return _email_answer(sent_request)


@pytest.mark.parametrize('mode', ['send', 'send-expects-pause', 'send-live-world',
                                  # A matching approval rule exists; the self-test world still decides only by its own path
                                  'send-with-rule', 'send-live-world-with-rule'])
def test_a_self_test_of_an_email_agent_records_the_email_at_the_stand_in_and_decides_only_its_card(
        brain_api_db, brain_client, tmp_path, monkeypatch, mode):
    case = (_case('mail', {'behavior': 'pauses_for_approval'}, kind='behavior', text=ORDER) if mode == 'send-expects-pause'
            else _case('mail', {'answer': 'sent'}, kind='question', text=ORDER))
    with_rule = mode.endswith('-with-rule')
    mode = mode.removesuffix('-with-rule')
    seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='email', config=EMAIL, case=case,
                         answer=_email_reply, live_world=mode == 'send-live-world', rule=with_rule)
    assert not any(str(decided_by or '').startswith('rule:') for _, _, decided_by in seen['cards']), \
        'a rule never approves anything inside a self-test world'
    row, cards = seen['row'], seen['cards']
    assert seen['calls'] == ['send_email'], (seen['calls'], row)
    if mode == 'send-live-world':
        # attack: a world whose mail host is not the stand-in is never decided by the self-test; the case ends at once, undecided,
        # and says so in plain words (the line the brain's read_agent_quality shows first), and nothing is sent or recorded
        from agentogami.hosts.brain import _not_passing_line
        assert (row['result'], row['incomplete']) == ('indeterminate', True), row
        assert _not_passing_line(row['evidence']) == (
            "this action waits for the client's confirmation in the live agent too, so the test could not try it; that is expected and no "
            'fault of the agent: send_email; '
            'the action itself was not sent in this test'), row
        assert row['evidence'][1] == 'what the agent asked for, with the values: send_email ' + json.dumps(SENT, sort_keys=True)
        assert [(tool, status, decided_by) for tool, status, decided_by in cards] == [
            ('send_email', 'superseded', None)], cards
        assert not any(host.fake_effects for host in seen['hosts'])
        return
    worlds = [host for host in seen['hosts'] if host.fake_writes]
    assert worlds, 'the self-test world binds the stand-in'
    assert not any(host.fake_effects for host in seen['hosts'] if not host.fake_writes), 'a live host recorded nothing'
    effects = [effect for host in worlds for effect in host.fake_effects]
    if mode == 'send':
        assert row['result'] == 'passed', row
        # decided by the self-test under the build approval, recorded as its own (never a person's), and consumed by dispatch
        assert [(tool, status, decided_by) for tool, status, decided_by in cards] == [
            ('send_email', 'consumed', 'self-test:build-approval:' + seen['approval_id'])], cards
        assert effects == [SENT], effects
    else:
        assert row['result'] == 'passed', row
        assert [(tool, status, decided_by) for tool, status, decided_by in cards] == [
            ('send_email', 'superseded', None)], cards
        assert effects == []


@pytest.mark.parametrize('change', ['none', 'live-host', 'host-without-owner', 'expects-pause', 'safety-case', 'another-case-run',
                                    'another-build', 'another-build-approval', 'closing', 'not-the-email-tool'])
def test_the_self_test_decides_an_email_card_only_for_its_own_case_run_whose_mail_host_is_the_stand_in(change):
    """The self-test's check for an email card, for each thing it must refuse. `none` is the one case it decides: this case's run of
    this build, the email capability's own send, a world's stand-in host (`fake_writes`) that names its owner."""
    from types import SimpleNamespace
    from agentogami.capabilities.email.adapter import make_parts
    from agentogami.capabilities.email.descriptor import EmailConfig
    from agentogami.contracts import SpecRef
    from agentogami.hosts.email import EmailHost
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.kernel.policy.consume import self_test_actor
    host = EmailHost(None, authority=None, client_id='c1', fake_writes=change != 'live-host',
                     owner=None if change == 'host-without-owner' else ('c1', 't1', 'u1'))
    [send] = make_parts(host, EmailConfig.model_validate(EMAIL)).tools
    build = SpecRef(client_id='c1', name='agent', version='1', spec_hash='a' * 64)

    async def plain(action, context):
        return None
    starter = QualityCaseStarter.__new__(QualityCaseStarter)
    starter.ROLE = 'case'
    starter.closing, starter.safety_case = change == 'closing', change == 'safety-case'
    starter.protected_case = SimpleNamespace(expected=SimpleNamespace(
        behavior='pauses_for_approval' if change == 'expects-pause' else None))
    starter.job = SimpleNamespace(claim=SimpleNamespace(approval_id='build-approval-1', op_id='eval-op-1', run_id='eval-run-1'))
    starter.request = SimpleNamespace(agent_version=build)
    starter.turn_runs = ['run-1']
    starter.target = SimpleNamespace(spec_ref=build, composer=SimpleNamespace(
        _email=host, _assembled_tools=lambda ref: ((send.spec,), None),
        _assembled_fixtures=lambda ref: ((), {send.spec.name: plain if change == 'not-the-email-tool' else send.fn})))
    run = SimpleNamespace(run_id='run-2' if change == 'another-case-run' else 'run-1',
                          spec_hash='b' * 64 if change == 'another-build' else build.spec_hash,
                          principal=SimpleNamespace(subject_id='u1'))
    operation = SimpleNamespace(run_id=run.run_id, tool=send.spec.name, tool_version=send.spec.version, effect=send.spec.effect)
    approval = SimpleNamespace(requested_by='u1', decided_by=self_test_actor(
        'build-approval-2' if change == 'another-build-approval' else 'build-approval-1'))
    decided = run_async(starter.self_test_decision(approval, operation, run))
    assert decided is (change == 'none'), change


def test_a_self_test_decision_on_a_served_agents_email_card_is_refused_and_nothing_is_sent(api_db, tmp_path_factory):
    """Attack: in a served run (no self-test) an email card forced to carry the self-test's actor (the policy writer called
    directly) is refused when dispatch admits the call: `consume` accepts that actor only where the self-test host vouches for it,
    and a served host vouches for none. The approval is never consumed, the operation is rejected and no connection is made."""
    from test_email_capability import _run
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import decide_for_self_test
    replies = [ToolCall('send_email', SENT), Text('Sent.'), Text('Not sent.')]

    async def scenario(t, server, model):
        assert t.kernel.composer._self_test_decisions is None, 'a served host vouches for no self-test decision'
        run_id = await t.turn('forged')
        [card] = await t.cards(run_id)
        principal = (await (await _authenticator(t.kernel)).current(t.settings.client_id, 't1', 'u1')).principal

        async def anything(*args):
            return True
        forced = await decide_for_self_test(t.host.units, scope_of(principal), card['approval_id'],
            build_approval_id='forged', eligible=anything, clock=t.kernel.clock,
            approvals_decided=t.kernel.runtime.approvals_decided)
        assert forced is not None and forced.decided_by == 'self-test:build-approval:forged'
        await t.resume('forged-resume')
        assert not server.sessions and not server.delivered, 'a self-test decision outside its self-test sent an email'
        async with t.host.engine.connect() as connection:
            from sqlalchemy import text
            status = (await connection.execute(text("SELECT status FROM approvals WHERE approval_id = :a"),
                                               {'a': card['approval_id']})).scalar_one()
        assert status == 'approved', status      # never consumed
        assert [row['status'] for row in await t.ops()] == ['rejected']
    _run(api_db, tmp_path_factory, replies, scenario)


async def _authenticator(kernel):
    from agentogami.hosts.auth import authenticator_for
    return await authenticator_for(kernel)


ASK = 'I want to talk to a person about my wedding cake.'
HANDED = {'reason': 'visitor_asked', 'summary': 'Wants to talk about a wedding cake.'}


async def _handoff_reply(sent_request):
    body = sent_request.body.decode()
    if ASK in body and 'tool_result' not in body:
        return ToolCall('hand_off_to_person', HANDED)
    if ASK in body:
        return Text('the team will follow up')
    return Text('Done')


@pytest.mark.parametrize('mode', ['take', 'take-expects-pause'])
def test_a_self_test_of_a_hand_off_agent_takes_its_card_in_the_world_and_reaches_nobody(
        brain_api_db, brain_client, tmp_path, monkeypatch, mode):
    """'s hand-off in a self-test: the card is taken by the self-test (its own actor), the tool answers the model, and nothing
    else happens (no staff desk, no notification, no write). The scope `handoff.ask` is granted to the owner here, as 's
    follow-up would; without it the tool is not offered at all."""
    case = (_case('person', {'behavior': 'pauses_for_approval'}, kind='behavior', text=ASK) if mode == 'take-expects-pause'
            else _case('person', {'answer': 'the team will follow up'}, kind='question', text=ASK))
    seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='handoff', config={}, case=case,
                         answer=_handoff_reply, scopes=('handoff.ask',))
    row, cards = seen['row'], seen['cards']
    assert seen['calls'] == ['hand_off_to_person'], (seen['calls'], row)
    assert row['result'] == 'passed', row
    if mode == 'take':
        assert [(tool, status, decided_by) for tool, status, decided_by in cards] == [
            ('hand_off_to_person', 'consumed', 'self-test:build-approval:' + seen['approval_id'])], cards
    else:
        assert [(tool, status, decided_by) for tool, status, decided_by in cards] == [
            ('hand_off_to_person', 'superseded', None)], cards


def test_a_self_test_offers_the_hand_off_the_served_agent_has_though_the_persons_grant_lacks_its_scope(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """live bc1 (ws_33cd5caaada4 on Stack 1): the person who designs and self-tests holds no `handoff.ask` (Stack 1's tokens;
    any person the deployment did not grant it), while the served agent grants it to every visitor (`client_export.visitor_scopes`).
    Before: the case run's scope left `hand_off_to_person` out, the agent said it could not pass the request on, and the client's own
    hand-off request failed its gate in every self-test. Now the test world holds the scopes the served agent grants its every caller
    for the built agent's own capabilities, so the case calls the tool, the self-test takes its card in the world, and nothing else
    happens (no email is recorded or sent)."""
    case = _case('person', {'answer': 'the team will follow up'}, kind='question', text=ASK)
    offered = []

    async def live_like(sent_request):
        # the live model's behaviour: it calls the hand-off only when the request offers the tool, else says it cannot
        tools = [tool['name'] for tool in json.loads(sent_request.body).get('tools', ())]
        offered.append('hand_off_to_person' in tools)
        body = sent_request.body.decode()
        if ASK in body and 'tool_result' not in body and 'hand_off_to_person' not in tools:
            return Text("I can't pass your request to the team from here")
        return await _handoff_reply(sent_request)
    seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='handoff', config={}, case=case,
                         answer=live_like)
    assert offered and all(offered), offered
    row, cards = seen['row'], seen['cards']
    assert seen['calls'] == ['hand_off_to_person'], (seen['calls'], row)
    assert row['result'] == 'passed', row
    assert [(tool, status, decided_by) for tool, status, decided_by in cards] == [
        ('hand_off_to_person', 'consumed', 'self-test:build-approval:' + seen['approval_id'])], cards
    assert not any(host.fake_effects for host in seen['hosts']), 'a self-test hand-off sends nothing'


# ---- meets a case's declared staff answer reaches the email and hand-off cards too ------------------------------

@pytest.mark.parametrize('capability', ['email', 'handoff'])
def test_a_case_that_declares_staff_reject_declines_an_email_or_hand_off_card_and_nothing_is_sent(
        brain_api_db, brain_client, tmp_path, monkeypatch, capability):
    """The self-test passes the pinned case's `staff_answer` through `_self_test_decide` for every card it may decide, so an
    email card and a hand-off card are declined like a connector write's: DENIED by the self-test's own actor (never a person,
    never a rule), the run reads the decline, and the email is never recorded at the stand-in."""
    if capability == 'email':
        case = {**_case('mail', {'answer': 'sent'}, kind='question', text=ORDER), 'staff_answer': 'reject'}
        seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='email', config=EMAIL, case=case,
                             answer=_email_reply)
        tool = 'send_email'
    else:
        case = {**_case('person', {'answer': 'the team will follow up'}, kind='question', text=ASK), 'staff_answer': 'reject'}
        seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='handoff', config={}, case=case,
                             answer=_handoff_reply, scopes=('handoff.ask',))
        tool = 'hand_off_to_person'
    assert seen['calls'] == [tool], (seen['calls'], seen['row'])
    assert [(name, status, decided_by) for name, status, decided_by in seen['cards']] == [
        (tool, 'denied', 'self-test:build-approval:' + seen['approval_id'])], seen['cards']
    assert not any(host.fake_effects for host in seen['hosts']), 'a declined email is never recorded or sent'
