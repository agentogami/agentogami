"""Item C, review S2-2: the private-network flag is honoured by a client's own delivered host only, and a platform
self-test is the platform's: its target kernel has no product layer of its own, which must not read as a delivered host."""
import ast
from pathlib import Path

import pytest

from agentogami.hosts.client_mcp import ENV_FLAG, for_host
from test_quality_test_world import owned_world_resources  # noqa: F401  (fixture)
from test_api import api_db, no_network, on_the_host  # noqa: F401  (fixtures)

FLAG = {ENV_FLAG: '1'}
OWNER = ('c1', 't1', 'u1')


def test_a_platform_self_test_refuses_a_private_address_even_with_the_flag_set():
    world = for_host(None, None, platform=True, environ=FLAG, owner=OWNER, fake_writes=True)
    assert world.allow_private_network is False and world._fake_writes is True


def test_a_delivered_host_with_the_flag_set_allows_its_private_network():
    assert for_host(None, None, platform=False, environ=FLAG).allow_private_network is True
    assert for_host(None, None, platform=False, environ={}).allow_private_network is False


def test_the_wiring_builds_the_self_test_worlds_binder_as_the_platforms():
    """The self-test branch of hosts/wiring.py must say platform=True (its target kernel has no products, which is what
    made the first version read it as a delivered host); the other branch decides from the products."""
    tree = ast.parse((Path(__file__).parents[2] / 'agentogami' / 'hosts' / 'wiring.py').read_text(encoding='utf-8'))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'for_host']
    assert len(calls) == 2
    fakes = {bool(next((kw.value.value for kw in call.keywords if kw.arg == 'fake_writes'), False)): call for call in calls}
    world = fakes[True]
    assert next(kw.value.value for kw in world.keywords if kw.arg == 'platform') is True


# S4 (re-review): the runtime proof, beside the AST test above ----------------------------------------------------------------

@pytest.mark.postgres
def test_an_opened_self_test_kernel_refuses_a_loopback_server_even_with_the_flag_set(
        api_db, tmp_path, monkeypatch, owned_world_resources):
    import asyncio
    from uuid import uuid4
    import httpx
    from test_api import token_values
    from test_sealed_credentials import credential_root
    from wiring_harness import edit_yaml, key_secrets, settings_for
    from agentogami.adapters import mcp as adapter
    from agentogami.adapters.mcp.review import propose_pins
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.contracts import SpecRef
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client
    from agentogami.hosts.test_world import TestWorldHost
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.compose.load import spec_hash
    from agentogami.kernel.compose.mcp import McpBindingSpec
    from agentogami.testing.census.models import CensusTransport, Text
    from tests.adapters.mcp_client_fixtures import Fake, Keys, serve
    monkeypatch.setenv(ENV_FLAG, '1')
    root = credential_root(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': []}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: raw['identity']['tokens'][0].update(client_staff=True))
    settings = settings_for(api_db, tmp_path, root)
    files = load_client(root, 'dev')
    ref = SpecRef(client_id=settings.client_id, name=files.spec.name, version=files.spec.version, spec_hash=spec_hash(files.spec))
    scope = QualityScope(client_id=settings.client_id, tenant_id='t1', workspace_id=uuid4().hex, subject_id='u1')
    declaration = {'v': 1, 'name': 'crm', 'url': 'http://127.0.0.1:1/mcp', 'auth': {'kind': 'bearer', 'ref': 'mcp_crm_key'},
                   'owner': {'client_id': settings.client_id, 'tenant_id': 't1', 'subject_id': 'u1'}}

    async def scenario():
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [Text('x')])) as http, \
                bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async def authorize(conn, selected):
                return None
            world = TestWorldHost(QualityHostStore(host.engine, authorize=authorize), scope=scope, target_ref=ref)
            async with open_kernel(host, files, http_client=http, _test_world=world) as kernel:
                binder = kernel.composer._client_mcp
                assert binder._fake_writes is True and binder.allow_private_network is False
                bound = binder.bind(declaration)
                async with serve(Fake()) as (url, fake):
                    found = await propose_pins(McpBindingSpec.model_validate({'url': url, 'auth': {'secret': 'mcp_crm_key'}}),
                                               server_id='crm', allow={}, secrets=Keys(), guard=bound.guard)
                    assert found['status'] == 'unverified' and fake.auth_headers == []
    on_the_host(root, scenario())
