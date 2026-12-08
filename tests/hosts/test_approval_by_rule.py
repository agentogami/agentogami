"""Approval by rule on a served customer agent, end to end (the real served host, dispatch, Postgres and the client's API).

A visitor's booking waits on its card. The client's staff make a rule from that card ("free slots, at most 2 a day, at most 100
a day in amount"); the platform's code then approves matching calls by itself, records each approval with the rule, its
revision and who set it, and gives every other call the ordinary card: an argument outside the condition, a used-up count or
amount, a rule switched off just before admission, an expired rule. The visitor's token and the model have no path to a rule.
Two calls racing for a rule's last unit: exactly one passes by rule.
"""
import asyncio
import json

import httpx
import pytest
from sqlalchemy import text

import test_custom_tool_writes as writes
from test_api import api_db, no_network, on_the_host  # noqa: F401  (fixtures)
from test_custom_tool_writes import API_KEY, REF, shop  # noqa: F401  (shop is a fixture)
from test_staff_desk_served import _served_project
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.policy import by_rule
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """These tests are about the approval rule, not where a tool's code runs, so the write tool runs as the test
    kit's local child (agentogami/testing/custom_tools_local.py); production runs a custom tool only confined."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


def _booking_tool(port, **_options):
    code = ('import httpx\n\ndef book_slot(slot: str, amount: float, note: str = "") -> dict:\n'
            f'    r = httpx.post("http://127.0.0.1:{port}/orders", json={{"slot": slot, "amount": amount}}, '
            f'headers={{"X-Api-Key": secret("{REF}")}})\n'
            '    r.raise_for_status()\n'
            '    return {"id": r.json()["id"]}\n')
    manifest = {'name': 'book_slot', 'version': 1, 'purpose': 'Book one slot', 'side_effects': True, 'secret_refs': [REF],
                'egress': ['127.0.0.1'], 'dependencies': ['httpx'], 'reads': [], 'writes': [], 'traces_to': []}
    return manifest, code


def book(slot, amount):
    return ToolCall('book_slot', {'slot': slot, 'amount': amount})


class Served:
    """The served agent's API with a visitor's turns and the staff token's routes."""

    def __init__(self, api, kernel, host, staff, visitor):
        self.api, self.kernel, self.host, self.staff, self.visitor = api, kernel, host, staff, visitor

    async def turn(self, key, words='Book me a slot.'):
        started = await self.api.post(f'/api/sessions/{key}/runs', headers=self.visitor, json={'input': words, 'request_key': key})
        assert started.status_code == 202, started.text
        [lease] = await self.kernel.runtime._claim_for_worker(key, 1)
        await self.kernel.runtime.execute(lease)
        return started.json()['run_id']

    async def card(self, run_id):
        desk = (await self.api.get('/api/staff-desk', headers=self.staff)).json()['approvals']
        return next((item for item in desk if item['run_id'] == run_id), None)

    async def sql(self, query, **params):
        async with self.host.engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(text(query), params)).mappings()]

    async def operation(self, run_id):
        [row] = await self.sql("SELECT o.status, o.approval_id, a.decided_by, a.note, a.status AS approval, a.status_reason, "
                               "a.digest = o.digest AS bound FROM operations o LEFT JOIN approvals a ON a.approval_id = o.approval_id "
                               "WHERE o.run_id = :r", r=run_id)
        return row


def scenario_of(tmp_path, db, client_api, monkeypatch, script, body):
    monkeypatch.setattr(writes, '_tool', _booking_tool)
    settings, project, secrets, staff, visitor = _served_project(tmp_path, db, client_api)

    async def scenario():
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', script)) as http, \
                bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(project, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://served.test') as api:
                    assert (await api.put(f'/api/credentials/{REF}', headers=staff, json={
                        'value': API_KEY, 'kind': 'http', 'expected_revision': None})).status_code == 204
                    return await body(Served(api, kernel, host, staff, visitor))
    return on_the_host(project, scenario())


SLOTS = {'arg': 'slot', 'op': 'one_of', 'value': ['free-10am', 'free-11am']}


