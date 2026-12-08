"""T03.25: actual native build binding survives a lost reply without a blind resend."""
import pytest

from brain.build import build_agent


@pytest.mark.postgres
@pytest.mark.parametrize("unreadable", [False, True], ids=["found", "indeterminate"])
@pytest.mark.parametrize("cancel", [False, True], ids=["live", "cancelled"])
def test_build_agent_lost_response_fixture(pg_schema, unreadable, cancel, monkeypatch):
    assert build_agent.fixtures, "brain.build_agent has no real native lost-response fixture"
    from agentogami.testing.brain_build import fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing import lost_response as driver
    def no_fake(*args, **kwargs):
        raise AssertionError("native build proof must not construct a FakeConnector")
    monkeypatch.setattr(driver, "FakeConnector", no_fake)
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.callback is build_agent.fn
        proof = lost_response(composition, pg_schema, fixture, unreadable=unreadable, cancel=cancel)
        assert checked_evidence(proof)
        assert proof.calls == ("send", "lookup") and proof.effects == 1
        assert len(set(proof.attempt_ids)) == 2
        assert proof.status == ("unknown" if unreadable else "succeeded")
        assert proof.result_status == ("needs_reconciliation" if unreadable else "cancelled" if cancel else "completed")


@pytest.mark.postgres
def test_act_assembly_rejects_a_contributed_write_without_its_real_fixture(pg_schema, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec, SpecRejected
    from agentogami.testing.conformance import composition as module
    from agentogami.testing.reference import writes
    from agentogami.testing.conformance.composition import assembled, migrate
    client = writes.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(tools={"modules": []}, capabilities={"reference-writes": {}})
    client = replace(client, spec=AgentSpec.model_validate(raw))
    monkeypatch.setattr(module, "CATALOG", {
        "reference-writes": "agentogami.testing.reference.write_capability:descriptor"})
    monkeypatch.setattr(writes, "idempotent", writes.idempotent.model_copy(update={"fixtures": ()}))
    migrate(pg_schema)
    with pytest.raises(SpecRejected) as refused:
        with assembled(client, pg_schema):
            pytest.fail("unfixtured contributed write assembled")
    assert any(item["rule"] == "act-requirement" and item["where"] == "tools.records.write_idempotent.fixtures"
               for item in refused.value.report["refusals"])
