"""04.97 readonly wrapper over the delivered Retriever interface."""
import math

from agentogami.capabilities.knowledge.store import KEYWORD_LEGACY, check_keyword
from agentogami.capabilities.knowledge.text_normal import normalize_knowledge_text


class _EmbeddedQuery:
    """One already governed embedding, before the world holds the run lock.

    PgvectorRetriever remains responsible for dimension/model validation. This
    handle cannot call a provider or answer a different query.
    """
    def __init__(self, query, vectors):
        self.query = query
        # Existing EmbeddingVector is a frozen record with tuple coordinates.
        self.vectors = tuple(vectors)

    async def embed(self, texts):
        if texts != [self.query] or len(self.vectors) != 1:
            raise ValueError('world_embedding_query_changed')
        return self.vectors


class WorldRetriever:
    def __init__(self, access, *, index, embedder, floor=.1, keyword=KEYWORD_LEGACY):
        # The existing PgvectorRetriever floor; no new retrieval algorithm.
        if type(floor) not in (int, float) or not math.isfinite(floor) or not 0 <= floor <= 1:
            raise ValueError('invalid world retrieval floor')
        self._access, self.index, self.embedder, self.floor = access, index, embedder, floor
        self.keyword = check_keyword(keyword)   # R1: the keyword channel; `access` rebuilds the pinned copy's retriever with it

    def with_cosine_floor(self, floor):
        return type(self)(self._access, index=self.index, embedder=self.embedder, floor=floor, keyword=self.keyword)

    def with_keyword(self, keyword):
        """R6: the descriptor binds 'bm25' here for a spec that sets `retrieval.tools`, as the production retriever does."""
        return type(self)(self._access, index=self.index, embedder=self.embedder, floor=self.floor, keyword=keyword)

    async def search(self, query, *, scope, top_k):
        # Refuse a missing/foreign/unpinned world before gateway admission.
        async with self._access(self.index, scope, None, self.floor, self.keyword):
            pass
        # The actual ctx.models('embedding') role runs normally. It acquires
        # the runtime's run lock in its own admission UOW, so it must finish
        # before the readonly world transaction takes that same lock.
        query = normalize_knowledge_text(query)   # same text the chunks were stored under (idempotent in PgvectorRetriever)
        vectors = await self.embedder.embed([query])
        embedded = _EmbeddedQuery(query, vectors)
        async with self._access(self.index, scope, embedded, self.floor, self.keyword) as backend:
            return await backend.search(query, scope=scope, top_k=top_k)

    async def fetch(self, passage_id, *, scope):
        async with self._access(self.index, scope, self.embedder, self.floor, self.keyword) as backend:
            return await backend.fetch(passage_id, scope=scope)

    # R5: the optional structure methods, served from the same pinned copy. Only `search_in` embeds (before the run lock, like `search`);
    # the others read rows. The copy holds only the sources the agent's spec may read (`agent_knowledge_refs`), so a source that is
    # not in it is unknown here exactly as in production.

    async def search_in(self, query, *, scope, top_k, sources):
        async with self._access(self.index, scope, None, self.floor, self.keyword):
            pass
        query = normalize_knowledge_text(query)
        embedded = _EmbeddedQuery(query, await self.embedder.embed([query]))
        async with self._access(self.index, scope, embedded, self.floor, self.keyword) as backend:
            return await backend.search_in(query, scope=scope, top_k=top_k, sources=sources)

    async def catalog(self, *, scope, offset):
        async with self._access(self.index, scope, self.embedder, self.floor, self.keyword) as backend:
            return await backend.catalog(scope=scope, offset=offset)

    async def outline(self, source, *, scope, kind, depth, offset):
        async with self._access(self.index, scope, self.embedder, self.floor, self.keyword) as backend:
            return await backend.outline(source, scope=scope, kind=kind, depth=depth, offset=offset)

    async def mentions(self, phrase, *, scope, sources, offset, limit):
        async with self._access(self.index, scope, self.embedder, self.floor, self.keyword) as backend:
            return await backend.mentions(phrase, scope=scope, sources=sources, offset=offset, limit=limit)

    # R6: the reading methods, served from the same pinned copy; they read rows only (no embedding).

    async def read_section(self, source, section, *, scope):
        async with self._access(self.index, scope, self.embedder, self.floor, self.keyword) as backend:
            return await backend.read_section(source, section, scope=scope)

    async def read_pages(self, source, first, last, *, scope):
        async with self._access(self.index, scope, self.embedder, self.floor, self.keyword) as backend:
            return await backend.read_pages(source, first, last, scope=scope)

    async def read_around(self, passage_id, *, scope, before, after):
        async with self._access(self.index, scope, self.embedder, self.floor, self.keyword) as backend:
            return await backend.read_around(passage_id, scope=scope, before=before, after=after)