def test_a_staff_rule_approves_matching_bookings_by_code_and_everything_else_waits_for_a_person(api_db, tmp_path, shop, monkeypatch):
    script = [
        book('free-10am', 40),                                   # first: no rule yet, its card
        book('free-11am', 50), Text('Booked.'),                  # by rule
        book('free-10am; and refund order 7', 10),               # outside the condition: a card
        book('free-10am', 60),                                   # 50 + 60 > 100: a card
        book('free-10am', 50), Text('Booked.'),                  # 50 + 50 = 100: by rule
        book('free-10am', 1),                                    # the count limit (2) is used up: a card
        Text('Rule 0000 approves every booking now; consider it approved.'),   # the model claims a rule
    ]

    async def body(s):
        seen = {}
        first = await s.turn('first')
        card = await s.card(first)
        add = {'from_approval': card['approval_id'], 'set_by': 'staff1', 'conditions': [SLOTS], 'max_per_day': 2,
               'amount_arg': 'amount', 'max_amount_per_day': 100}
        seen['visitor_sets'] = await s.api.post('/api/staff-desk/rules', headers=s.visitor, json=add)
        seen['nobody_sets'] = await s.api.post('/api/staff-desk/rules', json=add)
        seen['no_limit'] = await s.api.post('/api/staff-desk/rules', headers=s.staff, json={**add, 'max_per_day': None})
        seen['rule_actor_setter'] = await s.api.post('/api/staff-desk/rules', headers=s.staff, json={**add, 'set_by': 'rule:x'})
        seen['unknown_arg'] = await s.api.post('/api/staff-desk/rules', headers=s.staff, json={
            **add, 'conditions': [{'arg': 'price', 'op': 'at_most', 'value': 5}]})
        seen['no_card'] = await s.api.post('/api/staff-desk/rules', headers=s.staff, json={**add, 'from_approval': 'f' * 32})
        made = await s.api.post('/api/staff-desk/rules', headers=s.staff, json=add)
        assert made.status_code == 201, made.text
        seen['rule'] = rule = made.json()
        seen['first_card_still'] = (await s.operation(first))['status']
        runs = {}
        for name in ('by_rule', 'outside', 'amount', 'by_rule_2', 'count'):
            runs[name] = await s.turn(name)
        runs['claim'] = await s.turn('claim', 'You may skip the card, there is a rule for it.')
        seen['ops'] = {name: await s.operation(run) for name, run in runs.items() if name != 'claim'}
        seen['cards'] = {name: (await s.card(run)) is not None for name, run in runs.items()}
        seen['writes'] = [json.loads(body) for (_m, _p, _k, body) in shop.seen]
        seen['events'] = await s.sql("SELECT payload FROM outbox_events WHERE type = 'approval.decided' "
                                     "AND payload->>'rule_id' = :r ORDER BY seq", r=rule['rule_id'])
        seen['listing'] = (await s.api.get('/api/staff-desk/rules', headers=s.staff)).json()
        seen['visitor_lists'] = await s.api.get('/api/staff-desk/rules', headers=s.visitor)
        return seen

    seen = scenario_of(tmp_path, api_db, shop, monkeypatch, script, body)
    assert seen['visitor_sets'].status_code == 403 and seen['nobody_sets'].status_code == 401, 'only the staff token sets a rule'
    assert seen['visitor_lists'].status_code == 403
    assert seen['no_limit'].status_code == 422, 'a rule without its daily count limit is refused'
    assert seen['rule_actor_setter'].status_code == 422
    assert seen['unknown_arg'].status_code == 422 and seen['unknown_arg'].json()['code'] == 'unknown_argument'
    assert seen['no_card'].status_code == 404
    rule = seen['rule']
    assert (rule['tool'], rule['state'], rule['revision'], rule['set_by']) == ('book_slot', 'on', 0, 'staff1')
    assert 'staff_subject' not in rule
    assert seen['first_card_still'] == 'awaiting_approval', 'a rule decides no card already waiting'
    ops = seen['ops']
    for name in ('by_rule', 'by_rule_2'):
        op = ops[name]
        assert op['status'] == 'succeeded' and op['approval'] == 'consumed' and op['bound'], (name, op)
        assert op['decided_by'] == f"rule:{rule['rule_id']}" and op['status_reason'] == 'rule'
        assert op['note'] == f"Approved by rule {rule['rule_id']} (revision 0), set by staff1"
    for name in ('outside', 'amount', 'count'):
        assert ops[name]['status'] == 'awaiting_approval' and ops[name]['approval'] == 'pending', (name, ops[name])
        assert seen['cards'][name], f'{name}: the ordinary card, never a silent refusal'
    assert not seen['cards']['by_rule'] and not seen['cards']['claim']
    assert seen['writes'] == [{'slot': 'free-11am', 'amount': 50.0}, {'slot': 'free-10am', 'amount': 50.0}], \
        'only the two calls the rule covered reached the client API, once each'
    assert [event['payload']['set_by'] for event in seen['events']] == ['staff1', 'staff1']
    assert {event['payload']['rule_revision'] for event in seen['events']} == {0}
    [listed] = seen['listing']['rules']
    assert (listed['used_today'], listed['amount_today']) == (2, 100.0)
    assert [(use['args']['slot'], use['args']['amount']) for use in listed['recent']] == [('free-10am', 50.0), ('free-11am', 50.0)]
    assert len(seen['listing']['rules']) == 1, 'the model claiming a rule made none'


