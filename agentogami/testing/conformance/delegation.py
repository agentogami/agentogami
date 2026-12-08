"""04.08 catalog fixture: D177 default-disabled descriptor and native04.63 proof.

Reuse the approved current real-brain research harness without enabling helpers
in the caller's unrelated catalog fixtures or changing the packaged brain.
"""
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agentogami.capabilities.delegation.config import DelegationConfig
from agentogami.contracts import SpecRejected
from agentogami.kernel.compose import load_profile
from agentogami.kernel.compose.capabilities import load_capability
from agentogami.testing.conformance.capabilities import CapabilityEvidence, _check_descriptor_source
from agentogami.testing.db import run_async
from agentogami.testing.research_native import exercise_native_research


def check_delegation_conformance(composition, schema, client):
    # The catalog's reviewed fixture explicitly supplies the disabled defaults.
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.testing.fakes.capability_conformance import FIXTURES
    catalog = composition.composer._catalog
    assert catalog.get("delegation") == CATALOG["delegation"], "delegation fixture descriptor path differs"
    actual = load_capability(catalog, "delegation")
    assert actual is FIXTURES["delegation"][0], "delegation fixture belongs to another descriptor"
    _check_descriptor_source(actual)
    config = DelegationConfig.model_validate(client.spec.capabilities["delegation"])
    assert config == DelegationConfig(), "delegation catalog fixture requires disabled defaults"
    assert load_profile(client.spec.profile).run_limits(client.spec).max_depth == 0
    assert not any(tool.name == "delegate" for tool in composition.bindings)
    assert "delegation" not in composition.capability_of.values()
    assert not composition.census.requests

    async def untrusted_assembly():
        ref = await composition.composer.register(client.spec)
        await composition.composer.assemble(ref)
    with pytest.raises(SpecRejected) as refused:
        run_async(untrusted_assembly())
    assert refused.value.report == {"refusals": ["delegation requires trusted pinned host assembly"]}

    # Same actual callbacks, trusted child pins, current authority and gateway
    # as the independently approved04.63 proof; only its transport is scripted.
    with TemporaryDirectory(prefix="agentogami-catalog-delegation-") as root:
        proof = exercise_native_research(schema, Path(root), scenario="guards")
    report = proof.census
    assert report.mismatches() == []
    assert len(report.run_ids) == 2
    assert len(report.model.http_requests) == len(report.model.attempts) == 4
    assert report.invocations == {"delegate": 1, "research_what_is_built": 1}
    assert proof.statuses == {"root": "completed", "child": "completed"}
    [child] = report.run_ids[1:]
    assert report.root_held == report.child_held[child] == 0
    assert report.allocations[child] == ("settled", 0, 0)
    assert report.root_spend > report.child_spend[child] > 0
    assert report.root_spend == sum(row["actual"] for row in proof.reservations
        if row["actual"] is not None and row["purpose"] != "child")
    assert {attempt.attempt_id: attempt.actual.amount for attempt in report.model.attempts} == proof.wire_costs
    assert proof.direct_model_refused and proof.direct_tool_refused
    assert proof.requests_after_guard == 4 and proof.bodies_after_guard == 2
    assert proof.parent.profile.value == "research" and proof.profile_verified is True
    assert proof.plan_released
    return CapabilityEvidence("delegation", report.run_ids[0], len(report.model.http_requests),
        ("delegate",), ("census", "budget roll-up", "default disabled", "direct guards", "native child"))
