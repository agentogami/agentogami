"""RF-18b (review round 1, I2): try_draft is WRITE_RECONCILABLE. Its answer lost once after the trial ran: dispatch looks the trial
up and finds it (send, then lookup), so exactly one trial happened; with a remote cancel too. An unreadable lookup sends nothing
again either (one trial); since (try_draft is `contained`: its effects are the platform's own) the operation is `failed`
and the run goes on, instead of an unknown write that stops the conversation until an operator resolves it."""
import pytest

from brain.trial_tools import try_agent, try_draft


@pytest.mark.postgres
@pytest.mark.parametrize('tool', [try_draft, try_agent], ids=['try_draft', 'try_agent'])   # Try_agent has its own fixture
@pytest.mark.parametrize('cancel,unreadable', [(False, False), (True, False), (False, True)],
                         ids=['lost-reply', 'lost-reply-cancelled', 'lookup-unreadable'])
def test_a_lost_trial_answer_is_looked_up_never_run_twice(pg_schema, monkeypatch, cancel, unreadable, tool):
    from agentogami.testing.brain_draft_trial import fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing import lost_response as driver
    monkeypatch.setattr(driver, 'FakeConnector', lambda *a, **kw: pytest.fail('the trial proof used FakeConnector'))
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixtures = {fixture.spec.name: fixture for fixture in registered_fixtures(composition)}
        assert set(fixtures) == {'try_draft', 'try_agent'}
        fixture = fixtures[tool.spec.name]
        assert fixture.callback is tool.fn
        proof = lost_response(composition, pg_schema, fixture, cancel=cancel, unreadable=unreadable)
        assert checked_evidence(proof)
        assert proof.calls == ('send', 'lookup') and proof.effects == 1
        assert proof.status == ('failed' if unreadable else 'succeeded')
