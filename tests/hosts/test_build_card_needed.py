"""Recheck of P9: a choice the design needed over an untouched default is shown as such, and an internal one needs the
client's own selection before the card can build.

P9 prepares the card with profile act (or audience internal) when the untouched default cannot be built. The recheck: the
card must say the design needed it (`needed_by_design`, with the validation `rule`) rather than show a plain default, and
the internal audience, which reads the whole workspace, is built only once the client selected it themselves
(`needs_client_choice`; the build refuses until then, by name, with no effect).
"""
import copy
import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.buildspec_destination import build_card

BASE = {'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None},
        'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None},
        'spec': {'profile': 'act', 'audience': 'internal'}, 'purpose': None, 'self_test_cap': None}


def test_the_card_names_a_choice_the_design_needed_and_asks_the_client_for_internal(monkeypatch):
    from agentogami.hosts import buildspec_destination as module
    monkeypatch.setattr(module, 'design_summary', lambda manifest: {'knowledge_sources': [], 'connections': []})
    needed = {**BASE, 'needed_by_design': {'profile': {'value': 'act', 'rule': 'approval-under-assist'},
                                           'audience': {'value': 'internal', 'rule': 'knowledge-audience'}}}
    card = build_card(needed)
    assert card['profile'] == {'value': 'act', 'allowed': ['assist', 'act'], 'default': True, 'revision': 0,
        'needed_by_design': True, 'rule': 'approval-under-assist', 'needs_client_choice': False}
    assert card['audience'] == {'value': 'internal', 'allowed': ['customer', 'internal'], 'default': True,
        'revision': 0, 'needed_by_design': True, 'rule': 'knowledge-audience', 'needs_client_choice': True}
    plain = build_card({**BASE, 'spec': {'profile': 'assist', 'audience': 'customer'}})
    for field in ('profile', 'audience'):
        assert (plain[field]['needed_by_design'], plain[field]['rule'], plain[field]['needs_client_choice']) == (
            False, None, False)


@pytest.mark.postgres
def test_an_internal_audience_the_design_needed_is_not_built_before_the_client_selects_it(brain_api_db, brain_client,
                                                                                          tmp_path):
    import httpx
    from clients.brain.test_asgi_brain import _secrets, _who
    from tests.hosts.test_brain_connection_services import on_the_host as on_brain_host
    from wiring_harness import settings_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'needed-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    store = products.owned(actor, wid)
    store.set_build_profile(wid, expected_revision=0, profile='act', principal={
        'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id})
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'NEEDED'})
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    approved = 'sha256:' + sha256(content.encode()).hexdigest()

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, \
                bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                destination = _KernelBuildDestination(products, kernel._spec_routes, actor, wid, client=client)
                shown = copy.deepcopy(destination.preconditions(wid))
                # the card this design would show had it needed the internal audience over the untouched default
                shown['build_manifest']['needed_by_design'] = {'audience': {'value': 'internal',
                                                                           'rule': 'knowledge-audience'}}
                action = SimpleNamespace(idempotency_key='k1', approval_id='a1', grant_id=None, prepared=SimpleNamespace(
                    tool='brain.build_agent', tool_version='1', resource_key=f'brain:workspace:{wid}',
                    args={'workspace_id': wid, 'spec_hash': approved},
                    model_dump=lambda mode='json': {'preconditions': shown}))
                with pytest.raises(WorkspaceError, match="not yet the client's own choice"):
                    destination._capture(action)
                assert store.status(wid).get('spec_ref') is None
    on_brain_host(brain_client, scenario())


def test_a_rebuild_after_the_needed_choice_was_recorded_is_still_the_same_build():
    """P8 with P9: approving a card whose profile the design needed records it (P7), so the next identical rebuild's
    manifest no longer carries `needed_by_design`; that is bookkeeping, not a new agent (no second card)."""
    from agentogami.hosts.buildspec_destination import _same_build
    committed = {**BASE, 'needed_by_design': {'profile': {'value': 'act', 'rule': 'approval-under-assist'}}}
    again = {**BASE, 'build_profile': {'profile': 'act', 'revision': 1, 'actor': {'subject_id': 'u1'}}}
    assert _same_build(again, committed)
