"""/ I3: `load_agent` survives a lost reply once: one draft write, one journal event, the same key resent."""
import pytest

from brain.load_agent_tool import load_agent


@pytest.mark.postgres
def test_load_agent_lost_reply_resends_the_same_key_without_a_second_write(pg_schema, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec
    from agentogami.testing.brain_design_draft import fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing import lost_response as driver
    monkeypatch.setattr(driver, 'FakeConnector', lambda *a, **kw: pytest.fail('draft proof used FakeConnector'))
    migrate(pg_schema)
    client = fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw['tools'] = {'modules': ['brain.load_agent_tool']}
    with assembled(replace(client, spec=AgentSpec.model_validate(raw)), pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.callback is load_agent.fn
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof)
        assert proof.calls == ('send', 'send') and proof.effects == 1
        assert proof.status == 'succeeded' and proof.result_status == 'completed'
