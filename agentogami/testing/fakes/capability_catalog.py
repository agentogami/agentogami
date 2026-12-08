"""Pytest-only catalog injection for an owned T04.04 fake-capability client.

The production catalog stays empty. This plugin is explicitly loaded by that
fixture client's conftest, never by the shipped suite or ordinary clients.
"""

from collections.abc import Iterable, Mapping

import pytest

CATALOG = {
    "retrieval": "agentogami.testing.fakes.capability_conformance:retrieval",
    "conformance-alpha": "agentogami.testing.fakes.capability_conformance:alpha",
    "conformance-beta": "agentogami.testing.fakes.capability_conformance:beta",
    "conformance-read-alpha": "agentogami.testing.fakes.capability_conformance:read_alpha",
    "conformance-read-beta": "agentogami.testing.fakes.capability_conformance:read_beta",
    "disabled-explosive": "agentogami.testing.fakes.capability_explosive:descriptor",
    "fake-alpha": "agentogami.testing.fakes.capability_alpha:descriptor",  # deliberately no executable evidence
}


def reviewed_fixture_entries(catalog: Mapping[str, str], enabled: Iterable[str]) -> dict[str, str]:
    """Transport only the existing owned fixtures, with exact path/object provenance.

    This is test fixture data, never discovery or a production catalog fallback.
    Disabled entries (including explosive modules) are not loaded or transported.
    """
    from agentogami.kernel.compose.capabilities import load_capability
    from agentogami.testing.conformance.capabilities import _check_descriptor_source
    from agentogami.testing.fakes.capability_conformance import FIXTURES, HTTP_RETRIEVAL_FIXTURE
    from agentogami.capabilities.catalog import CATALOG as SHIPPED

    entries = {}
    for capability_id in enabled:
        fixture = FIXTURES.get(capability_id)
        path = catalog.get(capability_id)
        expected_path = CATALOG.get(capability_id)
        if capability_id == "retrieval" and path == SHIPPED["retrieval"]:
            fixture, expected_path = HTTP_RETRIEVAL_FIXTURE, SHIPPED["retrieval"]
        elif path is not None and path == SHIPPED.get(capability_id):
            # A real client's shipped capability (the brain's tasks/exec/quality): its catalog path is the
            # expected one, and the identity check below still requires the reviewed FIXTURES descriptor.
            expected_path = path
        assert fixture is not None, f"capability {capability_id}: missing reviewed worker fixture"
        assert path == expected_path, f"capability {capability_id}: worker fixture descriptor path differs"
        actual = load_capability(catalog, capability_id)
        assert actual is fixture[0], f"capability {capability_id}: worker fixture belongs to another descriptor"
        _check_descriptor_source(actual)
        entries[capability_id] = path
    return entries


def pytest_configure(config):
    import agentogami.testing.conformance.composition as composition
    import agentogami.testing.conformance.test_composition as tests
    patch = pytest.MonkeyPatch()
    patch.setattr(composition, "CATALOG", CATALOG)
    patch.setattr(tests, "CATALOG", CATALOG)
    config.add_cleanup(patch.undo)
