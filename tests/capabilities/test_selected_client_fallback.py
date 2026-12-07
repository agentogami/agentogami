"""Feature regression for selected-client fallback snapshots outside the A1 board."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.conformance.assistant import check_model_census

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema


def test_selected_client_fallback_allowlist_is_explicit_and_survives_host_reopens(pg_schema: PgSchema) -> None:
    from agentogami.hosts.client import load_client
    from agentogami.testing.reference.harness import CLIENT_ROOT, ENV, ReferenceKernel

    selected = load_client(CLIENT_ROOT, ENV)
    before = selected.deploy.model_dump(mode="json")
    kernel = ReferenceKernel(pg_schema, client=selected)

    async def unchanged(opened):
        assert opened.client.deploy is selected.deploy
        assert opened.client.spec is selected.spec

    kernel._drive(unchanged)
    # Real gateway fallback attempts, then several fresh hosts that resolve
    # retained snapshots after the per-run fallback request has been cleared.
    check_model_census(kernel)

    async def retained(opened):
        assert opened.client.spec is selected.spec
        actual = opened.client.deploy.model_dump(mode="json")
        provider, model = selected.spec.models["main"].model.split(":", 1)
        alternate = actual["providers"][provider]["models"].pop("claude-haiku-5")
        assert alternate == before["providers"][provider]["models"][model]
        assert actual == before

    kernel._drive(retained)
    assert selected.deploy.model_dump(mode="json") == before