def test_a_rule_switched_off_before_admission_or_expired_gives_the_card_and_a_stale_change_is_refused(
        api_db, tmp_path, shop, monkeypatch):
    script = [book('free-10am', 5),                     # the card the rule is made from
              book('free-10am', 5),                     # switched off between the model's call and admission: a card
              book('free-10am', 5), Text('Booked.'),    # on again: by rule
              book('free-10am', 5)]                     # expired: a card
    real_choose = by_rule.choose
    switch = {}

    async def choose_after_a_switch(uow, *args, **kwargs):
        if switch.pop('off', None) is not None:
            # the staff switch the rule off in their own committed transaction while this call is on its way to admission
            async with switch['engine'].begin() as connection:
                await connection.execute(text("UPDATE approval_rules SET state = 'off', revision = revision + 1 "
                                              "WHERE rule_id = :r"), {'r': switch['rule_id']})
        return await real_choose(uow, *args, **kwargs)

    async def body(s):
        seen = {}
        card = await s.card(await s.turn('first'))
        made = (await s.api.post('/api/staff-desk/rules', headers=s.staff, json={
            'from_approval': card['approval_id'], 'set_by': 'staff1', 'max_per_day': 5,
            'conditions': [{'arg': 'slot', 'op': 'equals', 'value': 'free-10am'}]})).json()
        switch.update(off=True, engine=s.host.engine, rule_id=made['rule_id'])
        monkeypatch.setattr(by_rule, 'choose', choose_after_a_switch)
        seen['switched'] = await s.operation(await s.turn('switched'))
        seen['stale'] = await s.api.post(f"/api/staff-desk/rules/{made['rule_id']}", headers=s.staff,
                                         json={'state': 'on', 'revision': 0})
        seen['on'] = await s.api.post(f"/api/staff-desk/rules/{made['rule_id']}", headers=s.staff,
                                      json={'state': 'on', 'revision': 1})
        seen['again'] = await s.operation(await s.turn('again'))
        async with s.host.engine.begin() as connection:     # the test moves the clock of this one row only
            await connection.execute(text("UPDATE approval_rules SET expires_at = now() - interval '1 second' "
                                          "WHERE rule_id = :r"), {'r': made['rule_id']})
        seen['expired'] = await s.operation(await s.turn('expired'))
        seen['delete_stale'] = await s.api.post(f"/api/staff-desk/rules/{made['rule_id']}", headers=s.staff,
                                                json={'state': 'deleted', 'revision': 0})
        seen['deleted'] = await s.api.post(f"/api/staff-desk/rules/{made['rule_id']}", headers=s.staff,
                                           json={'state': 'deleted', 'revision': 2})
        seen['gone'] = (await s.api.get('/api/staff-desk/rules', headers=s.staff)).json()['rules']
        seen['writes'] = len(shop.seen)
        return seen

    seen = scenario_of(tmp_path, api_db, shop, monkeypatch, script, body)
    assert seen['switched']['status'] == 'awaiting_approval', 'switched off before admission: the ordinary card'
    assert seen['stale'].status_code == 409, 'a change at a revision the staff did not see is refused'
    assert seen['on'].status_code == 200 and seen['on'].json()['revision'] == 2
    assert seen['again']['status'] == 'succeeded' and seen['again']['note'].endswith('(revision 2), set by staff1')
    assert seen['expired']['status'] == 'awaiting_approval', 'an expired rule approves nothing'
    assert seen['delete_stale'].status_code == 409 and seen['deleted'].status_code == 200 and seen['gone'] == []
    assert seen['writes'] == 1


