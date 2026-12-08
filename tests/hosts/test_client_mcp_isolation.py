"""Item C, re-review S3: a module is trusted because it belongs to the account that runs the spec, not because it exists.

The module is a file of the deployment's client root named by a hash. Anyone who learns the name could list it in their own
spec; the server's key is the module owner's. So every use (listing the tools, a call) checks the RUN's principal against the
module's owner: the same account always; on our own platform the same person too. Sharing inside an account on a delivered host
is deliberate: the client's staff and the signed visitors of its public agent are other subjects of the account and use the
account's server with the account's key (the connector rule of W7a)."""
import asyncio
from types import SimpleNamespace

import pytest
from pydantic_ai import RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage

from agentogami.adapters import mcp as adapter
from agentogami.adapters.mcp.review import propose_pins
from agentogami.contracts import McpAllowEntry
from agentogami.hosts.client_mcp import for_host
from agentogami.kernel.compose.mcp import McpBindingSpec
from tests.adapters.mcp_client_fixtures import Fake, Keys, serve

DECLARATION = {'v': 1, 'name': 'crm', 'url': 'https://mcp.example/mcp', 'auth': {'kind': 'bearer', 'ref': 'mcp_crm_key'},
               'owner': {'client_id': 'c1', 'tenant_id': 'tA', 'subject_id': 'u1'}}


def _who(client='c1', tenant='tA', subject='u1'):
    return SimpleNamespace(client_id=client, tenant_id=tenant, subject_id=subject)


def _ctx(principal):
    deps = None if principal is None else SimpleNamespace(identity=SimpleNamespace(principal=principal))
    return RunContext(deps=deps, model=TestModel(), usage=RunUsage())


@pytest.mark.parametrize('platform,who,admitted', [
    (False, _who(), True),
    (False, _who(subject='visitor-9'), True),             # delivered host: the account's staff and visitors use the account's server
    (False, _who(tenant='tB'), False),                    # another account
    (False, _who(client='c2'), False),                    # another deployment's client
    (True, _who(), True),                                 # our platform: the person who connected it
    (True, _who(subject='u2'), False),                    # our platform: another person of the same account is refused
    (True, _who(tenant='tB'), False),
])
def test_a_run_may_use_a_connected_server_only_when_it_belongs_to_its_account(platform, who, admitted):
    bound = for_host(None, None, platform=platform, environ={}).bind(DECLARATION)
    assert bound.principal_check(_ctx(who)) is admitted
    assert bound.principal_check(_ctx(None)) is False     # no principal in the run: fail closed


def test_another_accounts_run_neither_lists_nor_calls_the_server_and_the_server_sees_nothing():
    async def run():
        async with serve(Fake()) as (url, fake):
            binding = McpBindingSpec.model_validate({'url': url, 'auth': {'secret': 'mcp_crm_key'}})
            guard = adapter.McpGuard(allow_private_network=True)
            found = await propose_pins(binding, server_id='crm', allow={}, secrets=Keys(), guard=guard)
            pin = found['proposed_allowlist_patch']['lookup']['schema']
            allow = {'lookup': McpAllowEntry.model_validate({'effect': 'read', 'scopes': ['tools.read'], 'schema': pin})}
            bound = for_host(None, None, platform=False, environ={}).bind(DECLARATION)
            toolset = await adapter.build_toolset(binding, server_id='crm', allow=allow, secrets=Keys(), guard=guard,
                                                  principal_check=bound.principal_check)
            async with toolset:
                # entering a toolset knows no principal yet: the connection handshake is the one request a foreign run can
                # cause; it returns nothing to that run, and no listing or call follows
                seen = len(fake.auth_headers)
                assert await toolset.get_tools(_ctx(_who(tenant='tB'))) == {}
                with pytest.raises(adapter.MCPTransportError):
                    await toolset.call_tool('mcp__crm__lookup', {'thing': 'x'}, _ctx(_who(tenant='tB')), None)
                assert len(fake.auth_headers) == seen and fake.calls == []
                # the owner's account lists it
                assert 'mcp__crm__lookup' in await toolset.get_tools(_ctx(_who()))
    asyncio.run(run())


# S4 (approval): the spec's owner, at compose and at export -------------------------------------------------------------------

def _products(principal):
    store = SimpleNamespace(status=lambda wid: {'principal': principal} if wid == 'ws_aaaaaaaaaaaa' else (_ for _ in ()).throw(KeyError(wid)))
    return SimpleNamespace(store=lambda: store)


@pytest.mark.parametrize('spec_name,owner,admitted', [
    ('ws_aaaaaaaaaaaa', {'client_id': 'c1', 'tenant_id': 'tA', 'subject_id': 'u1'}, True),
    ('ws_aaaaaaaaaaaa', {'client_id': 'c1', 'tenant_id': 'tA', 'subject_id': 'u2'}, False),     # another person of the account
    ('ws_aaaaaaaaaaaa', {'client_id': 'c1', 'tenant_id': 'tB', 'subject_id': 'u1'}, False),     # another account
    ('ws_bbbbbbbbbbbb', {'client_id': 'c1', 'tenant_id': 'tA', 'subject_id': 'u1'}, False),     # a workspace nobody owns
    ('brain', {'client_id': 'c1', 'tenant_id': 'tA', 'subject_id': 'u1'}, False),               # not a built agent at all
])
def test_on_our_platform_a_spec_may_list_only_the_module_of_the_person_who_owns_its_workspace(spec_name, owner, admitted):
    from agentogami.hosts.client_mcp import workspace_owner
    host = for_host(None, None, platform=True, environ={}, spec_owner=lambda name: workspace_owner(
        _products({'client_id': 'c1', 'tenant_id': 'tA', 'subject_id': 'u1'}), name))
    declaration = {**DECLARATION, 'owner': owner}
    assert host.admits_spec(SimpleNamespace(name=spec_name), declaration) is admitted


@pytest.mark.parametrize('tenant,admitted', [('tA', True), ('tB', False)])
def test_on_a_delivered_host_a_spec_may_list_only_the_module_of_an_account_of_its_own_deployment(tenant, admitted):
    host = for_host(None, None, platform=False, environ={}, accounts=frozenset({'tA'}))
    declaration = {**DECLARATION, 'owner': {**DECLARATION['owner'], 'tenant_id': tenant}}
    assert host.admits_spec(SimpleNamespace(name='agent'), declaration) is admitted


def test_a_host_that_cannot_say_who_owns_the_spec_admits_no_module():
    assert for_host(None, None, platform=False, environ={}).admits_spec(SimpleNamespace(name='x'), DECLARATION) is False


def test_the_export_takes_only_the_module_of_the_person_who_exports(tmp_path):
    from agentogami import client_mcp
    from agentogami.hosts.client_export import ExportRefused, client_mcp_sources
    declaration = client_mcp.declaration_of(name='crm', url='https://mcp.example/mcp', owner=DECLARATION['owner'])
    module = client_mcp.module_name(declaration)
    (tmp_path / 'src' / module).mkdir(parents=True)
    (tmp_path / 'src' / module / '__init__.py').write_text(client_mcp.source_of(declaration), encoding='utf-8')
    assert list(client_mcp_sources(tmp_path, [module], owner=('c1', 'tA', 'u1'))) == [module]          # the owner's own
    for stranger in (('c1', 'tB', 'u1'), ('c1', 'tA', 'u2'), ('c2', 'tA', 'u1')):
        with pytest.raises(ExportRefused):
            client_mcp_sources(tmp_path, [module], owner=stranger)
