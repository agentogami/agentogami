"""03.25: B4's declared fixture executes its exact crash callback and transport."""
from dataclasses import replace

import pytest

from agentogami.contracts import AgentSpec
from agentogami.testing.conformance import _crash_fixture as crash
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.fakes import FakeConnector
from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
from agentogami.testing.reference import writes


def test_crash_read_binding_does_not_retain_write_certification():
    assert crash.binding("READ").fixtures == ()


@pytest.mark.postgres
def test_crash_fixture_runs_exact_body_and_lookup_with_restored_destinations(pg_schema, monkeypatch):
    binding = crash.binding("WRITE_RECONCILABLE")
    [fixture] = binding.fixtures
    assert fixture.spec == binding.spec and fixture.callback is binding.fn is crash.body
    original_active, original_transport = object(), object()
    active_token = crash.ACTIVE.set(original_active)
    transport_token = writes.DESTINATION.set(original_transport)
    try:
        destination = FakeConnector("WRITE_RECONCILABLE")
        with pytest.raises(RuntimeError, match="fixture context exit"):
            with fixture.bind(destination):
                assert crash.ACTIVE.get() is not original_active
                assert writes.DESTINATION.get() is destination
                raise RuntimeError("fixture context exit")
        assert crash.ACTIVE.get() is original_active and writes.DESTINATION.get() is original_transport
    finally:
        crash.ACTIVE.reset(active_token)
        writes.DESTINATION.reset(transport_token)

    monkeypatch.setattr(crash, "selected", binding)
    client = writes.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = [crash.__name__]
    raw["policy"]["approvals"] = {binding.spec.name: {"reviewers": {"role": "supervisor", "not_requester": True}}}
    client = replace(client, spec=AgentSpec.model_validate(raw))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [declared] = registered_fixtures(composition)
        assert declared is fixture
        proof = lost_response(composition, pg_schema, declared)
    assert checked_evidence(proof) and proof.calls == ("send", "lookup")
    assert proof.effects == 1 and proof.status == "succeeded"
