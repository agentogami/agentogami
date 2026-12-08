"""03.26: real whole-file proposal and event survive a lost reply once."""
import pytest

from brain.proposal import propose_spec


@pytest.mark.postgres
def test_proposal_lost_reply_resends_the_same_key_without_duplicate_file_event(pg_schema, monkeypatch):
    from agentogami.testing.brain_proposal import fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing import lost_response as driver
    monkeypatch.setattr(driver, "FakeConnector", lambda *a, **kw: pytest.fail("proposal proof used FakeConnector"))
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.callback is propose_spec.fn
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof)
        assert proof.calls == ("send", "send") and proof.effects == 1
        assert proof.status == "succeeded" and proof.result_status == "completed"
        assert len(set(proof.attempt_ids)) == 2
