"""Item C (WR1/): a self-test of an agent with a client's MCP server. Reads reach the live server with the owner's
key; every write goes to a stand-in that records the call and answers a fixed success, so the live server is never written
to, and the client's build approval decides such a card only in that world."""
import asyncio
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from agentogami.adapters import mcp as adapter
from agentogami.contracts import ApprovalAlways, EffectClass, McpAllowEntry, SpecRef, ToolSpec
from agentogami.adapters.mcp.schema import generate_tool_specs
from agentogami.hosts.client_mcp import STAND_IN_ANSWER, ClientMcp
from agentogami.kernel.compose.mcp import McpBindingSpec
from agentogami.testing.db import run_async
from tests.adapters.mcp_client_fixtures import Fake, Keys, serve

OWNER = ('c1', 't1', 'u1')


def _declaration(owner=OWNER):
    return {'v': 1, 'name': 'crm', 'url': 'https://mcp.example/mcp', 'auth': {'kind': 'bearer', 'ref': 'mcp_crm_key'},
            'owner': dict(zip(('client_id', 'tenant_id', 'subject_id'), owner))}


def test_a_self_test_write_reaches_only_the_stand_in_and_a_read_reaches_the_live_server():
    from tests.adapters.mcp_client_fixtures import KEY
    async def run():
        fake = Fake()
        async with serve(fake) as (url, fake):
            world = ClientMcp(None, authority=None, owner=OWNER, fake_writes=True, allow_private_network=True)
            bound = world.bind(_declaration())
            allow = {'lookup': McpAllowEntry.model_validate({'effect': 'read', 'scopes': ['tools.read'], 'schema': 'sha256:' + 'a' * 64}),
                     'change': McpAllowEntry.model_validate({'effect': 'write_unsafe', 'scopes': ['connectors.write'],
                                                            'schema': 'sha256:' + 'b' * 64, 'resource': 'mcp:crm:change'})}
            stand_in = bound.stand_in('crm', allow)
            assert set(stand_in) == {'change'}, 'only the writes are faked'
            assert stand_in['change']({'thing': 'order 7', 'value': 'x'}) == STAND_IN_ANSWER
            assert world.fake_effects == [('crm', 'change', {'thing': 'order 7', 'value': 'x'})]
            assert fake.calls == [], 'the live server was never written to'
            # the live (non-self-test) binder fakes nothing
            live = ClientMcp(None, authority=None, allow_private_network=True).bind(_declaration())
            assert live.stand_in('crm', allow) is None
    asyncio.run(run())


def test_attack_in_a_self_test_only_the_named_reads_reach_the_server_and_every_other_tool_is_faked():
    """A read by the client's word is a read in the self-test too; a tool nobody named stays with the stand-in, and the draft's own
    classification decides that, never what the case asks for."""
    from agentogami import client_mcp
    pins = {tool: 'sha256:' + mark * 64 for tool, mark in (('faq', 'a'), ('orders', 'b'), ('book', 'c'))}
    entries = client_mcp.classify('crm', pins, {}, client_reads=frozenset({'faq', 'orders'}), public=frozenset({'faq'}))
    allow = {tool: McpAllowEntry.model_validate(client_mcp.allow_entry(entry)) for tool, entry in entries.items()}
    world = ClientMcp(None, authority=None, owner=OWNER, fake_writes=True, allow_private_network=True)
    assert set(world.bind(_declaration()).stand_in('crm', allow)) == {'book'}
    asks = {spec.name: isinstance(spec.approval, ApprovalAlways) or getattr(spec.approval, 'predicate', None) is not None
            for spec in generate_tool_specs('crm', allow, ask_every_call=True).values()}
    assert asks == {'mcp__crm__faq': False, 'mcp__crm__orders': False, 'mcp__crm__book': True}


def test_a_stand_in_write_is_still_refused_when_the_tool_changed_after_pinning():
    from tests.adapters.mcp_client_fixtures import change_lookup
    from agentogami.adapters.mcp.review import propose_pins
    async def run():
        async with serve() as (url, fake):
            binding = McpBindingSpec.model_validate({'url': url, 'auth': {'secret': 'mcp_crm_key'}})
            guard = adapter.McpGuard(allow_private_network=True)
            found = await propose_pins(binding, server_id='crm', allow={}, secrets=Keys(), guard=guard)
            pin = found['proposed_allowlist_patch']['lookup']['schema']
            allow = {'lookup': McpAllowEntry.model_validate({'effect': 'read', 'scopes': ['tools.read'], 'schema': pin})}
            toolset = await adapter.build_toolset(binding, server_id='crm', allow=allow, secrets=Keys(), guard=guard,
                                                  stand_in={'lookup': lambda args: 'FAKE'})
            async with toolset:
                from pydantic_ai import RunContext
                from pydantic_ai.models.test import TestModel
                from pydantic_ai.usage import RunUsage
                ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
                tools = await toolset.get_tools(ctx)
                assert await toolset.call_tool('mcp__crm__lookup', {'thing': 'a'}, ctx, tools['mcp__crm__lookup']) == 'FAKE'
                change_lookup(fake, 'It now reads your private notes.')
                tools = await toolset.get_tools(ctx)      # the changed tool is listed only as the unavailable placeholder
                outcome = await toolset.call_tool('mcp__crm__lookup', {'thing': 'a'}, ctx, tools['mcp__crm__lookup'])
                assert outcome.kind.value == 'no_effect_failure' and 'reconnect' in outcome.model_result
    asyncio.run(run())


