"""05.38 catalogue evidence for the knowledge capability, through the existing native ingestion checker.

The shipped descriptor is composed with the production host binding (`hosts.knowledge_wiring`), and each of the two
ingest writes and the source removal (P70) gets 04.85's async-native lost-response proof: the acknowledgement is lost after the durable
publication, the run needs reconciliation, and the same index stays blocked without a second HTTP or paid embedding
request. `propose_pages` is the READ discovery tool; it fetches pages, so it has no catalogue probe of its own.
"""
from agentogami.testing.conformance.capabilities import CapabilityEvidence
from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
from agentogami.testing.knowledge_fixture import KnowledgeLostResponseFixture


def check_knowledge_conformance(composition, schema):
    names = {tool.name for tool in composition.bindings if composition.capability_of.get(tool.name) == "knowledge"}
    assert names == {"propose_pages", "ingest_pages", "ingest_document", "remove_source"}, (
        f"knowledge fixture does not cover this complete surface {sorted(names)}")
    fixtures = [fixture for fixture in registered_fixtures(composition) if fixture.spec.name in names]
    assert {fixture.spec.name for fixture in fixtures} == {"ingest_pages", "ingest_document", "remove_source"}
    assert all(type(fixture) is KnowledgeLostResponseFixture for fixture in fixtures)
    proofs = []
    for fixture in fixtures:
        proof = lost_response(composition, schema, fixture, cancel=False)
        assert checked_evidence(proof) and proof._composition is composition and proof._fixture is fixture
        assert (proof.status, proof.result_status, proof.calls, proof.effects) == (
            "unknown", "needs_reconciliation", ("send",), 1)
        proofs.append(proof)
    return CapabilityEvidence("knowledge", proofs[0].run_id, sum(len(proof.attempt_ids) for proof in proofs),
        tuple(sorted(names)), ("census", "native callback", "client selection", "lost response", "control isolation"))
