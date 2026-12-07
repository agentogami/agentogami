"""Scoped offline KeywordRetriever for spec 04.32; never a production backend."""

from __future__ import annotations

import re
from collections.abc import Iterable

from agentogami.contracts import Passage, TenantScope


class KeywordRetriever:
    
    # required client+tenant scope, tuple record keys, typed passages and record-tenant recheck.
    def __init__(self) -> None:
        self._docs: dict[tuple[str, str, str], Passage] = {}
        self.calls: list[tuple[str, TenantScope, str]] = []

    def clear(self) -> None:
        self._docs.clear()
        self.calls.clear()

    def add(self, passages: Iterable[Passage], *, scope: TenantScope) -> None:
        self._scope(scope)
        for passage in passages:
            passage = Passage.model_validate(passage)
            if passage.tenant_id != scope.tenant_id:
                raise ValueError("passage belongs to another tenant")
            self._docs[(scope.client_id, scope.tenant_id, passage.id)] = passage

    @staticmethod
    def _scope(scope: TenantScope) -> None:
        if not isinstance(scope, TenantScope):
            raise TypeError("retrieval requires a TenantScope")

    def _record(self, method: str, scope: TenantScope, value: str) -> None:
        self._scope(scope)
        self.calls.append((method, scope, value))
        # Reuse the existing fixture census desk; pure adapter checks have no dispatch token.
        from agentogami.testing.fakes.capability_conformance import CENSUS
        census = CENSUS.get()
        if census is not None:
            from agentogami.kernel.dispatch.capability import authorized_action
            census.ran(self._TOOL[method], authorized_action())

    # R5: the tool each method serves (the structure methods are `StructuredKeywordRetriever`'s)
    _TOOL = {"search": "search_knowledge", "fetch": "fetch_passage", "search_in": "search_knowledge", "catalog": "list_knowledge",
             "outline": "get_outline", "mentions": "find_mentions",
             "read_section": "read_section", "read_pages": "read_pages", "read_around": "read_around"}

    async def search(self, query: str, *, scope: TenantScope, top_k: int) -> list[Passage]:
        self._record("search", scope, query)
        return self._search(query, scope, top_k)

    def _search(self, query: str, scope: TenantScope, top_k: int) -> list[Passage]:
        if type(top_k) is not int or top_k < 1:
            raise ValueError("top_k must be a positive integer")
        terms = {word for word in re.split(r"\W+", query.lower()) if len(word) > 1}
        if not terms:
            return []
        hits = []
        for key, passage in self._docs.items():
            # A stale/malicious index key is not the record's authority.
            if key[:2] != (scope.client_id, scope.tenant_id) or passage.tenant_id != scope.tenant_id:
                continue
            score = sum(1 for term in terms if term in passage.text.lower()) / len(terms)
            if score >= 0.1:  # spec 04.30's relevance floor, as legacy KeywordRetriever
                hits.append(passage.model_copy(update={"score": round(score, 4)}))
        hits.sort(key=lambda passage: (-passage.score, passage.id))
        return hits[:top_k]

    async def fetch(self, passage_id: str, *, scope: TenantScope) -> Passage | None:
        self._record("fetch", scope, passage_id)
        passage = self._docs.get((scope.client_id, scope.tenant_id, passage_id))
        if passage is None or passage.tenant_id != scope.tenant_id or passage.id != passage_id:
            return None
        return passage.model_copy(update={"score": 1.0})


