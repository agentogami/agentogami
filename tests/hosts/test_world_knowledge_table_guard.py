"""Live round 2 review (finding 1): a sampled client table may not take the name of a knowledge table the world clones.

The world's `quality_<id>` schema holds the fixture's own tables AND the clones of the knowledge tables a pinned world copies
(`hosts/test_world_knowledge.WORLD_KNOWLEDGE_TABLES`). A fixture table with a clone's name would make `metadata.create_all` skip the
clone and the copy fail with an unclear SQL error (or, with fitting columns, make a card read the client's rows). The world refuses
such a fixture by name before any DDL: `unsupported_world_knowledge_tables`. Without pinned knowledge the name is the client's own.
"""
import asyncio
from types import SimpleNamespace

import pytest

from agentogami.capabilities.quality.models import QualityScope, normalize_fixture
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.contracts import SpecRef
from agentogami.hosts.test_world import TestWorldHost, demo_fixture

PIN = {'index_name': 'manuals', 'source_id': 'doc', 'content_sha256': 'a' * 64, 'chunk_count': 1, 'byte_count': 10}


def _world():
    scope = QualityScope(client_id='client-guard', tenant_id='t1', workspace_id='w1', subject_id='u1')
    ref = SpecRef(client_id=scope.client_id, name='agent', version='1', spec_hash='0' * 64)
    async def authorize(connection, selected):
        raise AssertionError('a refused fixture must not reach the database')
    world = TestWorldHost(QualityHostStore(None, authorize=authorize), scope=scope, target_ref=ref)
    world.woocommerce = SimpleNamespace(specs={})    # what `bind_host` gives; the fixture below records no Woo read
    return scope, world


def _fixture(scope, table, refs):
    raw = demo_fixture(scope).model_dump(mode='json', by_alias=True)
    raw['schema']['schemas'][0]['tables'][0]['name'] = table
    raw['synthetic_rows'] = {table: raw['synthetic_rows']['orders']}
    raw['knowledge_refs'] = refs
    return normalize_fixture(raw)


def _prepare(world, payload):
    return asyncio.run(world._prepare_serial(None, None, payload))


@pytest.mark.parametrize('table', ['indexes', 'sources', 'chunks', 'ocr_jobs'])
def test_a_fixture_table_named_like_a_knowledge_clone_is_refused_when_knowledge_is_pinned(table):
    scope, world = _world()
    with pytest.raises(ValueError, match='unsupported_world_knowledge_tables'):
        _prepare(world, _fixture(scope, table, [PIN]))


def test_the_guard_only_applies_when_knowledge_is_pinned():
    """The same table name without pins is not refused by this guard (it fails later, at the store, which this test never reaches)."""
    scope, world = _world()
    with pytest.raises(AttributeError, match='worker_id'):    # past the guard: the (absent) lease is first read by `_store_for`
        _prepare(world, _fixture(scope, 'ocr_jobs', []))