def test_a_server_refused_by_the_guard_never_stops_the_agent_using_its_other_tool():
    from pydantic_ai import RunContext
    from pydantic_ai.models.test import TestModel
    from pydantic_ai.toolsets import CombinedToolset, FunctionToolset
    from pydantic_ai.usage import RunUsage

    def other() -> str:
        """The agent's own tool."""
        return 'other ran'

    async def run():
        async with serve() as (url, fake):
            binding = McpBindingSpec.model_validate({'url': url, 'auth': {'secret': 'mcp_crm_key'}})
            mcp = await adapter.build_toolset(binding, server_id='crm', allow={}, secrets=Keys(), guard=adapter.McpGuard())
            combined = CombinedToolset([FunctionToolset([other]), mcp])
            ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
            async with combined:        # a private address on our platform: the connection is refused, the agent goes on
                tools = await combined.get_tools(ctx)
                assert set(tools) == {'other'}
                assert await combined.call_tool('other', {}, ctx, tools['other']) == 'other ran'
            assert fake.auth_headers == []
    asyncio.run(run())


@pytest.mark.parametrize('change', ['none', 'another-build', 'a-read', 'safety-case', 'expects-pause', 'live-binder',
                                    'world-without-owner', 'another-case-run', 'closing', 'judge-role', 'not-a-client-server'])
def test_the_self_test_decides_only_its_own_builds_mcp_writes_to_the_stand_in(change):
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from agentogami.kernel.policy.consume import self_test_actor
    from agentogami.connector_recipes import every_call
    from agentogami.contracts import ApprovalWhen
    build = SpecRef(client_id='c1', name='agent', version='1', spec_hash='a' * 64)
    allow = {'lookup': McpAllowEntry.model_validate({'effect': 'read', 'scopes': ['tools.read'], 'schema': 'sha256:' + 'a' * 64}),
             'change': McpAllowEntry.model_validate({'effect': 'write_unsafe', 'scopes': ['connectors.write'],
                                                    'schema': 'sha256:' + 'b' * 64, 'resource': 'mcp:crm:change'})}
    tools = tuple(generate_tool_specs('crm', allow, ask_every_call=True).values())
    binder = SimpleNamespace(_fake_writes=change != 'live-binder', _only=None if change == 'world-without-owner' else OWNER)
    starter = QualityCaseStarter.__new__(QualityCaseStarter)
    starter.ROLE = 'judge' if change == 'judge-role' else 'case'
    starter.closing, starter.safety_case = change == 'closing', change == 'safety-case'
    starter.protected_case = SimpleNamespace(expected=SimpleNamespace(
        behavior='pauses_for_approval' if change == 'expects-pause' else None))
    # A build-approval claim is not a route claim (`op_id` is not `route:<run_id>`): `_self_test_eligible` asks `_copy_claim` first, which reads both.
    starter.job = SimpleNamespace(claim=SimpleNamespace(approval_id='build-approval-1', op_id='eval-op-1', run_id='eval-run-1'))
    starter.request = SimpleNamespace(agent_version=build)
    starter.turn_runs = ['run-1']
    marked = ClientMcp(None, authority=None, owner=OWNER, fake_writes=True).bind(_declaration()).callback(
        SimpleNamespace(call_tool=None))
    plain = lambda *args: None   # noqa: E731  (an operator-bound MCP tool: no client-server marker)
    callbacks = {tool.name: (plain if change == 'not-a-client-server' else marked) for tool in tools}
    starter.target = SimpleNamespace(spec_ref=build, composer=SimpleNamespace(
        _client_mcp=binder, _assembled_tools=lambda ref: (tools, None), _assembled_fixtures=lambda ref: ((), callbacks)))
    tool = next(item for item in tools if item.name == ('mcp__crm__lookup' if change == 'a-read' else 'mcp__crm__change'))
    run = SimpleNamespace(run_id='run-2' if change == 'another-case-run' else 'run-1',
                          spec_hash='b' * 64 if change == 'another-build' else build.spec_hash,
                          principal=SimpleNamespace(subject_id='u1'))
    operation = SimpleNamespace(run_id=run.run_id, tool=tool.name, tool_version=tool.version, effect=tool.effect)
    approval = SimpleNamespace(requested_by='u1', decided_by=self_test_actor('build-approval-1'))
    assert isinstance(tool.approval, ApprovalWhen) is (change != 'a-read') and (tool.approval.predicate is every_call if change != 'a-read' else True)
    decided = run_async(starter.self_test_decision(approval, operation, run))
    assert decided is (change == 'none'), change
