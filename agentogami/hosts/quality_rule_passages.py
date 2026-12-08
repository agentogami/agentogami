"""The passages of the client's own documents a self-test judge is shown for an answer, whether or not the agent searched.

uc22 on brain-vision-5: the judge failed TRUE rules (the sending window of campaign-rules.md) because the agent had them from its
instructions, which the brain wrote from those documents, and did not search, so nothing was cited. The judge now also reads the
documents' own passages for the answer, so a rule they support is given and one they contradict still fails.

What is read, and why it may go to the judge: only the sources the case's test world pins (`knowledge_refs`, published under the
build approval or the client's card), only while their stored content is still the pinned content (`content_sha256`), only in the
world's own workspace (`Readable`), with the keyword channel alone (BM25 over the stored terms: no embedding request, no spend), for
the case's question and the agent's answer. These are the client's documents the agent itself reads in that world; their passages
already reach the judge as cited passages whenever the agent searches. No recorded real data (SQL rows, shop reads, feedback)
is in them. Bounded: at most RULE_PASSAGES passages and RULE_PASSAGE_TOKENS estimated tokens in all, whole passages only.
"""
from __future__ import annotations

from agentogami.capabilities.knowledge.store import KEYWORD_BM25, KnowledgeStore, PgvectorRetriever, Readable, cited_name
from agentogami.capabilities.quality.grading import DocumentPassage
from agentogami.kernel.events.estimate import estimate_tokens_rough

# docs/REFERENCE-PARAMETERS.md "Self-test judge: the client's document passages".
RULE_PASSAGES = 8            # as many as search_knowledge v2 returns by default (`retrieval.tools.SEARCH_TOP_K`)
RULE_PASSAGE_TOKENS = 1_500  # the library card's bound: a judge request grows by at most about this much


async def rule_passages(engine, *, scope, workspace_id, refs, texts, exclude=frozenset()) -> tuple[DocumentPassage, ...]:
    """The best keyword-matching passages of the pinned sources `refs` for `texts` (the question and the answer), best first,
    within the bounds; () when nothing is pinned, nothing matches or a pinned document changed. `exclude`: passage texts the
    judge already sees (the run's cited passages)."""
    query = ' '.join(text for text in texts if isinstance(text, str) and text.strip())
    if not refs or not query or not workspace_id:
        return ()
    store = KnowledgeStore(engine)
    by_index = {}
    for ref in refs:
        by_index.setdefault(ref['index_name'], []).append(ref)
    scored = []
    for index, pinned in sorted(by_index.items()):
        same = []
        for ref in pinned:   # a document changed since the world pinned it is not the text the agent read: never shown
            if await store.source_hash(index, ref['source_id'], scope=scope) == ref['content_sha256']:
                same.append(ref['source_id'])
        same = tuple(same)
        if not same:
            continue
        retriever = PgvectorRetriever(store, index=index, embedder=None, readable=Readable(workspace_id, same),
                                      keyword=KEYWORD_BM25)
        for chunk_id, score in await retriever.keyword_hits(query, scope=scope, limit=RULE_PASSAGES * 2):
            passage = await retriever.fetch(chunk_id, scope=scope)
            if passage is not None and passage.text not in exclude:
                scored.append((-float(score), index, chunk_id, passage))
    found, used = [], 0
    for _, _, _, passage in sorted(scored, key=lambda item: item[:3]):
        size = estimate_tokens_rough(passage.text)
        if len(found) == RULE_PASSAGES:
            break
        if used + size > RULE_PASSAGE_TOKENS or passage.text in {item.text for item in found}:
            continue
        found.append(DocumentPassage(source_id=cited_name(passage.source)[:128] or 'document', text=passage.text[:16384]))
        used += size
    return tuple(found)
