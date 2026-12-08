"""05.38 / I3: propose_connector and propose_domain_tool each survive a lost reply: one real write, the same key resent.

The write fixtures are per tool: the module declares three tools, two of them writes, and the composition registers both."""
import pytest

from brain import designer_intake_tools as tools


@pytest.mark.postgres
@pytest.mark.parametrize('name', ['propose_connector', 'propose_domain_tool'])
def test_intake_write_lost_reply_resends_the_same_key_without_a_second_write(pg_schema, monkeypatch, name):
    from agentogami.testing.brain_design_draft import tools_fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing import lost_response as driver
    monkeypatch.setattr(driver, 'FakeConnector', lambda *a, **kw: pytest.fail('draft proof used FakeConnector'))
    migrate(pg_schema)
    with assembled(tools_fixture_client(), pg_schema) as composition:
        [fixture] = [item for item in registered_fixtures(composition) if item.spec.name == name]
        assert fixture.callback is getattr(tools, name).fn
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof)
        assert proof.calls == ('send', 'send') and proof.effects == 1
        assert proof.status == 'succeeded' and proof.result_status == 'completed'
