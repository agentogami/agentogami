"""A quality client without reviewer rules for its approval tools is not certified (production would deny them)."""
from dataclasses import replace
from pathlib import Path

import pytest

from agentogami.contracts import SpecRejected
from agentogami.hosts.client import load_client
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.conformance.quality import check_quality_conformance

BRAIN = Path(__file__).resolve().parents[2] / "clients" / "brain"
TOOLS = ("transition_quality_case", "publish_quality_change")  # Approve_quality_set / _fixture ask nothing (the build approval authorizes them)


@pytest.mark.postgres
def test_quality_conformance_needs_the_clients_own_reviewer_rules(pg_schema):
    migrate(pg_schema)
    brain = load_client(BRAIN, "dev")
    assert all(name in brain.spec.policy.approvals for name in TOOLS), "the packaged brain lists its rules"
    assert not {"approve_quality_set", "approve_quality_fixture"} & set(brain.spec.policy.approvals), ""
    with assembled(brain, pg_schema, _native_catalog=True) as composition:
        assert check_quality_conformance(composition, pg_schema).capability_id == "quality"

    approvals = {name: rule for name, rule in brain.spec.policy.approvals.items() if name not in TOOLS}
    bare = replace(brain, spec=brain.spec.model_copy(update={"policy": brain.spec.policy.model_copy(
        update={"approvals": approvals})}))
    # The tools ask and the spec lists no reviewer, so no approval could be created; the spec is refused by
    # name when it is composed, before any conformance run (it used to fail at the first approval).
    with pytest.raises(SpecRejected, match="write-without-reviewer"):
        with assembled(bare, pg_schema, _native_catalog=True):
            pytest.fail("a quality client without reviewer rules assembled")
