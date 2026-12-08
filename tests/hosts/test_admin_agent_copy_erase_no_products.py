"""Issue #111 / the operator's erase route is mounted on every host, so on a host with no product layer (a customer agent's
host, which may not have the brain package) it must answer the ordinary 404 of an unknown copy, and never import the copy module (which
imports the brain). A review found the lazy import ran first and crashed such a host with a 500."""
from __future__ import annotations

import sys

import pytest
from test_admin_budget_caps import OPS, capped_client, own_settings
from test_api import api_db, no_network, on_the_host, serving  # noqa: F401

pytestmark = pytest.mark.postgres   # no Studio fixture: this is the plain served host, whose create_app mounts no product layer


def test_the_erase_route_on_a_host_without_a_product_layer_is_a_404_and_never_imports_the_copy_module(api_db, tmp_path_factory, monkeypatch) -> None:
    tmp = tmp_path_factory.mktemp("erase")
    root = capped_client(tmp)
    for name in ("agentogami.hosts.agent_copy", "agentogami.hosts.agent_copy_routes"):
        monkeypatch.setitem(sys.modules, name, None)   # importing either now raises ImportError, as it does on a host without the brain package

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root) as api:
            assert api.kernel._products is None, "this host has no product layer"
            erased = await api.client.post("/api/admin/agent-copies/no-such-copy/erase", headers=OPS, json={"reason": "legal_order"})
            assert erased.status_code == 404, erased.text

    on_the_host(root, scenario())
