"""D272 0030: this release never opens its kernel on a pre-0030 (raw request key) schema.

Before 0030 commits, stored request keys are raw; this release hashes every key, so a replay would miss and
admit a second run, and the later conversion would hash those digests again. `open_kernel` probes
`erased_runs` (created in 0030's own transaction) and refuses with the existing `DatabaseNotMigrated`
before any kernel write. After `--contract` the same deployment opens.
"""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import text
from wiring_harness import copy_client, key_secrets, restored_imports, settings_for

from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.wiring import DatabaseNotMigrated, open_kernel
from agentogami.kernel.state import migrate
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import isolated_schema, run_async


async def _counts(engine):
    async with engine.connect() as conn:
        return {name: (await conn.execute(text(f'SELECT count(*) FROM {name}'))).scalar_one()
                for name in ('run_requests', 'runs', 'spec_snapshots', 'policy_revisions')}


@pytest.mark.postgres
def test_d272_kernel_refuses_pre_0030_schema_then_opens_after_contract(pg_schema, tmp_path):
    root = copy_client(tmp_path)
    with isolated_schema(pg_schema.url) as schema:
        settings = settings_for(schema, tmp_path, root)

        async def scenario():
            engine = schema.engine()
            try:
                await migrate.upgrade(engine)  # routine expand path: stops at 0029
                async with engine.connect() as conn:
                    assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0029'
                before = await _counts(engine)
                async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, \
                        bootstrap(settings, secrets=key_secrets()) as host:
                    with pytest.raises(DatabaseNotMigrated):
                        async with open_kernel(host, load_client(root, 'dev'), http_client=http):
                            raise AssertionError('the kernel opened on a raw-key schema')
                assert await _counts(engine) == before == {
                    'run_requests': 0, 'runs': 0, 'spec_snapshots': 0, 'policy_revisions': 0}, \
                    'refused before register: no run_requests row or any other kernel write'
                await migrate.upgrade(engine, contract=True)
                async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, \
                        bootstrap(settings, secrets=key_secrets()) as host:
                    async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                        assert kernel.spec_ref is not None
            finally:
                await engine.dispose()
        with restored_imports():
            put_client_on_path(root)
            run_async(scenario())
