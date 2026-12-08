"""Home on a deployment whose own per-run spend limit is below the Home turn's cap (proof round 1, 2026-11-30, bug 2).

Stack 1's brain runs at USD 5 a run (`make_stack.py` sets `budget.per_run`), under the Home turn's USD 8. The Home start
narrowed every turn to USD 8 and `RunScope.narrow` refused the widening, so every message from every person was `403 run start
refused`, "hi" included. A Home turn is now capped at the lower of its own caps and the deployment's: it is still a narrowing (I4),
never above what any run of this person may do. Real Postgres, the packaged brain, a scripted model (no live call).
"""
from __future__ import annotations

import json

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_home_tools import shown
from test_home_conversation import drive, home_api, person, runs_of
from test_invited_person_journey import NEWCOMER, _prepare, invite_account, journey
from wiring_harness import edit_yaml
from sqlalchemy import select

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.home_conversation import HOME_TOOLS, HOME_TURN_SPEND_MICRO, home_session_id
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres

STACK_PER_RUN = 5_000_000   # USD 5, the value ~/agentogami-temp/live-e2e/stack/make_stack.py writes into the brain's agent.yaml


def _per_run_usd_5(root):
    def edit(agent):
        agent['budget']['per_run'] = '5.000000'
    edit_yaml(root / 'agent.yaml', edit)
    assert STACK_PER_RUN < HOME_TURN_SPEND_MICRO, 'the case this file is about: the deployment is below the Home cap'


def _within(limits, root):
    """Every Home limit is at most the deployment's own (I4: a Home turn only narrows)."""
    return all(limits[name] <= getattr(root, name) for name in ('model_requests', 'tool_calls', 'active_time_s',
                                                                  'policy_denials', 'spend'))


def test_a_staff_persons_home_message_starts_when_the_deployments_run_limit_is_below_the_home_cap(brain_api_db, brain_client, tmp_path):
    """Regression (proof round 1, bug 2): a client-role person, as Stack 1's testers, says "hi" at Home and gets a run, capped at
    the deployment's USD 5 and the Home turn's 6 requests and 8 tool calls."""
    _per_run_usd_5(brain_client)

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Hello. What would you like to do?')]) as (
                api, kernel, products, _, s):
            assert kernel.limits.spend == STACK_PER_RUN
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': 'hi', 'request_key': 'home-hi'})
            assert started.status_code == 202, started.text
            [row] = await runs_of(kernel, home_session_id(person(s.client_id)))
            limits = row['scope']['limits']
            assert (limits['spend'], limits['model_requests'], limits['tool_calls']) == (STACK_PER_RUN, 6, 8)
            assert _within(limits, kernel.limits)
            await drive(kernel)
            done = (await api.get(f"/api/runs/{started.json()['run_id']}", headers=_headers())).json()
            assert done['status'] == 'completed', done
    run_async(scenario())


def test_an_invited_persons_home_message_starts_when_the_deployments_run_limit_is_below_the_home_cap(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Regression (proof round 1, bug 2): a person who signed in with Google on the invite grant (never staff) gets a Home run."""
    _per_run_usd_5(brain_client)
    settings, client, products = _prepare(monkeypatch, brain_api_db, brain_client, tmp_path)

    async def scenario():
        model = CensusTransport('anthropic', [Text('Hello. What would you like to do?')])
        async with journey(settings, client, products, model) as j:
            browser = await j.browser(NEWCOMER)
            try:
                started = await browser.post('/api/home/runs', json={'input': 'hi', 'request_key': 'invited-hi'})
                assert started.status_code == 202, started.text
                account = invite_account(NEWCOMER)
                newcomer = Principal(client_id=settings.client_id, tenant_id=account, subject_id=account,
                                     kind=PrincipalKind.USER, scopes=frozenset())
                [row] = await runs_of(j.kernel, home_session_id(newcomer))
                assert row['scope']['limits']['spend'] == STACK_PER_RUN and _within(row['scope']['limits'], j.kernel.limits)
                [lease] = await j.kernel.runtime.claim('home-invited', 1)
                await j.kernel.runtime.execute(lease)
                done = (await browser.get(f"/api/runs/{started.json()['run_id']}")).json()
                assert done['status'] == 'completed', done
            finally:
                await browser.aclose()
    run_async(scenario())


def test_a_home_turn_under_a_lower_run_limit_still_reaches_no_tool_outside_the_persons_scope(brain_api_db, brain_client, tmp_path):
    """Attack: the narrower spend changes no tool. A person holding only `tools.read` asks Home to draft an agent; the model calls
    `propose_agent_ops` (needs `workspace.propose`) and `run_code` (staff only). Neither is in the run's scope, neither runs,
    both go back to the model as refused calls, the retry they cost is recorded, and nothing is written (no operation, no
    tool record, no workspace)."""
    _per_run_usd_5(brain_client)
    script = [ToolCall('propose_agent_ops', {'ops': []}, also=(('run_code', {'code': 'print(1)'}),)), Text('I cannot do that here.')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            tools = {spec.name: spec for spec in kernel.root_scope.tools}
            held = {name for name, spec in tools.items() if spec.scopes <= alice.scopes}
            assert 'propose_agent_ops' in tools and 'propose_agent_ops' not in held and 'run_code' not in held
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': 'draft me an agent', 'request_key': 'k'})
            assert started.status_code == 202, started.text
            run_id = started.json()['run_id']
            [row] = await runs_of(kernel, home_session_id(alice))
            assert set(row['scope']['allowed_tools']) <= HOME_TOOLS & held
            await drive(kernel)
            offered = {tool['name'] for tool in json.loads(model.requests[0].body).get('tools', [])}
            assert not offered & {'propose_agent_ops', 'run_code'}
            # refused: each call goes back to the model as an error, and the run's record holds the retry it cost
            sent_back = shown(model.requests[-1].body)
            assert {(name, error) for name, _, error in sent_back} == {('propose_agent_ops', True), ('run_code', True)}, sent_back
            ops, events = tables.operations, tables.outbox_events
            async with kernel.host.engine.connect() as conn:
                assert (await conn.execute(select(ops.c.op_id).where(ops.c.run_id == run_id))).first() is None
                recorded = (await conn.execute(select(events.c.type, events.c.payload).where(
                    events.c.run_id == run_id))).all()
            assert [payload['purpose'] for kind, payload in recorded if kind == 'attempt.admitted'] == ['main', 'output_retry']
            assert not [payload for _, payload in recorded if payload.get('tool') in ('propose_agent_ops', 'run_code')]
            assert products.list(alice) == []
    run_async(scenario())
