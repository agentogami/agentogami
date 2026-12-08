"""04.95/04.96 catalogue evidence through the existing native quality driver.

Reuse its real owner/approval/namespace/F3 checks; no callback or result is
substituted here. Optional evaluation and scaffold surfaces need their own
proof before this authoring checker can certify an assembly exposing them.

Scope of the catalogue card: it certifies the seven no-run authoring tools only
(stage/approve set and fixture, publish_quality_change, propose_cases, transition_quality_case). A real host
also exposes eval_run, run_agent_test and edit_candidate (owner quality); those are
permitted by the opened-kernel ownership check but are not proved here.
"""
from agentogami.testing.conformance.capabilities import CapabilityEvidence
from agentogami.testing.lost_response import checked_evidence, registered_fixtures
from agentogami.testing.quality import quality_lost_response
from agentogami.testing.quality_fixture import QualityLostResponseFixture


def check_quality_conformance(composition, schema):
    # `review_feedback` (05.55) is a READ: it has no effect to lose, so it has no lost-response proof. Its fence and its
    # output are proved by tests/hosts/test_quality_feedback_native.py.
    names = {tool.name for tool in composition.bindings
        if composition.capability_of.get(tool.name) == "quality"} - {"review_feedback"}
    assert names == {"stage_quality_set", "approve_quality_set", "stage_quality_fixture",
        "approve_quality_fixture", "publish_quality_change", "propose_cases", "transition_quality_case"}, f"quality authoring fixture does not cover this complete surface {sorted(names)}"
    fixtures = [fixture for fixture in registered_fixtures(composition) if fixture.spec.name in names]
    assert {fixture.spec.name for fixture in fixtures} == names and len(fixtures) == len(names)
    assert all(type(fixture) is QualityLostResponseFixture for fixture in fixtures)
    proofs, requests = [], 0
    for fixture in fixtures:
        observed = quality_lost_response(composition, schema, fixture, cancel=False, _conformance=True)
        proof = observed.proof
        assert checked_evidence(proof) and proof._composition is composition and proof._fixture is fixture
        assert proof.effects == 1 and proof.calls == ("send", "send")
        assert proof.status == "succeeded" and proof.result_status == "completed"
        assert observed.requests > 0
        proofs.append(proof)
        requests += observed.requests
    return CapabilityEvidence("quality", proofs[0].run_id, requests, tuple(sorted(names)),
        ("census", "native callback", "human publication", "lost response", "control isolation"))
