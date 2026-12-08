"""review (finding 3): a reading whose selection names an index pinned to another model than its reader's is refused BEFORE
any paid embedding. Without the check the text was sent and billed, and only then did the write (`store._checked_vector`, the
"index model changed" check) refuse it. The reader is a stub that records every call to `embed`; no database, no network."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from agentogami.contracts import GuardViolation, Principal, PrincipalKind
from agentogami.hosts import knowledge as host

OLD_MODEL, NEW_MODEL = 'openai/text-embedding-3-small', 'baai/bge-m3'


class Reader:
    def __init__(self, model_id):
        if model_id is not None:
            self.model_id = model_id
        self.calls = []

    async def embed(self, texts):
        self.calls.append(list(texts))
        raise AssertionError('the reader must not be called')   # stops the run at once if the guard did not refuse first


class Store:
    async def source_hash(self, *args, **kwargs):
        return None

    async def first_chunk_id(self, *args, **kwargs):
        return None


def ingestion():
    @asynccontextmanager
    async def units(scope):
        yield object()
    service = host.KnowledgeIngestion(Store(), units=units, fetcher=None, fence=None, authority=None, currency='USD')

    async def current(uow, deps):
        return None
    service._current = current
    return service


def publish(reader, *, index_model):
    principal = Principal(client_id='c', tenant_id='t', subject_id='u', kind=PrincipalKind.USER, scopes=frozenset())
    deps = SimpleNamespace(identity=SimpleNamespace(principal=principal, run_id='r1'))
    choice = {'kind': 'document', 'index': 'client-knowledge', 'model_id': index_model, 'dimensions': 1536, 'workspace_id': 'w1'}
    return ingestion()._publish(deps, choice, 'late.md', 'late.md', '# Late\n\nTicked before the switch.', reader)


def test_a_reader_on_another_model_than_the_selected_index_embeds_and_pays_nothing():
    reader = Reader(NEW_MODEL)
    with pytest.raises(GuardViolation, match='another embedding model'):
        asyncio.run(publish(reader, index_model=OLD_MODEL))
    assert reader.calls == [], 'nothing was sent, so nothing was billed'


def test_a_reader_on_the_selected_indexs_own_model_reaches_the_embedding_call():
    reader = Reader(OLD_MODEL)
    with pytest.raises(AssertionError, match='must not be called'):   # past the guard, into embed()
        asyncio.run(publish(reader, index_model=OLD_MODEL))
    assert len(reader.calls) == 1


def test_a_reader_that_names_no_model_is_refused_before_embed_too():
    """Strict (review round 2): compose only accepts a GovernedEmbedder, which names its model, so a reader without `model_id` is
    not trusted to match the index."""
    reader = Reader(None)
    with pytest.raises(GuardViolation, match='another embedding model'):
        asyncio.run(publish(reader, index_model=OLD_MODEL))
    assert reader.calls == []
