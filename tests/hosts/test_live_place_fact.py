"""The Brain is told whether the client's plan has a live place free, from the same two reads as Studio's Go live panel.

Before, only Studio knew: with the plan's one place taken, the Brain sent the person to a Go live button that was not there. The
fact is per turn, in the block a turn on a built agent and a Home turn already get; without a limit nothing is said.
"""
from types import SimpleNamespace

import pytest
from clients.brain.test_asgi_brain import _headers, brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_home_tools import _texts, home_run, name_agent
from test_brain_phases import full
from test_home_conversation import drive, home_api, person

from agentogami.hosts import agent_home
from agentogami.hosts.agent_home import live_agents_allowed, live_place
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async
from brain.phases import evaluate, live_place_fact, render_facts_block, render_phase_block

FREE = "Live places: the client's plan includes 2 live agents, 1 in use: a place is free for this agent."
TAKEN = ("Live places: the client's plan includes 1 live agent, and Menu helper is using it. No place is free, so this agent cannot go live "
         "now, and its Go live card shows this in place of the Go live button. It can go live once Menu helper is stopped or the plan "
         "includes more live agents.")


def _agent(wid, name, status='live', live_version=1):
    return SimpleNamespace(workspace_id=wid, name=name, status=status, live_version=live_version)


def test_the_fact_names_who_holds_the_place_or_says_that_one_is_free():
    assert live_place_fact((2, ('Menu helper',))) == FREE
    assert live_place_fact((1, ('Menu helper',))) == TAKEN
    assert 'Menu helper, Order helper are using them' in live_place_fact((2, ('Menu helper', 'Order helper')))
    assert 'once 2 of them are stopped' in live_place_fact((1, ('Menu helper', 'Order helper')))
    none = live_place_fact((0, ()))
    assert 'includes no live agents. No place is free' in none and 'stopped' not in none


@pytest.mark.parametrize('render', [render_phase_block, render_facts_block])
def test_both_status_blocks_carry_the_fact_and_say_nothing_without_a_limit(render):
    report = evaluate(full())
    assert TAKEN in render(report, live_place=(1, ('Menu helper',)))
    assert 'Live places' not in render(report)


def test_the_holders_are_the_panels_the_other_live_agents():
    agents = (_agent('w1', 'Menu helper'), _agent('w2', 'Draft', 'draft', None), _agent('w3', 'Built', 'ready', None))
    assert live_place(1, agents, 'w3') == (1, ('Menu helper',))
    assert live_place(None, agents, 'w3') is None, 'no limit known: nothing is said'
    assert live_place(1, agents, 'w1') is None, 'this agent is live itself'


def test_an_account_without_billing_or_a_provider_that_does_not_say_gives_no_number():
    who = SimpleNamespace(tenant_id='t1')
    assert run_async(live_agents_allowed(SimpleNamespace(_billing=None), who)) is None
    assert run_async(live_agents_allowed(SimpleNamespace(_billing=object()), who)) is None


class _Plan:
    def __init__(self, allowed):
        self.allowed, self.asked = allowed, []

    async def live_agents_allowed(self, tenant_id):
        self.asked.append(tenant_id)
        return self.allowed


@pytest.mark.postgres
@pytest.mark.parametrize('allowed', [1, None], ids=['one-place', 'no-limit'])
def test_a_home_turn_is_told_who_holds_the_place_and_an_agent_with_no_build_is_told_nothing(brain_api_db, brain_client, tmp_path, monkeypatch, allowed):
    """Through the real host with a scripted model: Home's request holds the fact, with the other agent's name. A turn on a built agent:
    `test_report_after_self_test.py::test_the_report_turn_is_told_that_the_plans_live_place_is_taken`."""
    real, held = agent_home.home_agents, {}

    async def with_one_live(*args, **kwargs):
        found = await real(*args, **kwargs)
        return found.model_copy(update={'agents': tuple(
            agent.model_copy(update={'status': 'live', 'live_version': 1}) if agent.workspace_id == held['live'] else agent
            for agent in found.agents)})
    monkeypatch.setattr(agent_home, 'home_agents', with_one_live)

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('One.'), Text('Two.')]) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            held['live'], mine = products.create(alice), products.create(alice)
            name_agent(products, alice, held['live'], 'Menu helper')
            plan = _Plan(allowed)
            object.__setattr__(kernel, '_billing', plan)   # as the billing object's own attach does
            await home_run(api, kernel, text='Can another agent go live?')
            home = _texts(model.requests[-1].body)
            assert (TAKEN.replace('this agent', 'another agent') in home) is (allowed == 1)
            started = await api.post(f'/api/sessions/brain:{mine}/runs', headers=_headers(), json={'input': 'How do I go live?', 'request_key': 'd'})
            assert started.status_code == 202, started.text
            await drive(kernel)
            design = _texts(model.requests[-1].body)
            assert '## Platform facts' in design
            assert 'Live places' not in design, 'an agent with no build has nothing to put live yet'
            assert ('Live places' in home) is (allowed == 1), 'no limit: nothing is said'
            assert set(plan.asked) == {alice.tenant_id}
    run_async(scenario())
