"""A staff rule may approve a built agent's `send_email` like a connector write, and never an email the
capability would refuse (Postgres; the fake SMTP server of the email tests, nothing leaves the process).

- a rule made from a real card, conditioned on the recipient (`to`), with its required daily count: a matching email is sent
  once with no card, and its approval row says it was decided by the rule;
- another recipient (outside the rule) and a used-up daily count get the ordinary card, and nothing is sent for them;
- the capability's own guards run before any approval question: a recipient off the agent's list, a recipient off the mail
  account card's own list, and the run's `max_per_run` are refused even when a rule matches: no approval row, nothing sent, and
  the model reads why.
"""
import httpx
import pytest
import yaml
from sqlalchemy import text

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_email_capability import DESTINATION, PASSWORD, REF, RULE, _Turns
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.fakes.smtp import FakeSmtp

pytestmark = pytest.mark.postgres

ANA, BOB_MAIL, EVE = 'ana@client.example', 'bob@client.example', 'eve@client.example'


def mail(to, body='Your order is ready.'):
    return ToolCall('send_email', {'to': to, 'subject': 'Your order', 'body': body})


def _root(tmp_path, email):
    root = credential_root(tmp_path)

    def spec(raw):
        raw.update(profile='act', audience='customer', tools={'modules': []}, capabilities={'email': email})
        raw['policy'] = {'approvals': {CONNECTOR_WRITE_RULE: RULE}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        alice, bob = raw['identity']['tokens'][:2]
        alice.update(client_staff=True, scopes=[*alice['scopes'], 'connectors.write'], roles=['supervisor'])
        bob.update(client_staff=True, roles=['supervisor'])
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    (root / 'deploy/dev.email.yaml').write_text(yaml.safe_dump({'account': 't1', 'user': 'u1'}), encoding='utf-8')
    return root


class _Mail(_Turns):
    async def approvals(self):
        async with self.host.engine.connect() as connection:
            rows = (await connection.execute(text(
                "SELECT a.run_id, a.status, a.decided_by, a.status_reason, a.note, o.status AS op FROM approvals a "
                "LEFT JOIN operations o ON o.op_id = a.op_id WHERE a.tool = 'send_email' AND a.client_id = :client "
                "ORDER BY a.created_at"), {'client': self.settings.client_id})).mappings().all()
        return [dict(row) for row in rows]

    async def rule_from(self, run_id, conditions, max_per_day):
        """BOB (client staff, a supervisor) sets a rule from that run's card through the staff's own function, the one the
        served staff route calls (this host serves no staff desk: the export does not carry email yet)."""
        from starlette.requests import Request
        from agentogami.kernel.policy import by_rule
        from agentogami.kernel.policy.approval_rules import RuleDraft
        [card] = await self.cards(run_id)
        request = Request({'type': 'http', 'method': 'POST', 'path': '/', 'query_string': b'',
                           'headers': [(b'authorization', BOB['Authorization'].encode())]})
        staff = self.authenticator.authenticate(request)
        rule = await by_rule.add(self.kernel.host.units, self.authenticator, staff, from_approval=card['approval_id'],
                                 draft=RuleDraft.model_validate({'conditions': conditions, 'max_per_day': max_per_day}),
                                 set_by='staff-bob', now=self.kernel.clock)
        return rule.model_dump(mode='json')


def _run(api_db, tmp_path_factory, replies, scenario, *, email=None, card_recipients=('@client.example',)):
    tmp_path = tmp_path_factory.mktemp('email-rule')
    root = _root(tmp_path, email or {'account': REF, 'allowed_recipients': [ANA, BOB_MAIL]})
    settings = settings_for(api_db, tmp_path, root)
    server = FakeSmtp(password=PASSWORD)
    model = CensusTransport('anthropic', replies)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def run():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   _email_session=server.open_session) as kernel:
                authenticator = await authenticator_for(kernel)
                app = create_app(kernel, authenticator)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://email.test') as api:
                    stored = await api.put(f'/api/credentials/{REF}', headers=ALICE, json={
                        'value': PASSWORD, 'kind': 'smtp', 'expected_revision': None,
                        'destination': {**DESTINATION, 'allowed_recipients': list(card_recipients)}})
                    assert stored.status_code == 204, stored.text
                    turns = _Mail(api, kernel, host, settings)
                    turns.authenticator = authenticator
                    await scenario(turns, server, model)
    on_the_host(root, run())


