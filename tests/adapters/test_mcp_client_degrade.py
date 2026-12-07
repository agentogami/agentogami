"""Item C, review S3-1/S3-2: a client's server that is down or blackholed costs one bounded stall per run, never one per model
step, and the enters of overlapping runs on the one assembled toolset never tear each other down."""
import asyncio
import time

import pytest
from pydantic_ai import RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import CombinedToolset, FunctionToolset
from pydantic_ai.usage import RunUsage

from agentogami.adapters import mcp as adapter
from agentogami.adapters.mcp.review import propose_pins
from agentogami.contracts import McpAllowEntry
from agentogami.kernel.compose.mcp import McpBindingSpec
from tests.adapters.mcp_client_fixtures import Fake, Keys, free_port, serve

GUARD = adapter.McpGuard(allow_private_network=True)


def _ctx():
    return RunContext(deps=None, model=TestModel(), usage=RunUsage())


def _binding(port):
    return McpBindingSpec.model_validate({'url': f'http://127.0.0.1:{port}/mcp', 'auth': {'secret': 'mcp_c_key'}})


class Blackhole:
    """Accepts TCP connections and never answers: what a firewall that drops packets after the handshake looks like."""

    def __init__(self):
        self.connections = 0
        self._writers = []

    async def __aenter__(self):
        async def handle(reader, writer):
            self.connections += 1
            self._writers.append(writer)
            await asyncio.sleep(3600)
        self.server = await asyncio.start_server(handle, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        for writer in self._writers:
            writer.close()
        self.server.close()


def test_a_blackholed_server_stalls_the_run_once_and_the_agents_other_tool_still_runs(monkeypatch):
    monkeypatch.setattr(adapter, 'CONNECT_BUDGET_S', 0.5)

    def other() -> str:
        """The agent's own tool."""
        return 'other ran'

    async def run():
        async with Blackhole() as hole:
            mcp = await adapter.build_toolset(_binding(hole.port), server_id='crm', allow={}, secrets=Keys(), guard=GUARD)
            combined = CombinedToolset([FunctionToolset([other]), mcp])
            started = time.monotonic()
            async with combined:
                after_enter = hole.connections
                for _ in range(6):                      # six model steps of the same run
                    tools = await combined.get_tools(_ctx())
                    assert 'other' in tools and not any(name.startswith('mcp__') for name in tools)
                assert await combined.call_tool('other', {}, _ctx(), tools['other']) == 'other ran'
                assert hole.connections == after_enter, 'a later step tried the blackholed server again'
            return time.monotonic() - started
    elapsed = asyncio.run(run())
    assert elapsed < 0.5 + 2.0, f'{elapsed:.1f}s: the stall was paid more than once'


def test_a_down_server_is_remembered_for_the_run_not_for_ever(monkeypatch):
    """The latch is the run's: the next run tries the server again (it may be back)."""
    monkeypatch.setattr(adapter, 'CONNECT_BUDGET_S', 0.5)

    async def run():
        port = free_port()
        mcp = await adapter.build_toolset(_binding(port), server_id='crm', allow={}, secrets=Keys(), guard=GUARD)

        async def first_run():
            async with mcp:
                assert await mcp.get_tools(_ctx()) == {}

        async def second_run():
            async with mcp:                              # a new run (its own task): the server is back
                assert mcp._source.is_running
        await asyncio.create_task(first_run())           # every run is a task of its own, with its own latch
        async with serve(Fake(), port=port):
            await asyncio.create_task(second_run())
    asyncio.run(run())


def test_overlapping_runs_one_failed_enter_and_one_good_do_not_tear_each_other_down(monkeypatch):
    monkeypatch.setattr(adapter, 'CONNECT_BUDGET_S', 2.0)

    async def run():
        port = free_port()
        async with serve(Fake(), port=port) as (url, fake):          # list once, to pin the tools
            found = await propose_pins(_binding(port), server_id='crm', allow={}, secrets=Keys(), guard=GUARD)
        pin = found['proposed_allowlist_patch']['lookup']['schema']
        allow = {'lookup': McpAllowEntry.model_validate({'effect': 'read', 'scopes': ['tools.read'], 'schema': pin})}
        mcp = await adapter.build_toolset(_binding(port), server_id='crm', allow=allow, secrets=Keys(), guard=GUARD)
        a_failed, b_entered, a_exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
        seen = {}

        async def run_a():
            async with mcp:                                          # the server is not up yet: this enter fails
                a_failed.set()
                await b_entered.wait()
            a_exited.set()

        async def run_b():
            await a_failed.wait()
            async with serve(Fake(), port=port):
                async with mcp:                                      # the server is up: this enter succeeds
                    b_entered.set()
                    await a_exited.wait()                            # A has now left
                    assert mcp._source.is_running, 'A\'s exit tore down B\'s connection'
                    seen['tools'] = await mcp.get_tools(_ctx())
        await asyncio.gather(run_a(), run_b())
        assert 'mcp__crm__lookup' in seen['tools']
        assert not mcp._source.is_running
    asyncio.run(run())


def test_runs_that_share_one_task_each_start_with_the_server_up_and_toolsets_never_share_a_latch(monkeypatch):
    """Re-review S4: the latch is the run's. A second run in the same task (an in-process test, a worker that reuses its task)
    and a different toolset (whose `id()` may even be a dead one's) never start out 'down'."""
    monkeypatch.setattr(adapter, 'CONNECT_BUDGET_S', 0.5)

    async def run():
        down_port, up_port = free_port(), free_port()
        first = await adapter.build_toolset(_binding(down_port), server_id='crm', allow={}, secrets=Keys(), guard=GUARD)
        second = await adapter.build_toolset(_binding(up_port), server_id='crm', allow={}, secrets=Keys(), guard=GUARD)
        async with serve(Fake(), port=up_port):
            async with first:                                    # run 1 of this task: the server is down
                assert await first.get_tools(_ctx()) == {}
                async with second:                               # another toolset in the same run: not down because of the first
                    assert second._source.is_running
            async with serve(Fake(), port=down_port):
                async with first:                                # run 2 of the SAME task: the server is back, nothing latched
                    assert first._source.is_running
    asyncio.run(run())
