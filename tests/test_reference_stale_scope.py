"""The reusable stale-holder proof uses a selected client's real budget scopes."""

from pathlib import Path

import pytest

from agentogami.hosts.client import load_client
from agentogami.hosts.new import create_client
from agentogami.testing.conformance.assistant import check_stale_holder
from agentogami.testing.db import PgSchema
from agentogami.testing.reference.harness import ReferenceKernel


def test_generated_client_stale_holder_keeps_configured_budget_scopes(
    pg_schema: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "client"
    create_client("stale-fixture", root)
    monkeypatch.syspath_prepend(str(root / "src"))
    client = load_client(root, "dev")
    assert client.spec.budget.per_deployment_day is not None
    kernel = ReferenceKernel(pg_schema, client=client)
    kernel.principal = kernel.principal.model_copy(update={"scopes": frozenset({"text.read"})})
    check_stale_holder(kernel)
