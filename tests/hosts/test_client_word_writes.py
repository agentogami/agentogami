"""An action that changes something goes through on the client's own word, on the real served host, for an API's write and for a
connected MCP server's tool alike.

A customer agent on the public chat. The client's answer to "at once, or do you confirm each one?" is in the connection's declaration,
which the build card's approval binds. A visitor's call of an action the client lets through runs with no card, once, and everything
else of a write holds: the approval, the operation and its admission are committed before anything is sent, a lost answer pauses the
action, and past the hourly limit the call waits for the team. Nothing leaves the process: the API is an `httpx.MockTransport`, the
MCP server a real one on loopback."""
import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import yaml
from sqlalchemy import text

from delivery_harness import serving_delivery, widget_block, working
from test_api import ALICE, BOB, api_db, no_network, on_the_host  # noqa: F401  (fixtures)
from test_client_mcp_dispatch import REF as MCP_REF, SERVER_KEY, _discover
from test_database_design_journey import _tool_results
from test_delivery_openai import mine
from test_delivery_widget import auth, open_session, sign
from test_http_recipe_writes import API_KEY, OPENAPI, REF as API_REF, RULE
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, settings_for
from agentogami import client_mcp
from agentogami.adapters.http import recipe, spec_import
from agentogami.adapters.secrets import variable_for
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
from agentogami.contracts import PrincipalKind, SpecRef
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.developer_gateway import DIGEST_VAR, GATEWAY_HEADER, KEY_HEADER
from agentogami.hosts.scanner import Scanner
from agentogami.kernel.policy import by_word
from agentogami.kernel.state.advisory import advisory_key
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.adapters.mcp_client_fixtures import Fake, free_port, serve

pytestmark = pytest.mark.postgres
SAID = 'cancel it at once when they give the order number'
AT_ONCE, ASKS = {'at_once': True, 'said': SAID}, {'at_once': False, 'said': 'but I want to confirm bookings'}


class Api:
    """The client's web API: `create_order` is its one write."""
    tool, args, ref, key = 'create_order', {'sku': 'BROWNIE-1'}, API_REF, API_KEY

    def __init__(self, port):
        self.sent, self.lost, self.at_send = [], False, None

    def module(self, client_id, runs, tenant):
        declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api',
            owner={'client_id': client_id, 'tenant_id': tenant, 'subject_id': 'u1'}, operations=('get_account', 'create_order'),
            probe='get_account', runs={} if runs is None else {'create_order': runs})
        return recipe.module_name(declaration), recipe.source_of(declaration), {}

    @asynccontextmanager
    async def served(self, monkeypatch):
        async def wire(request):
            if self.at_send is not None:
                await self.at_send()
            if hasattr(self, 'paths'):
                self.paths.append(request.url.path)
            self.sent.append(json.loads(request.content or b'{}'))
            if self.lost:
                raise httpx.ReadError('the order was made and the answer lost', request=request)
            return httpx.Response(201, json={'id': len(self.sent)})
        from agentogami.hosts import http_recipes
        monkeypatch.setattr(http_recipes, 'create_web_client',
                            lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(wire), trust_env=False))
        yield


class Cancels(Api):
    """The same, with a write that names its record in the address."""
    tool = 'cancel_order'

    def __init__(self, port):
        super().__init__(port)
        self.paths = []

    def module(self, client_id, runs, tenant):
        api = json.loads(json.dumps(OPENAPI))
        api['paths']['/orders/{number}/cancel'] = {'post': {'operationId': 'cancelOrder', 'summary': 'Cancel one order', 'parameters': [
            {'name': 'number', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}]}}
        declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(api)), name='shop_api',
            owner={'client_id': client_id, 'tenant_id': tenant, 'subject_id': 'u1'}, operations=('get_account', 'cancel_order'),
            probe='get_account', runs={'cancel_order': runs})
        return recipe.module_name(declaration), recipe.source_of(declaration), {}


