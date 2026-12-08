"""05.17 native doc tools: actual registered callbacks, durable dispatcher and store."""
import importlib
import importlib.util

import pytest
from agentogami.testing.fixture_harness import fixture_setup


@pytest.mark.postgres
@pytest.mark.parametrize("name", ["record_needs", "design_decision", "write_adr", "update_briefing", "update_project"])
def test_brain_native_document_binding_lost_reply_reopens_real_destination(pg_schema, monkeypatch, name):
    assert importlib.util.find_spec("brain.document_tools") is not None, "05.17 native document tools are not declared"
    documents = importlib.import_module("brain.document_tools")
    from agentogami.testing.brain_notes import fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing import lost_response as driver
    from agentogami.contracts import ApprovalNever, EffectClass
    binding = getattr(documents, name)
    assert binding.spec.effect is EffectClass.WRITE_IDEMPOTENT
    assert isinstance(binding.spec.approval, ApprovalNever)
    assert binding.spec.scopes == frozenset({"workspace.notes"})
    monkeypatch.setattr(driver, "FakeConnector", lambda *a, **kw: pytest.fail("native note used a fake destination"))
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name == name)
        assert fixture.callback is binding.fn
        with fixture_setup(fixture) as current:
            assert current.native_destination.bound._principal_binding == {
                key: getattr(current.principal, key) for key in ("client_id", "tenant_id", "subject_id")}
            assert current.native_destination.store.status(current.native_destination.workspace_id)["principal"] == dict(
                current.native_destination.bound._principal_binding)
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof) and proof.effects == 1
        assert proof.calls == ("send", "send") and len(set(proof.attempt_ids)) == 2
        assert proof.status == "succeeded" and proof.result_status == "completed"


@pytest.mark.postgres
def test_brain_note_cancelled_lost_reply_keeps_one_effect_without_resending(pg_schema):
    from agentogami.testing.brain_notes import fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import lost_response, registered_fixtures
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name == "update_briefing")
        proof = lost_response(composition, pg_schema, fixture, cancel=True)
        assert proof.effects == 1 and proof.calls == ("send",)
        assert proof.cancelled and proof.status == "unknown"


def test_update_briefing_description_says_it_replaces_within_the_cap():
    """Ported from the retired legacy tool's description test (tests/test_he_fix_briefing.py, 05.74)."""
    from brain.document_tools import update_briefing
    text = " ".join((update_briefing.fn.__doc__ or "").split())
    assert "Replace the complete progress briefing" in text and "2,000 characters" in text and "clears" in text
