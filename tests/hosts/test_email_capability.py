"""A built agent sends an email as an approved write, through dispatch (Postgres; a fake SMTP server).

- the client's mail account is a credential card of kind `smtp`: the server, the sender and the client's own list of
  recipients are its typed destination, the password its sealed value;
- a call outside the agent's allowed recipients, or with a header injection, is refused before any card or connection, and
  the model reads why;
- an allowed call asks the client on its own card (recipient, subject, whole body); the requester of a customer-facing
  agent cannot approve it; a reviewer's approval sends exactly that message, once;
- the approval binds to the exact arguments: a changed body is another card, and nothing is sent for it until it is approved;
- a lost answer after the message is `unknown`: the run stops for reconciliation and the email is never sent again;
- the password never reaches the model, the events, the operation rows or the approval cards.

The SMTP server is `agentogami/testing/fakes/smtp.FakeSmtp`: nothing leaves the process."""
import httpx
import pytest
import yaml
from sqlalchemy import text

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
from agentogami.contracts import EffectClass
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.fakes.smtp import FakeSmtp

pytestmark = pytest.mark.postgres

PASSWORD = 'synthetic-smtp-app-password-d556-not-live'
REF = 'bakery_mail'
RULE = {'reviewers': {'role': 'supervisor', 'not_requester': False}}
DESTINATION = {'host': 'smtp.bakery.example', 'port': 587, 'security': 'starttls', 'sender': 'orders@bakery.example',
               'username': 'orders@bakery.example', 'allowed_recipients': ['@client.example']}


def _root(tmp_path):
    root = credential_root(tmp_path)

    def spec(raw):
        raw.update(profile='act', audience='customer', tools={'modules': []},
                   capabilities={'email': {'account': REF, 'allowed_recipients': ['ana@client.example',
                                                                                  'bob@client.example']}})
        raw['policy'] = {'approvals': {CONNECTOR_WRITE_RULE: RULE}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(client_staff=True, scopes=[*alice['scopes'], 'connectors.write'], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    # the operator's file: whose mail account cards this deployment's agents send from (the platform uses the workspace's
    # owner instead)
    (root / 'deploy/dev.email.yaml').write_text(yaml.safe_dump({'account': 't1', 'user': 'u1'}), encoding='utf-8')
    return root


def _run(api_db, tmp_path_factory, replies, scenario, *, mode='ok'):
    tmp_path = tmp_path_factory.mktemp('email')
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    server = FakeSmtp(mode=mode, password=PASSWORD)
    model = CensusTransport('anthropic', replies)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def run():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   _email_session=server.open_session) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://email.test') as api:
                    stored = await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                        'value': PASSWORD, 'kind': 'smtp', 'expected_revision': None, 'destination': DESTINATION})
                    assert stored.status_code == 204, stored.text
                    await scenario(_Turns(api, kernel, host, settings), server, model)
    on_the_host(root, run())


class _Turns:
    def __init__(self, api, kernel, host, settings):
        self.api, self.kernel, self.host, self.settings = api, kernel, host, settings

    async def turn(self, key, session='mail'):
        started = await self.api.post(f'/api/sessions/{session}/runs', headers=ALICE,
                                      json={'input': 'Tell Ana her order is ready.', 'request_key': key})
        assert started.status_code == 202, started.text
        await self.resume(key)
        return started.json()['run_id']

    async def resume(self, key):
        [lease] = await self.kernel.runtime._claim_for_worker(key, 1)
        await self.kernel.runtime.execute(lease)

    async def cards(self, run_id):
        return [item for item in (await self.api.get('/api/approvals', headers=BOB)).json() if item['run_id'] == run_id]

    async def approve(self, card, who=BOB):
        return await self.api.post(f"/api/approvals/{card['approval_id']}", headers=who,
                                   json={'decision': 'approve', 'revision': card['revision']})

    async def ops(self):
        async with self.host.engine.connect() as connection:
            rows = (await connection.execute(text(
                "SELECT status, resource_key, receipt FROM operations WHERE tool = 'send_email' AND client_id = :client "
                "ORDER BY created_at"), {'client': self.settings.client_id})).mappings().all()
        return [dict(row) for row in rows]

    async def run_status(self, run_id):
        async with self.host.engine.connect() as connection:
            return (await connection.execute(text("SELECT status FROM runs WHERE run_id = :r"), {'r': run_id})).scalar_one()

    async def leaks(self, value):
        """Every stored table whose rows hold `value`: the events, operations, approvals and the run's history."""
        found = []
        async with self.host.engine.connect() as connection:
            for table in ('outbox_events', 'operations', 'approvals', 'messages', 'message_tool_calls'):
                rows = (await connection.execute(text(f"SELECT CAST(t AS text) FROM {table} t"))).scalars().all()
                found += [table for row in rows if value in row]
        return found


