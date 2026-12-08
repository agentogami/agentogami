"""03.25/05.43: shared validation uses real host factories, preserving refusals."""
from dataclasses import replace

import pytest

from agentogami.hosts import requirements
from agentogami.hosts.client import load_client
from agentogami.testing.conformance import test_composition as shared
from agentogami.testing.reference.harness import CLIENT_ROOT, ENV
from agentogami.testing.reference.writes import fixture_client


@pytest.mark.parametrize("missing", [None, "postgres", "approval_endpoint", "scanner", "operator_queue", "assist"])
def test_shared_conformance_validation_retains_real_act_host_requirements(missing, monkeypatch):
    client = load_client(CLIENT_ROOT, ENV) if missing == "assist" else fixture_client()
    if missing not in (None, "assist"):
        actual = requirements.act_requirements()
        monkeypatch.setattr(requirements, "act_requirements", lambda: replace(actual, **{missing: None}))
        with pytest.raises(AssertionError, match="act-requirement"):
            shared.test_conformance_spec_passes_validation(client)
    else:
        shared.test_conformance_spec_passes_validation(client)
