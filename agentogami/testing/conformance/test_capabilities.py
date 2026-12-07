"""T04.04, parametrized by the plugin over the client's enabled capabilities."""

from __future__ import annotations

from agentogami.testing.conformance.capabilities import check_capability_conformance


def test_capability_conformance(client_composition, conformance_schema, capability_id, card_evidence) -> None:
    card_evidence.append(check_capability_conformance(client_composition, conformance_schema, capability_id))


def test_write_tools_have_tool_bound_lost_response_proofs(client_composition, conformance_schema,
                                                         write_fixture_evidence) -> None:
    from agentogami.testing.lost_response import lost_response, registered_fixtures
    for fixture in registered_fixtures(client_composition):
        for cancel in (False, True):
            write_fixture_evidence.append(lost_response(client_composition, conformance_schema, fixture, cancel=cancel))