class StructuredKeywordRetriever(KeywordRetriever):
    """R5: the offline retriever with the optional `retrieval.structure.StructuredRetriever` methods, so the conformance suite can run
    the structure tools' isolation checks without a database. A source is a passage's `source` label (its id and its name are
    that label); there is no anatomy, so an outline says the source has none. Resolution looks only at the caller's own sources, as
    the production store does, which is why a source of another tenant is "unknown" here too. Never a production backend."""

    def _own(self, scope: TenantScope) -> dict[str, list[Passage]]:
        self._scope(scope)
        found: dict[str, list[Passage]] = {}
        for key, passage in sorted(self._docs.items(), key=lambda item: item[1].id):
            if key[:2] == (scope.client_id, scope.tenant_id) and passage.tenant_id == scope.tenant_id:
                found.setdefault(passage.source, []).append(passage)
        return found

    def _resolve(self, scope: TenantScope, values):
        from agentogami.capabilities.retrieval.structure import resolve_sources
        own = self._own(scope)
        ids, refusal = resolve_sources(values, [(name, name) for name in sorted(own)])
        return own, ids, refusal

    async def search_in(self, query: str, *, scope: TenantScope, top_k: int, sources):
        from agentogami.capabilities.retrieval.structure import FoundPassage, SearchIn, SourceHits, ref_of
        self._record("search_in", scope, query)
        own, ids, refusal = self._resolve(scope, [] if sources is None else sources)
        if refusal is not None:
            return SearchIn(refusal=refusal)
        found = self._search(query, scope, top_k * 4)
        found = [p for p in found if sources is None or p.source in ids]
        counted: dict[str, int] = {}
        for passage in found:
            counted[passage.source] = counted.get(passage.source, 0) + 1
        return SearchIn(passages=tuple(FoundPassage(p, ref_of(p.source)) for p in found[:top_k]),
                        hits=tuple(SourceHits(ref_of(name), name, hits) for name, hits in sorted(counted.items(), key=lambda i: (-i[1], i[0]))))

    async def catalog(self, *, scope: TenantScope, offset: int):
        from agentogami.capabilities.retrieval.structure import Card, Catalog, ref_of
        self._record("catalog", scope, str(offset))
        own = self._own(scope)
        cards = tuple(Card(ref_of(name), name, "document", len(passages), passages[0].id, f"{name} (chunk 1 of {len(passages)})")
                      for name, passages in sorted(own.items()))
        return Catalog(cards=cards[offset:offset + 40], total=len(cards), offset=offset)

    async def outline(self, source: str, *, scope: TenantScope, kind: str, depth: int, offset: int):
        from agentogami.capabilities.retrieval.structure import Outline, ref_of
        self._record("outline", scope, source)
        own, ids, refusal = self._resolve(scope, [source])
        if refusal is not None:
            return Outline(refusal=refusal)
        return Outline(ref=ref_of(ids[0]), name=ids[0], kind=kind, structured=False, offset=offset,
                       first_chunk_id=own[ids[0]][0].id, first_chunk_label=ids[0] + " (chunk 1 of 1)")

    async def mentions(self, phrase: str, *, scope: TenantScope, sources, offset: int, limit: int):
        from agentogami.capabilities.knowledge.lexical import fold_literal
        from agentogami.capabilities.retrieval.structure import Mention, Mentions, SourceMentions, ref_of
        self._record("mentions", scope, phrase)
        own, ids, refusal = self._resolve(scope, [] if sources is None else sources)
        if refusal is not None:
            return Mentions(offset=offset, refusal=refusal)
        needle = fold_literal(phrase.strip())
        counts, places = [], []
        for name, passages in sorted(own.items()):
            if sources is not None and name not in ids:
                continue
            count = 0
            for passage in passages:
                found = fold_literal(passage.text).count(needle) if len(needle) >= 2 else 0
                count += found
                places += [Mention(passage.id, f"{name} (chunk 1 of 1)", ref_of(name), name, None, None, passage.text[:200])] * min(found, 1)
            counts.append(SourceMentions(ref_of(name), name, count))
        return Mentions(counts=tuple(counts), locations=tuple(places[offset:offset + limit]), total=sum(c.count for c in counts),
                        offset=offset)

    # R6: the reading methods. The fake has no spans, so a readable source reads as "added before structure reading" and a foreign or
    # absent one as unknown; read_around finds only the caller's own passages (a foreign id is not found, like `fetch`).

    async def read_section(self, source: str, section: str, *, scope: TenantScope):
        from agentogami.capabilities.retrieval.structure import SectionRead, ref_of
        self._record("read_section", scope, source)
        own, ids, refusal = self._resolve(scope, [source])
        return SectionRead(refusal=refusal) if refusal is not None else SectionRead(ref=ref_of(ids[0]), name=ids[0], structured=False)

    async def read_pages(self, source: str, first: int, last: int, *, scope: TenantScope):
        from agentogami.capabilities.retrieval.structure import PagesRead, ref_of
        self._record("read_pages", scope, source)
        own, ids, refusal = self._resolve(scope, [source])
        return PagesRead(refusal=refusal) if refusal is not None else PagesRead(ref=ref_of(ids[0]), name=ids[0], structured=False)

    async def read_around(self, passage_id: str, *, scope: TenantScope, before: int, after: int):
        from agentogami.capabilities.retrieval.structure import AroundRead, ref_of
        self._record("read_around", scope, passage_id)
        passage = self._docs.get((scope.client_id, scope.tenant_id, passage_id))
        if passage is None or passage.tenant_id != scope.tenant_id or passage.id != passage_id:
            return AroundRead()
        return AroundRead(found=True, ref=ref_of(passage.source), name=passage.source, structured=False)