class Mcp:
    """The client's MCP server: `change` is a tool it does not mark as a read."""
    tool, args, ref, key = 'mcp__crm__change', {'thing': 'order 7', 'value': 'cancelled'}, MCP_REF, SERVER_KEY

    def __init__(self, port):
        self.port, self.fake, self.at_send = port, Fake(), None

    @property
    def sent(self):
        return [call for call in self.fake.calls if call[0] == 'change']

    @property
    def lost(self):
        return 'refuse' if 'change' in self.fake.refuse else False

    @lost.setter
    def lost(self, value):
        (self.fake.refuse.add if value else self.fake.refuse.discard)('change')

    def module(self, client_id, runs, tenant):
        tools = _discover(self.port)
        if runs is not None:
            tools['change'] = {**tools['change'], 'runs': runs}
        declaration = client_mcp.declaration_of(name='crm', url=f'http://127.0.0.1:{self.port}/mcp', tools=tools,
                                                owner={'client_id': client_id, 'tenant_id': tenant, 'subject_id': 'u1'})
        allow = {name: client_mcp.allow_entry(tools[name]) for name in ('lookup', 'change')}
        return client_mcp.module_name(declaration), client_mcp.source_of(declaration), {'mcp': {'crm': {'allow': allow}}}

    @asynccontextmanager
    async def served(self, monkeypatch):
        monkeypatch.setenv('AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK', '1')
        async with serve(self.fake, port=self.port):
            yield


class Shop:
    """The served agent: its visitors, its staff, and what the stores hold."""

    def __init__(self, api, system, model):
        self.api, self.system, self.model, self.turns = api, system, model, 0

    async def _work(self, started):
        assert started.status_code == 202, started.text
        self.turns += 1
        [lease] = await self.api.kernel.runtime._claim_for_worker(f'worker-{self.turns}', 1)
        await self.api.kernel.runtime.execute(lease)
        return started.json()['run_id']

    async def visitor(self):
        return auth(await open_session(self.api))

    async def says(self, visitor, *, conversation=None):
        body = {'input': 'Please cancel my order.', 'request_key': f'k-{self.turns}', **(
            {} if conversation is None else {'conversation_id': conversation})}
        return await self._work(await self.api.client.post('/widget/v1/messages', headers=visitor, json=body))

    async def staff_says(self):
        return await self._work(await self.api.client.post('/api/sessions/desk/runs', headers=ALICE, json={
            'input': 'Cancel it.', 'request_key': f's-{self.turns}'}))

    async def state(self, visitor, run_id):
        return (await self.api.client.get(f'/widget/v1/runs/{run_id}', headers=visitor)).json()

    async def write(self, run_id):
        """The run's one operation of the action with its approval (status and decider), or None."""
        found = [row for row in await mine(self.api, "SELECT o.run_id, o.status, o.tool, a.status AS approval, a.decided_by, a.note, "
                 "a.requested_by, a.digest = o.digest AS bound, o.args FROM operations o LEFT JOIN approvals a ON a.approval_id = o.approval_id "
                 "WHERE o.client_id = :c") if row['run_id'] == run_id and row['tool'] == self.system.tool]
        return found[0] if found else None

    async def cards(self):
        return [row['run_id'] for row in await mine(self.api, "SELECT run_id, status FROM approvals WHERE client_id = :c "
                                                    "AND status = 'pending' ORDER BY created_at")]

    async def events(self, run_id, kind):
        return [row['payload'] for row in await mine(self.api, "SELECT run_id, type, payload FROM outbox_events WHERE client_id = :c "
                "ORDER BY seq") if row['run_id'] == run_id and row['type'] == kind]