def test_a_rule_on_the_recipient_sends_a_matching_email_once_and_anything_else_gets_the_card(api_db, tmp_path_factory):
    replies = [mail(ANA, 'First, on its card.'),
               mail(ANA, 'Second, by rule.'), Text('Sent.'),
               mail(BOB_MAIL, 'Outside the rule.'),
               mail(ANA, 'The day is used up.')]

    async def scenario(t, server, model):
        first = await t.turn('first', 'first')
        rule = await t.rule_from(first, [{'arg': 'to', 'op': 'equals', 'value': ANA}], 1)
        by_rule = await t.turn('by-rule', 'by-rule')
        assert await t.cards(by_rule) == [], 'a matching email waits on no card'
        assert [m.get_content().strip() for m in server.delivered] == ['Second, by rule.'], 'sent once, exactly that'
        outside = await t.turn('outside', 'outside')
        used_up = await t.turn('used-up', 'used-up')
        assert len(await t.cards(outside)) == 1 and len(await t.cards(used_up)) == 1, 'the ordinary card'
        assert len(server.delivered) == 1, 'nothing is sent for a card nobody decided'
        rows = {row['run_id']: row for row in await t.approvals()}
        decided = rows[by_rule]
        assert decided['decided_by'] == f"rule:{rule['rule_id']}" and decided['status_reason'] == 'rule', decided
        assert decided['status'] == 'consumed' and decided['op'] == 'succeeded', decided
        assert rule['rule_id'] in decided['note'] and 'staff-bob' in decided['note']
        for run in (first, outside, used_up):
            assert rows[run]['status'] == 'pending' and rows[run]['decided_by'] is None, rows[run]
    _run(api_db, tmp_path_factory, replies, scenario)


def test_a_matching_rule_never_approves_an_email_the_capability_refuses(api_db, tmp_path_factory):
    """The attack: a rule that matches each recipient, but the recipient is off the agent's list (EVE), or off the mail account
    card's own list (BOB_MAIL: the card allows only ANA). Refused before any approval question: no approval row, no card, no
    connection, and the model reads why."""
    replies = [mail(ANA, 'On its card.'),
               mail(EVE, 'Off the agent list.'), Text('I could not send it.'),
               mail(BOB_MAIL, 'Off the card list.'), Text('I could not send it.')]

    async def scenario(t, server, model):
        first = await t.turn('first', 'first')
        await t.rule_from(first, [{'arg': 'to', 'op': 'one_of', 'value': [ANA, BOB_MAIL, EVE]}], 10)
        before = len(await t.approvals())
        eve = await t.turn('eve', 'eve')
        assert 'not on the list of recipients the client set' in model.requests[-1].body.decode()
        bob = await t.turn('bob', 'bob')
        assert 'not on the list of recipients the client set for this mail account' in model.requests[-1].body.decode()
        assert len(await t.approvals()) == before, 'no approval row is written for a refused email'
        assert await t.cards(eve) == [] and await t.cards(bob) == []
        assert not server.sessions and not server.delivered, 'nothing was sent and no connection was opened'
        assert [row['status'] for row in await t.ops()] == ['awaiting_approval'], 'only the first card; a refused email is never admitted'
    _run(api_db, tmp_path_factory, replies, scenario, card_recipients=(ANA,))


def test_a_matching_rule_never_approves_an_email_over_the_runs_limit(api_db, tmp_path_factory):
    replies = [mail(ANA, 'On its card.'),
               mail(ANA, 'One, by rule.'), mail(ANA, 'Two, over the limit.'), Text('Done.')]

    async def scenario(t, server, model):
        first = await t.turn('first', 'first')
        await t.rule_from(first, [{'arg': 'to', 'op': 'equals', 'value': ANA}], 10)
        run = await t.turn('two', 'two')
        assert 'already sent 1 emails' in model.requests[-1].body.decode()
        assert [m.get_content().strip() for m in server.delivered] == ['One, by rule.']
        rows = [row for row in await t.approvals() if row['run_id'] == run]
        assert [row['decided_by'][:5] for row in rows] == ['rule:'], 'one approval by rule, none for the refused email'
        assert await t.cards(run) == []
    _run(api_db, tmp_path_factory, replies, scenario,
         email={'account': REF, 'allowed_recipients': [ANA, BOB_MAIL], 'max_per_run': 1})
