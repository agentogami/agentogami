"""04.99 F6 / I3: the weekly check's alert survives a lost reply once: one real Inbox alert, the same key resent."""
import pytest

from brain import improvement_tools as tools


@pytest.mark.postgres
def test_weekly_check_lost_reply_resends_the_same_key_without_a_second_alert(pg_schema, monkeypatch):
    from agentogami.testing.brain_design_draft import tools_fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing import lost_response as driver
    monkeypatch.setattr(driver, 'FakeConnector', lambda *a, **kw: pytest.fail('weekly proof used FakeConnector'))
    migrate(pg_schema)
    with assembled(tools_fixture_client('brain.improvement_tools'), pg_schema) as composition:
        [fixture] = [item for item in registered_fixtures(composition) if item.spec.name == 'record_weekly_check']
        assert fixture.callback is tools.record_weekly_check.fn
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof)
        assert proof.calls == ('send', 'send') and proof.effects == 1
        assert proof.status == 'succeeded' and proof.result_status == 'completed'
        assert len(set(proof.attempt_ids)) == 2
