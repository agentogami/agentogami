"""Review fix 7 (brain-first-studio §3.2, the `list_my_agents` row): a held workspace writer never stalls
`list_my_agents` past its bound.

`_serving` reads each committed build's go-live record under the workspace writer. It takes the writer in its bounded form
(a busy resource waits 2 s, then refuses), and after one wait runs out the rest of the page is listed without the go-live
fact: the store's in-process writer lock is shared by its workspaces, so waiting again per agent would multiply the bound.
No database, no model: the facet is driven directly with Home's projection replaced by fixed rows.
"""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import agent_home, brain_home
from agentogami.hosts.agent_home import AgentHome, HomeAgent
from agentogami.hosts.product import ProductServices

WRITER_WAIT_S = 2.0   # WorkspaceStore.writer's own default bound


def test_a_held_writer_does_not_stall_list_my_agents_past_its_bound(tmp_path, monkeypatch):
    alice = Principal(client_id='c', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    products = ProductServices(tmp_path / 'workspaces')
    wids = [products.create(alice) for _ in range(3)]
    listed = AgentHome(agents=tuple(HomeAgent(workspace_id=wid, name=f'Agent {n}', status='live', version=1, spend=None)
                                    for n, wid in enumerate(wids)))

    async def home_agents(*_args, **_kwargs):
        return listed
    monkeypatch.setattr(agent_home, 'home_agents', home_agents)
    monkeypatch.setattr(brain_home, '_approvals', lambda kernel, authority: None)
    facet = brain_home.home_facet(SimpleNamespace(client=SimpleNamespace(root=tmp_path)), products, None, alice)

    held, release = threading.Event(), threading.Event()

    def hold():
        with products.owned(alice, wids[0]).writer(wids[0]):
            held.set()
            release.wait(WRITER_WAIT_S * len(wids) + 3)   # a stalled read ends when this lets go, never hangs the test
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        started = time.monotonic()
        page = asyncio.run(facet.agents(None))
        waited = time.monotonic() - started
    finally:
        release.set()
        holder.join(5)
    assert waited < WRITER_WAIT_S + 1.5, f'one bounded wait for the whole page, not one per agent ({waited:.1f} s)'
    assert [agent['workspace_id'] for agent in page['agents']] == wids, 'every agent is still listed'
    assert all('put_live' not in agent for agent in page['agents']), 'no go-live fact is guessed while the writer is busy'
