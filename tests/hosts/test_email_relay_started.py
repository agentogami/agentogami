"""Batch 4 seam: the host starts the platform's email relay loop, so a Go live agent's approved send is actually sent.

`open_kernel` on a platform with product services and an agent that selects `email` makes `platform_mail_for`'s relay and runs
its loop as the task `platform-email` while the kernel is open; the loop stops when the kernel closes. Without the start, every
live agent's email would wait in its outbox until the run's wait ended `unknown`."""
import asyncio

import httpx
import pytest

from test_api import api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_email_by_rule import _root
from test_email_capability import REF
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.hosts import email_platform
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel

pytestmark = pytest.mark.postgres


def test_the_host_starts_the_platform_email_relay_loop_and_stops_it_with_the_kernel(api_db, tmp_path, monkeypatch):
    root = _root(tmp_path, {'account': REF, 'allowed_recipients': ['ana@client.example']})
    (root / 'deploy' / 'dev.email.yaml').unlink()   # the platform: the workspace's owner sends, not an operator's file
    settings = settings_for(api_db, tmp_path, root)
    seen = {}

    class Relay:
        notices = None

        async def run(self, stop):
            seen['started'] = True
            await stop.wait()
            seen['stopped'] = True

    def made(**kwargs):
        seen['made'] = sorted(kwargs)
        return Relay()
    monkeypatch.setattr(email_platform, 'platform_mail_for', made)

    async def run():
        products = ProductServices(root / 'workspaces')
        secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
        async with httpx.AsyncClient() as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, products=products) as kernel:
                await asyncio.sleep(0.05)
                seen['task'] = [task for task in asyncio.all_tasks() if task.get_name() == 'platform-email']
                seen['kernel'] = kernel._platform_mail
            seen['after'] = [task.done() for task in seen['task']]
    on_the_host(root, run())
    assert seen.get('started') is True and len(seen['task']) == 1, seen
    assert seen['kernel'] is not None and seen['made'] == ['client_id', 'composer', 'email', 'origin', 'products']
    assert seen['after'] == [True], 'the loop is stopped (set, then cancelled by the host) when the kernel closes'


def test_the_ledger_is_pruned_of_answers_older_than_its_keep_and_never_of_newer_ones(tmp_path):
    """Batch 4 seam: one ledger file per send key would grow for ever; a pass prunes files older than LEDGER_KEEP_S (at most once
    every PRUNE_EVERY_S) and leaves the newer ones, which still answer a replayed key."""
    import os
    import time
    ledger = tmp_path / '.platform' / 'email-relay'
    (ledger / 'ws_a').mkdir(parents=True)
    (ledger / 'ws_b').mkdir(parents=True)
    old, new = ledger / 'ws_a' / ('a' * 32 + '.json'), ledger / 'ws_a' / ('b' * 32 + '.json')
    alone = ledger / 'ws_b' / ('c' * 32 + '.json')
    for path in (old, new, alone):
        path.write_text('{"outcome": "sent"}')
    now = time.time()
    for path in (old, alone):
        os.utime(path, (now - email_platform.LEDGER_KEEP_S - 60,) * 2)
    assert email_platform.prune_ledger(ledger, now=now) == 2
    assert not old.exists() and new.is_file() and not alone.exists() and not (ledger / 'ws_b').exists()
    assert email_platform.prune_ledger(ledger, now=now) == 0


def test_the_lookup_refusals_kept_in_memory_are_bounded():
    from agentogami.hosts.http_recipes import LOOKUP_REFUSALS_KEPT, RecipeTools
    tools = RecipeTools.__new__(RecipeTools)
    RecipeTools.__init__(tools, None, authority=None, env='prod')
    for n in range(LOOKUP_REFUSALS_KEPT + 10):
        tools.lookup_refusals.append(('c', f's{n}', 'find_order'))
    assert len(tools.lookup_refusals) == LOOKUP_REFUSALS_KEPT and tools.lookup_refusals[0][1] == 's10'
