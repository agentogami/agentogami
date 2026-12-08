"""Executable catalog gate (04.08; spec 04 gate; design 13.5).

The caller supplies reviewed client configuration, never values invented from a
descriptor's schema. The complete static catalog must be enabled. Reuse 04.04's
explicit executable fixtures and shipped checker; do not maintain another fixture
registry. An empty release still assembles on Postgres and runs its empty check.
"""

from __future__ import annotations

from dataclasses import replace

from agentogami.contracts import AgentSpec
from agentogami.hosts.client import ClientFiles
from agentogami.testing.conformance import composition
from agentogami.testing.conformance.capabilities import CapabilityEvidence, check_capability_conformance
from agentogami.testing.db import PgSchema


def check_catalog_conformance(client: ClientFiles, schema: PgSchema, *, _research=None) -> tuple[CapabilityEvidence, ...]:
    """Run the shipped kit for every catalog entry, refusing incomplete inputs."""
    catalog_ids = set(composition.CATALOG)
    enabled = set(client.spec.capabilities)
    assert enabled == catalog_ids, (
        "catalog coverage requires explicit client configuration for every entry; "
        f"missing: {', '.join(sorted(catalog_ids - enabled)) or 'none'}; "
        f"unexpected: {', '.join(sorted(enabled - catalog_ids)) or 'none'}"
    )
    from agentogami.testing.fakes.capability_conformance import FIXTURES

    # Refuse before building an unknown descriptor or resolving any services.
    for capability_id in sorted(catalog_ids):
        assert capability_id in FIXTURES, (
            f"capability {capability_id}: missing required executable conformance fixture"
        )
    runtime_client = client
    runtime_ids = catalog_ids
    # Capabilities needing a trusted host assembly of their own are proved apart from the shared composition:
    # delegation's empty config grants no trusted child snapshots (its real opted-in child fixture has its own
    # approved ResearchPlan), and knowledge's ingest proof rebuilds a runtime over the capability alone (05.38).
    # The code sandbox (S1 / ) is never beside exec and needs the operator profile and its own trusted binding: it
    # is proved on its own client (testing/conformance/code_sandbox.py).
    apart = catalog_ids & {"delegation", "knowledge", "code_sandbox"}
    if apart:
        raw = client.spec.model_dump(mode="json")
        for capability_id in apart:
            raw["capabilities"].pop(capability_id)
        runtime_client = replace(client, spec=AgentSpec.model_validate(raw))
        runtime_ids = catalog_ids - apart
    with composition.assembled(runtime_client, schema, _native_catalog=True, _research=_research) as made:
        evidence = {capability_id: check_capability_conformance(made, schema, capability_id)
                    for capability_id in (tuple(sorted(runtime_ids)) or (() if catalog_ids else (None,)))}
        if "delegation" in catalog_ids:
            from agentogami.testing.conformance.delegation import check_delegation_conformance
            # Delegation's refusal proof registers the whole client: without the code sandbox, which exec excludes.
            delegating = client
            if "code_sandbox" in catalog_ids:
                raw = client.spec.model_dump(mode="json")
                raw["capabilities"].pop("code_sandbox")
                delegating = replace(client, spec=AgentSpec.model_validate(raw))
            evidence["delegation"] = check_delegation_conformance(made, schema, delegating)
    if "code_sandbox" in catalog_ids:
        from agentogami.testing.conformance.code_sandbox import check_code_sandbox_conformance
        evidence["code_sandbox"] = check_code_sandbox_conformance(client, schema)
    if "knowledge" in catalog_ids:
        raw = client.spec.model_dump(mode="json")
        raw["capabilities"] = {"knowledge": raw["capabilities"]["knowledge"]}
        alone = replace(client, spec=AgentSpec.model_validate(raw))
        with composition.assembled(alone, schema, _native_catalog=True) as made:
            evidence["knowledge"] = check_capability_conformance(made, schema, "knowledge")
    return tuple(evidence[capability_id] for capability_id in (tuple(sorted(catalog_ids)) or (None,)))