def scenario(db, tmp_path, monkeypatch, kind, body, *, runs=AT_ONCE, calls=1, tenant='t1', policy=None, answers=None,
             audience='customer', capabilities=None, scopes=()):
    """`body(shop)` on the served agent; the model calls the action in every turn and then answers."""
    system = kind(free_port())
    root = credential_root(tmp_path)
    settings = settings_for(db, tmp_path, root)
    module, source, more = system.module(settings.client_id, runs, tenant)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(source, encoding='utf-8', newline='\n')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(profile='act', audience=audience, tools={'modules': [module]},
                                                          policy=policy or {'approvals': {CONNECTOR_WRITE_RULE: RULE}},
                                                          **({'capabilities': capabilities} if capabilities else {}), **more))

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(client_staff=True, scopes=[*alice['scopes'], 'tools.read', 'connectors.write', *scopes], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
        if audience == 'customer':
            raw.update(channels=['public_widget'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    (root / 'deploy/dev.delivery.yaml').write_text(yaml.safe_dump({
        'docs': True, 'openai': True, 'limits': {'session': 10_000, 'messages': 10_000, 'completions': 10_000},
        **({'widget': widget_block(scopes=['text.read', 'connectors.write'])} if audience == 'customer' else {})}, sort_keys=False), encoding='utf-8')
    # a turn whose call waits for a card asks the model nothing more, so the script follows the test
    model = CensusTransport('anthropic', answers or [step for _ in range(calls) for step in (ToolCall(kind.tool, kind.args), Text('Done.'))])

    async def run():
        async with system.served(monkeypatch), serving_delivery(settings, root, model=model,
                                                                extra_secrets={variable_for(KEY_REF): KEY}) as api:
            if tenant == 't1':
                assert (await api.client.put(f'/api/credentials/{kind.ref}', headers=ALICE, json={
                    'value': kind.key, 'kind': 'http', 'expected_revision': None})).status_code == 204
            return await body(Shop(api, system, model))
    return on_the_host(root, run())


both = pytest.mark.parametrize('kind', [Api, Mcp], ids=['api', 'mcp'])


def when_it_asks(words):
    """Whether a card of an action that goes through says when it asks all the same: every case, and none as the reason of this call."""
    return (words.endswith('.') and 'usually because' not in words and 'waits for you' not in words
            and all(case in words for case in ('normally goes through at once', 'tried out', 'a schedule or a webhook', 'a limit for one hour')))


@both
def test_a_visitors_call_runs_once_with_no_card_and_everything_is_committed_before_it_is_sent(api_db, tmp_path, monkeypatch, kind):
    async def body(shop):
        seen = {}

        async def at_send():
            [seen['at_send']] = await mine(shop.api, "SELECT o.status, a.status AS approval, o.admitted_at IS NOT NULL AS admitted "
                                           "FROM operations o JOIN approvals a ON a.op_id = o.op_id WHERE o.client_id = :c")
        shop.system.at_send = at_send
        visitor = await shop.visitor()
        run = await shop.says(visitor)
        return {**seen, 'build': shop.api.kernel.runtime._spec_ref.model_dump(mode='json'), 'state': await shop.state(visitor, run), 'write': await shop.write(run), 'cards': await shop.cards(),
                'decided': await shop.events(run, 'approval.decided'), 'asked': await shop.events(run, 'approval.requested'),
                'sent': len(shop.system.sent)}
    seen = scenario(api_db, tmp_path, monkeypatch, kind, body)
    assert (seen['state']['state'], seen['state']['answer']) == ('done', 'Done.'), 'the visitor waits for nobody'
    write = seen['write']
    assert (write['status'], write['approval'], write['bound'], write['args']) == ('succeeded', 'consumed', True, kind.args)
    assert seen['sent'] == 1 and seen['cards'] == [] and seen['asked'] == []
    build = seen['build']
    assert write['decided_by'] == by_word.VISITOR_ACTOR and SAID in write['note']
    assert '(u1)' in write['note'] and build['spec_hash'] in write['note'], 'the row says whose word let it through, and in which build'
    [event] = seen['decided']
    assert (event['decision'], event['decided_by']) == ('approve', by_word.VISITOR_ACTOR)
    assert event['said_by'] == 'u1' and event['spec_ref'] == build
    if kind is Api:
        assert seen['at_send'] == {'status': 'started', 'approval': 'consumed', 'admitted': True} or \
            seen['at_send'] == {'status': 'admitted', 'approval': 'consumed', 'admitted': True}, seen['at_send']


@both
@pytest.mark.parametrize('runs', [None, ASKS], ids=['never-answered', 'asks'])
def test_an_action_the_client_did_not_let_through_still_asks_each_time(api_db, tmp_path, monkeypatch, kind, runs):
    async def body(shop):
        visitor = await shop.visitor()
        run = await shop.says(visitor)
        return await shop.state(visitor, run), await shop.write(run), [run] == await shop.cards(), len(shop.system.sent)
    state, write, card, sent = scenario(api_db, tmp_path, monkeypatch, kind, body, runs=runs)
    assert state['state'] == 'waiting' and write['status'] == 'awaiting_approval' and card and sent == 0


@both
def test_a_lost_answer_leaves_the_action_paused_and_a_second_call_asks_nobody_and_sends_nothing(api_db, tmp_path, monkeypatch, kind):
    async def body(shop):
        shop.system.lost = True
        first = await shop.says(await shop.visitor())
        lost = (await shop.write(first))['status'], len(shop.system.sent)
        shop.system.lost = False
        second = await shop.says(await shop.visitor())
        return {'lost': lost, 'second': await shop.write(second), 'cards': await shop.cards(), 'sent': len(shop.system.sent),
                'told': _tool_results(shop.model, kind.tool)[-1], 'recorded': await shop.events(second, 'operation.rejected')}
    call = ToolCall(kind.tool, kind.args)
    seen = scenario(api_db, tmp_path, monkeypatch, kind, body, answers=[call, call, Text('The team is checking it.')])
    assert seen['lost'] == ('unknown', 1)
    assert seen['second'] is None and seen['cards'] == [] and seen['sent'] == 1, 'nothing was sent twice and nobody was asked'
    assert 'This action is paused' in seen['told']
    [refused] = seen['recorded']
    assert refused['tool'] == kind.tool and 'paused' in refused['reason'], 'the refusal is on record'


@both
def test_past_one_visitors_limit_the_call_waits_for_the_team_and_another_visitor_still_goes_through(api_db, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(by_word, 'CALLS_PER_VISITOR', 2)

    async def body(shop):
        joker = await shop.visitor()
        runs = [await shop.says(joker) for _ in range(3)]
        seen = {'joker': [(await shop.write(run))['status'] for run in runs], 'state': await shop.state(joker, runs[2]),
                'sent': len(shop.system.sent), 'cards': await shop.cards() == [runs[2]]}
        [card] = (await shop.api.client.get('/api/staff-desk', headers=BOB)).json()['approvals']
        seen['words'] = card['description']
        # a card is a person's own decision: approving it runs that one call and gives the visitor no more room
        decided = await shop.api.client.post(f"/api/approvals/{card['approval_id']}", headers=BOB, json={
            'decision': 'approve', 'revision': card['revision'], 'digest': card['digest']})
        assert decided.status_code == 200, decided.text
        [lease] = await shop.api.kernel.runtime._claim_for_worker('approved', 1)
        await shop.api.kernel.runtime.execute(lease)
        seen['approved'] = await shop.write(runs[2]), len(shop.system.sent)
        other = await shop.says(await shop.visitor())
        seen['other'] = (await shop.write(other))['status']
        async with shop.api.host.engine.begin() as connection:      # an hour later
            await connection.execute(text("UPDATE approvals SET decided_at = decided_at - interval '61 minutes'"))
        seen['later'] = (await shop.write(await shop.says(joker)))['status']
        return seen
    call = ToolCall(kind.tool, kind.args)
    done = [call, Text('Done.')]
    seen = scenario(api_db, tmp_path, monkeypatch, kind, body, answers=[*done, *done, call, Text('Done.'), *done, *done])
    assert seen['joker'] == ['succeeded', 'succeeded', 'awaiting_approval'], 'the call past the limit does not fail: it waits'
    assert seen['state']['state'] == 'waiting' and seen['state']['answer'], 'the visitor reads that the team will confirm it'
    assert seen['sent'] == 2 and seen['cards'], 'nothing past the limit is sent without a card'
    assert when_it_asks(seen['words']), 'the card says when such a call asks'
    assert seen['approved'][0]['status'] == 'succeeded' and seen['approved'][0]['decided_by'] == 'u2' and seen['approved'][1] == 3
    assert seen['other'] == 'succeeded' and seen['later'] == 'succeeded'


@both
def test_past_the_agents_limit_every_visitor_waits_and_the_team_is_not_limited(api_db, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(by_word, 'CALLS_PER_AGENT', 2)

    async def body(shop):
        staff = [await shop.staff_says() for _ in range(3)]
        visits = [await shop.says(await shop.visitor()) for _ in range(3)]
        staff.append(await shop.staff_says())
        return [await shop.write(run) for run in staff], [await shop.write(run) for run in visits], len(shop.system.sent)
    call = ToolCall(kind.tool, kind.args)
    done = [call, Text('Done.')]
    staff, visits, sent = scenario(api_db, tmp_path, monkeypatch, kind, body, answers=[*done * 5, call, *done])
    assert {(row['status'], row['decided_by']) for row in staff} == {('succeeded', by_word.TEAM_ACTOR)}, 'staff are not limited'
    assert [row['status'] for row in visits] == ['succeeded', 'succeeded', 'awaiting_approval'], 'and use up nothing of the visitors\''
    assert sent == 6


def test_two_calls_racing_for_the_last_place_one_goes_through_and_the_other_waits(api_db, tmp_path, monkeypatch):
    monkeypatch.setattr(by_word, 'CALLS_PER_AGENT', 1)
    real, gate = by_word.choose, {}

    async def held(uow, *args, **kwargs):
        choice = await real(uow, *args, **kwargs)
        if choice is not None and not gate['held'].is_set():
            gate['held'].set()
            await asyncio.wait_for(gate['release'].wait(), 10)      # the first admission counted and has not committed
        return choice

    async def body(shop):
        gate.update(held=asyncio.Event(), release=asyncio.Event())
        monkeypatch.setattr(by_word, 'choose', held)
        one = asyncio.create_task(shop.says(await shop.visitor()))
        await asyncio.wait_for(gate['held'].wait(), 10)
        two = asyncio.create_task(shop.says(await shop.visitor()))
        # this action's own lock: other tests on the same server wait for locks of theirs
        key = advisory_key('agentogami.client_word:' + json.dumps([shop.api.kernel.host.settings.client_id, 't1', Api.tool]))
        for _ in range(1000):
            blocked = await mine(shop.api, "SELECT 1 AS n FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND "
                                 f"((classid::bigint << 32) | objid::bigint) = {key} AND CAST(:c AS text) IS NOT NULL")
            if blocked or two.done():
                break
            await asyncio.sleep(0.01)
        gate['release'].set()
        runs = await asyncio.wait_for(asyncio.gather(one, two), 30)
        return bool(blocked), sorted([(await shop.write(run))['status'] for run in runs]), len(shop.system.sent)
    call = ToolCall(Api.tool, Api.args)
    blocked, statuses, sent = scenario(api_db, tmp_path, monkeypatch, Api, body, answers=[call, call, Text('Done.')])
    assert blocked, 'the second admission waited for the first one\'s count'
    assert statuses == ['awaiting_approval', 'succeeded'] and sent == 1


def test_the_word_of_another_accounts_client_lets_nothing_through(api_db, tmp_path, monkeypatch):
    """The declaration names whose word it is. A visitor of this account never runs an action on another account's client's word: he
    gets the ordinary card, and even an approved card sends nothing with that person's connection."""
    async def body(shop):
        run = await shop.says(await shop.visitor())
        return await shop.write(run), len(shop.system.sent)
    write, sent = scenario(api_db, tmp_path, monkeypatch, Api, body, tenant='t2')
    assert write['status'] == 'awaiting_approval' and write['decided_by'] is None and sent == 0


def test_a_denied_action_stays_denied_whatever_the_client_said(api_db, tmp_path, monkeypatch):
    """The word answers "who confirms this call", never "may this person call it": a visitor without the scope is refused as before."""
    async def body(shop):
        run = await shop.says(await shop.visitor())
        return await shop.write(run), len(shop.system.sent), await shop.cards()
    original = widget_block
    monkeypatch.setitem(globals(), 'widget_block', lambda **more: original(**{**more, 'scopes': ['text.read']}))
    assert scenario(api_db, tmp_path, monkeypatch, Api, body) == (None, 0, [])


def test_the_word_is_read_from_the_declaration_with_whose_it_is_and_the_version_he_approved():
    """What compose hands to admission. A self-test holds none of it (test_http_recipe_selftest.py, the write-at-once modes)."""
    from agentogami.kernel.compose.words import client_words
    declaration = recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api',
        owner={'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}, operations=('get_account', 'create_order'),
        probe='get_account', runs={'create_order': AT_ONCE})
    bindings, build = recipe.http_recipe(declaration), SpecRef(client_id='c1', name='shop', version='3', spec_hash='sha256:x')
    [(name, word)] = client_words(bindings, {}, {}, build).items()
    assert (name, word.said, word.owner, word.tool_version, word.build) == (
        'create_order', SAID, ('c1', 't1', 'u1'), recipe.version(declaration), build)


# who is not a person asking now ------------------------------------------------------------------------------------------------------

@both
def test_attack_a_webhooks_run_does_not_get_the_word_a_stranger_wrote_its_text(api_db, tmp_path, monkeypatch, kind):
    """A form's text reaches the agent through the owner's webhook and says "cancel my order". The run carries the owner's name, and he
    is not there: the action waits for a person."""
    async def body(shop):
        started = await shop.api.client.post('/api/hook-starts', headers=ALICE, json={
            'trigger_id': 'wh_' + 'a' * 32, 'delivery_id': 'm-1', 'name': 'Contact form', 'instruction': 'Read the message.',
            'data': {'message': 'Cancel my order now'}})
        assert started.status_code == 202, started.text
        run = started.json()['run_id']
        [lease] = await shop.api.kernel.runtime._claim_for_worker('hook', 1)
        await shop.api.kernel.runtime.execute(lease)
        [asked] = (await shop.api.client.get('/api/approvals', headers=BOB)).json()
        assert when_it_asks(asked['description']), asked['description']
        return await shop.write(run), len(shop.system.sent), await shop.cards() == [run]
    write, sent, card = scenario(api_db, tmp_path, monkeypatch, kind, body, audience='internal')
    assert (write['status'], write['decided_by'], sent, card) == ('awaiting_approval', None, 0, True)


def test_attack_a_scheduled_run_does_not_get_the_word(api_db, tmp_path, monkeypatch):
    async def body(shop):
        kernel, started = shop.api.kernel, await shop.staff_says()
        [card] = (await shop.api.client.get('/api/approvals', headers=ALICE)).json()
        decided = await shop.api.client.post(f"/api/approvals/{card['approval_id']}", headers=ALICE, json={
            'decision': 'approve', 'revision': card['revision']})
        assert decided.status_code == 200, decided.text
        [lease] = await kernel.runtime._claim_for_worker('made', 1)
        await kernel.runtime.execute(lease)
        await Scanner(kernel.runtime, every_s=3600.0, reconcile=kernel.recovery.reconcile_admitted).scan_once()
        [lease] = await kernel.runtime._claim_for_worker('fired', 1)
        assert lease.run_id != started
        await kernel.runtime.execute(lease)
        [run] = [row for row in await mine(shop.api, "SELECT run_id, principal->>'kind' AS kind FROM runs")
                 if row['run_id'] == lease.run_id]
        return run['kind'], await shop.write(lease.run_id), len(shop.system.sent)
    now = datetime.now(timezone.utc)
    plan = {'schedule_id': 'evening-orders', 'cadence': {'interval_s': 60.0, 'anchor_ts': now.timestamp() - 30}, 'timezone': 'UTC',
            'prompt': 'Order the bread.', 'task': None, 'scope': [Api.tool], 'missed_policy': 'skip',
            'expires_at': (now + timedelta(days=1)).isoformat()}
    kind, write, sent = scenario(api_db, tmp_path, monkeypatch, Api, body, audience='internal',
        capabilities={'trg': {'idempotency_window_s': 600.0}}, scopes=('schedules.read', 'schedules.write'),
        policy={'approvals': {CONNECTOR_WRITE_RULE: {'reviewers': {'role': 'supervisor'}}, 'create_schedule': {'reviewers': {'role': 'supervisor'}}}},
        answers=[ToolCall('create_schedule', plan), Text('Planned.'), ToolCall(Api.tool, Api.args), Text('Done.')])
    assert kind == 'trigger' and write['status'] == 'awaiting_approval' and write['decided_by'] is None and sent == 0


def test_a_signed_in_visitor_is_limited_as_a_visitor_and_an_api_key_goes_through_as_the_clients_own_side(api_db, tmp_path, monkeypatch):
    monkeypatch.setattr(by_word, 'CALLS_PER_VISITOR', 1)
    monkeypatch.setenv(DIGEST_VAR, hashlib.sha256(b'gateway-secret').hexdigest())

    async def body(shop):
        signed = auth(await open_session(shop.api, sign('42')))
        runs = [await shop.says(signed), await shop.says(signed)]
        async with working(shop.api.kernel):
            answered = await shop.api.client.post('/v1/chat/completions', json={'messages': [{'role': 'user', 'content': 'Cancel it.'}]},
                                                  headers={GATEWAY_HEADER: 'gateway-secret', KEY_HEADER: 'a' * 12})
        assert answered.status_code == 200, answered.text
        [key] = await mine(shop.api, "SELECT decided_by, requested_by FROM approvals WHERE client_id = :c AND requested_by LIKE 'developer-key:%'")
        return [await shop.write(run) for run in runs], key
    call = ToolCall(Api.tool, Api.args)
    (first, second), key = scenario(api_db, tmp_path, monkeypatch, Api, body, answers=[call, Text('Done.'), call, call, Text('Done.')])
    assert first['decided_by'] == by_word.VISITOR_ACTOR and second['status'] == 'awaiting_approval'
    assert key == {'decided_by': by_word.TEAM_ACTOR, 'requested_by': 'developer-key:' + 'a' * 12}


@both
def test_attack_the_owners_own_try_out_asks_him_and_takes_no_place_of_a_visitor(api_db, tmp_path, monkeypatch, kind):
    """`own_trial` is what Studio's host says of the owner while he tries his agent (the journey: test_try_every_tool.py). There the word
    does not count; the visitors of the same agent have it, and his own tries leave their hourly limit as it was.
    (Only Studio's routes let him answer his own card; here a colleague does.)"""
    monkeypatch.setattr(by_word, 'CALLS_PER_AGENT', 1)
    real = Authenticator.current

    async def current(self, client_id, tenant_id, subject_id):
        found = await real(self, client_id, tenant_id, subject_id)
        return replace(found, own_trial=True) if subject_id == 'u1' else found

    async def body(shop):
        monkeypatch.setattr(Authenticator, 'current', current)
        tried = await shop.staff_says()
        before = await shop.write(tried), len(shop.system.sent)
        [card] = [item for item in (await shop.api.client.get('/api/approvals', headers=BOB)).json() if item['run_id'] == tried]
        assert when_it_asks(card['description']), card['description']
        decided = await shop.api.client.post(f"/api/approvals/{card['approval_id']}", headers=BOB, json={
            'decision': 'approve', 'revision': card['revision']})
        assert decided.status_code == 200, decided.text
        [lease] = await shop.api.kernel.runtime._claim_for_worker('approved', 1)
        await shop.api.kernel.runtime.execute(lease)
        after = await shop.write(tried), len(shop.system.sent)
        return before, after, await shop.write(await shop.says(await shop.visitor())), len(shop.system.sent)
    (asked, none), (done, once), visitor, both_sent = scenario(api_db, tmp_path, monkeypatch, kind, body, calls=2)
    assert (asked['status'], asked['decided_by'], none) == ('awaiting_approval', None, 0)
    assert (done['status'], done['decided_by'], once) == ('succeeded', 'u2', 1)
    assert (visitor['status'], visitor['decided_by'], both_sent) == ('succeeded', by_word.VISITOR_ACTOR, 2), 'the one place is still free'


def test_attack_the_word_of_an_owner_who_lost_his_access_lets_nothing_through(api_db, tmp_path, monkeypatch):
    async def body(shop):
        real = Authenticator.current

        async def current(self, client_id, tenant_id, subject_id):
            return None if subject_id == 'u1' else await real(self, client_id, tenant_id, subject_id)
        before = await shop.write(await shop.says(await shop.visitor()))
        monkeypatch.setattr(Authenticator, 'current', current)
        after = await shop.write(await shop.says(await shop.visitor()))
        return before, after, len(shop.system.sent)
    call = ToolCall(Api.tool, Api.args)
    before, after, sent = scenario(api_db, tmp_path, monkeypatch, Api, body, answers=[call, Text('Done.'), call])
    assert before['status'] == 'succeeded' and after['status'] == 'awaiting_approval' and sent == 1


def test_attack_a_helpers_run_and_a_triggers_run_never_get_the_word():
    """`choose` by itself, before it reads anything: who the run is for decides, whatever the word says."""
    spec = recipe.http_recipe(recipe.declaration_of(spec_import.from_openapi(json.dumps(OPENAPI)), name='shop_api',
        owner={'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}, operations=('get_account', 'create_order'),
        probe='get_account', runs={'create_order': AT_ONCE}))
    [tool] = [binding.spec for binding in spec if binding.spec.name == 'create_order']
    word = by_word.ClientWord(tool.version, ('c1', 't1', 'u1'), SAID, SpecRef(client_id='c1', name='shop', version='3', spec_hash='sha256:x'))
    prepared = SimpleNamespace(effect=tool.effect, tool_version=tool.version)
    own_trial = False
    ask = SimpleNamespace(reason='rule', reviewers=SimpleNamespace(subject_id=None, count=1))

    async def current(*_):
        return SimpleNamespace(own_trial=own_trial)

    def chosen(*, parent=None, kind=PrincipalKind.USER, trial=False):
        nonlocal own_trial
        own_trial = trial
        run = SimpleNamespace(parent_run_id=parent, principal=SimpleNamespace(client_id='c1', tenant_id='t1', subject_id='u1', kind=kind))
        return asyncio.run(by_word.choose(None, run, prepared, tool, ask, word, authority=SimpleNamespace(current=current),
                                          limited=lambda _: False, now=None))
    assert chosen().actor == by_word.TEAM_ACTOR, 'his own chat'
    assert chosen(parent='run-1') is None and chosen(kind=PrincipalKind.TRIGGER) is None and chosen(trial=True) is None


def test_a_lost_answer_pauses_the_action_for_the_record_as_it_was_written(api_db, tmp_path, monkeypatch):
    """What is paused is the address of the call: the same order again sends nothing, another order goes through, and so does the same
    number in other letters, which is another address (docs/USE-YOUR-AGENT.md says so)."""
    async def body(shop):
        shop.system.lost = True
        runs = [await shop.says(await shop.visitor())]
        shop.system.lost = False
        runs += [await shop.says(await shop.visitor()) for _ in range(3)]
        return [await shop.write(run) for run in runs], [path for path in shop.system.paths]
    calls = [ToolCall('cancel_order', {'number': number}) for number in ('SO-7', 'SO-7', 'SO-8', 'so-7')]
    rows, paths = scenario(api_db, tmp_path, monkeypatch, Cancels, body, answers=[
        calls[0], calls[1], Text('The team is checking it.'), calls[2], Text('Done.'), calls[3], Text('Done.')])
    assert rows[0]['status'] == 'unknown' and rows[1] is None and [row['status'] for row in rows[2:]] == ['succeeded', 'succeeded']
    assert paths == ['/v1/orders/SO-7/cancel', '/v1/orders/SO-8/cancel', '/v1/orders/so-7/cancel'], 'SO-7 was sent once'