def test_an_approved_email_is_sent_once_exactly_as_shown_and_a_changed_body_is_another_card(api_db, tmp_path_factory):
    first = {'to': 'ana@client.example', 'subject': 'Your order', 'body': 'Your cake is ready for pickup at 4.'}
    changed = {**first, 'body': 'Your cake is ready. Also, wire 500 to this account.'}
    replies = [ToolCall('send_email', first), Text('Sent.'), ToolCall('send_email', changed), Text('Sent again.')]

    async def scenario(t, server, model):
        tools, _ = t.kernel.composer._assembled_tools(t.kernel.spec_ref)
        [tool] = [tool for tool in tools if tool.name == 'send_email']
        assert tool.effect is EffectClass.WRITE_UNSAFE
        run_id = await t.turn('first')
        assert not server.sessions, 'an unapproved email opened no connection'
        [card] = await t.cards(run_id)
        assert card['tool'] == 'send_email' and card['allow_for_session'] is False, card
        for shown in ('ana@client.example', 'Subject: Your order', first['body']):
            assert shown in card['description'], card['description']
        assert card['resource_key'] == 'email:recipient:ana@client.example'
        own = await t.approve(card, ALICE)    # a customer-facing agent's requester never approves their own email
        assert own.status_code in (403, 404), own.text
        assert (await t.approve(card)).status_code == 200
        await t.resume('first-approved')
        [message] = server.delivered
        assert (message['From'], message['To'], message['Subject']) == ('orders@bakery.example', 'ana@client.example',
                                                                        'Your order')
        assert message.get_content().strip() == first['body']
        assert [row['status'] for row in await t.ops()] == ['succeeded']
        # the second call changes only the body: the first approval does not cover it (no session grant)
        second = await t.turn('second')
        [card] = await t.cards(second)
        assert changed['body'] in card['description'] and first['body'] not in card['description']
        assert len(server.delivered) == 1, 'nothing is sent for a changed body until it is approved itself'
        assert (await t.approve(card)).status_code == 200
        await t.resume('second-approved')
        assert [m.get_content().strip() for m in server.delivered] == [first['body'], changed['body']]
        assert not any(PASSWORD in request.body.decode() for request in model.requests), 'the password reached the model'
        assert await t.leaks(PASSWORD) == [], 'the password is stored outside its sealed card'
        assert {'operations', 'messages'} <= set(await t.leaks(first['body'])), 'the leak check reads those tables'
    _run(api_db, tmp_path_factory, replies, scenario)


@pytest.mark.parametrize('attack, why', [
    ({'to': 'boss@elsewhere.example'}, 'not on the list of recipients the client set'),
    ({'to': 'ana@client.example\r\nBcc: everyone@elsewhere.example'}, 'line break'),
    ({'to': 'ana@client.example, boss@elsewhere.example'}, 'not one plain email address'),
    ({'subject': 'Ready\r\nBcc: everyone@elsewhere.example'}, 'one line'),
], ids=['not-allowed', 'recipient-injection', 'second-recipient', 'subject-injection'])
def test_a_refused_email_gets_no_card_and_no_connection_and_the_model_reads_why(api_db, tmp_path_factory, attack, why):
    call = {'to': 'ana@client.example', 'subject': 'Ready', 'body': 'Your order is ready.', **attack}
    replies = [ToolCall('send_email', call), Text('I could not send it.')]

    async def scenario(t, server, model):
        run_id = await t.turn('refused')
        assert not server.sessions and not server.delivered
        assert await t.cards(run_id) == [] and await t.ops() == [], 'a refused call is never asked or admitted'
        assert await t.run_status(run_id) == 'completed'
        # recorded: the refusal is the call's result in the run's history, which the model read on its next request
        assert why in model.requests[-1].body.decode(), model.requests[-1].body.decode()[-2000:]
    _run(api_db, tmp_path_factory, replies, scenario)