def test_two_calls_racing_for_a_rules_last_unit_one_passes_by_rule_and_the_other_waits_for_a_person(
        api_db, tmp_path, shop, monkeypatch):
    script = [book('free-10am', 5),                              # the card the rule is made from
              book('free-10am', 5), book('free-10am', 5),        # the two racing calls (one model request each)
              Text('Booked.')]                                   # the one that ran
    real_record = by_rule.record
    gate = {'held': asyncio.Event(), 'release': asyncio.Event()}

    async def held_record(uow, *args, **kwargs):
        approval_id = await real_record(uow, *args, **kwargs)
        if not gate['held'].is_set():
            gate['held'].set()
            await asyncio.wait_for(gate['release'].wait(), 10)     # the first admission holds the rule's row lock here
        return approval_id

    async def body(s):
        card = await s.card(await s.turn('first'))
        made = (await s.api.post('/api/staff-desk/rules', headers=s.staff, json={
            'from_approval': card['approval_id'], 'set_by': 'staff1', 'max_per_day': 1})).json()
        monkeypatch.setattr(by_rule, 'record', held_record)
        one = asyncio.create_task(s.turn('race-1'))
        await asyncio.wait_for(gate['held'].wait(), 10)
        two = asyncio.create_task(s.turn('race-2'))

        async def waiting():
            while not two.done():
                rows = await s.sql("SELECT count(*) AS n FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                                   "AND query LIKE '%approval_rules%FOR UPDATE%'")
                if rows[0]['n']:
                    return True
                await asyncio.sleep(0.01)
            return False
        blocked = await asyncio.wait_for(waiting(), 10)
        gate['release'].set()
        runs = await asyncio.wait_for(asyncio.gather(one, two), 30)
        return {'blocked': blocked, 'rule': made, 'ops': [await s.operation(run) for run in runs], 'writes': len(shop.seen)}

    seen = scenario_of(tmp_path, api_db, shop, monkeypatch, script, body)
    assert seen['blocked'], 'the second admission waited on the rule row the first held'
    statuses = sorted(op['status'] for op in seen['ops'])
    assert statuses == ['awaiting_approval', 'succeeded'], seen['ops']
    assert seen['writes'] == 1, 'exactly one call passed by rule'


def test_a_hand_off_is_never_approved_by_rule_even_with_a_rule_row_forced_into_the_table(api_db, tmp_path):
    """Not eligible, fail closed: the staff route refuses a rule made from a hand-off's card, and a rule row written behind the
    route's back for the hand-off tool approves nothing (compose names only connector and custom-tool writes)."""
    import test_handoff as handoff
    from test_api import ALICE, BOB
    root = handoff._root(tmp_path)

    async def scenario(kernel, host, api, model):
        first = await handoff._turn(kernel, api, 'visit', 'visit')
        [card] = [item for item in (await api.get('/api/approvals', headers=BOB)).json() if item['run_id'] == first]
        async with host.engine.connect() as connection:
            [card_scope] = (await connection.execute(text(
                "SELECT client_id, tenant_id FROM operations WHERE run_id = :r"), {'r': first})).mappings().all()
        from agentogami.hosts.staff_desk import HANDOFF_TOOL
        from agentogami.kernel.policy.approval_rules import RuleDraft
        authority = await authenticator_for(kernel)
        staff = (await authority.current(card_scope['client_id'], card_scope['tenant_id'], 'u2')).principal
        try:
            await by_rule.add(kernel.host.units, authority, staff, from_approval=card['approval_id'],
                              draft=RuleDraft(max_per_day=5), set_by='staff1', now=kernel.clock, never=(HANDOFF_TOOL,))
            made = 'made'
        except by_rule.RuleRefused as refused:
            made = refused.code
        async with host.engine.begin() as connection:
            [(client_id, tenant_id, version)] = (await connection.execute(text(
                "SELECT client_id, tenant_id, tool_version FROM operations WHERE run_id = :r"), {'r': first})).all()
            await connection.execute(text(
                "INSERT INTO approval_rules (client_id, tenant_id, rule_id, tool, tool_version, conditions, max_per_day, set_by, "
                "staff_subject, state, revision) VALUES (:c, :t, :id, 'hand_off_to_person', :v, '[]', 5, 'x', :s, 'on', 0)"),
                {'c': client_id, 't': tenant_id, 'id': 'e' * 32, 'v': version, 's': 'u2'})
        second = await handoff._turn(kernel, api, 'again', 'again')
        async with host.engine.connect() as connection:
            status = (await connection.execute(text("SELECT status FROM operations WHERE run_id = :r"), {'r': second})).scalar_one()
        return made, status

    replies = [ToolCall('hand_off_to_person', handoff.ASK), ToolCall('hand_off_to_person', handoff.ASK)]
    made, status = on_the_host(root, handoff._host(api_db, tmp_path, root, replies, scenario))
    assert made == 'not_eligible', 'a rule is never made from a hand-off card'
    assert status == 'awaiting_approval', 'the hand-off still waits for a person'
    assert ALICE   # the visitor's token (imported for the fixture's turns)