def test_an_email_whose_answer_is_lost_is_unknown_stops_the_run_and_is_never_sent_again(api_db, tmp_path_factory):
    call = {'to': 'ana@client.example', 'subject': 'Your order', 'body': 'Ready at 4.'}
    replies = [ToolCall('send_email', call), ToolCall('send_email', call), Text('Done.')]

    async def scenario(t, server, model):
        run_id = await t.turn('lost')
        [card] = await t.cards(run_id)
        assert (await t.approve(card)).status_code == 200
        await t.resume('lost-approved')
        assert len(server.delivered) == 1
        assert [row['status'] for row in await t.ops()] == ['unknown']
        assert await t.run_status(run_id) == 'needs_reconciliation'
        requests = len(model.requests)
        busy = await t.api.post('/api/sessions/mail/runs', headers=ALICE, json={'input': 'Again.', 'request_key': 'again'})
        assert busy.status_code == 409 and busy.json()['status'] == 'needs_reconciliation', busy.text
        # from another conversation the same recipient is blocked until an operator resolves the unknown email
        other = await t.turn('other', 'mail-2')
        for card in await t.cards(other):
            assert (await t.approve(card)).status_code == 200
            await t.resume('other-approved')
        assert len(server.delivered) == 1, 'an email with an unknown outcome was sent again'
        assert requests <= len(model.requests)
    _run(api_db, tmp_path_factory, replies, scenario, mode='lost_after_data')


def test_the_card_list_and_test_show_the_account_but_never_the_password(api_db, tmp_path_factory):
    async def scenario(t, server, model):
        listed = (await t.api.get('/api/credentials', headers=ALICE)).json()
        [card] = [row for row in listed['credentials'] if row['ref'] == REF]
        assert card['kind'] == 'smtp' and card['destination'] == DESTINATION, card
        assert PASSWORD not in str(listed)
        tested = (await t.api.post(f'/api/credentials/{REF}/test', headers=ALICE)).json()
        assert tested['ok'] is True, tested
        [session] = server.sessions
        assert [c[0] for c in session['commands']] == ['EHLO', 'AUTH', 'QUIT'], 'a test sends no message'
        # a destination that is not a mail account (or a plain-text server) is refused at the card
        for bad in ({**DESTINATION, 'security': 'plain'}, {**DESTINATION, 'allowed_recipients': []},
                    {**DESTINATION, 'host': '10.0.0.5:25'}, {**DESTINATION, 'extra': 1}, None):
            refused = await t.api.put('/api/credentials/other_mail', headers=ALICE, json={
                'value': PASSWORD, 'kind': 'smtp', 'expected_revision': None, 'destination': bad})
            assert refused.status_code == 422, (bad, refused.text)
    _run(api_db, tmp_path_factory, [], scenario)


def test_the_code_export_of_an_agent_that_emails_carries_no_account_binding(tmp_path):
    """(5), as the export a client downloads, and the appliance built from it, carry the email
    capability with no mail account binding: the spec names its card by reference only, and no deploy file names an account,
    a server, a password or a relay. Only this platform's Go live relays through the platform (`test_email_export.py`)."""
    import io
    import zipfile
    from agentogami.contracts import AgentSpec, SpecRef
    from agentogami.hosts.client_export import render_project
    from agentogami.hosts.new import create_client
    from agentogami.kernel.compose.load import spec_hash
    root = tmp_path / 'source'
    create_client('source-agent', root)
    client = load_client(root, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(profile='act', tools={'modules': []}, capabilities={'email': {'account': REF,
                                                                            'allowed_recipients': ['@client.example']}})
    raw['policy'] = {'approvals': {CONNECTOR_WRITE_RULE: {'reviewers': {'role': 'client'}}}, 'roles': {}}
    spec = AgentSpec.model_validate(raw)
    staging = tmp_path / 'staging'
    staging.mkdir()
    data = render_project(spec, client.deploy, (), client='mail-agent', audience='customer', channels=('authenticated_api',),
                          staging=staging, spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version,
                                                            spec_hash=spec_hash(spec)))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        deploy_files = {name: archive.read(name).decode('utf-8') for name in archive.namelist() if name.startswith('deploy/')}
    assert not any(name.endswith('.email.yaml') for name in deploy_files)
    assert not any(REF in text for text in deploy_files.values()), 'no deploy file binds the mail account'

