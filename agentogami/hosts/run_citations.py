"""P39 / rung 2, the sources an answer was taken from, as a person who asked it may see them.

The runtime writes one `citation.emitted` event for each passage or page a knowledge tool or a web tool returned
(kernel/dispatch/citations.py; payload `{tool, source, source_id, tool_call_id}`), but no delivery surface gave them back.
`run_citations` reads them for one run and answers `[{"title", "url"}]`, in the order they were first cited:

- **A source, once.** The knowledge tools cite a chunk (`source_id` is the chunk's id and `source` is
  `"<page URL or document name> (chunk 2 of 3)"`, capabilities/knowledge/store.py:PgvectorRetriever._passage), so two chunks
  of one page are two events. The chunk range is taken off (`cited_name`, the split of openclaw
  `extensions/memory-core/src/tools.citations.ts:formatCitation` L32) and the place is shown once.
- **A page has a link, a document has a name.** `url` is the place when it is an `http(s)` address without spaces, else
  `null` (a document's file name, or anything a link must never be made of). `title` is the place as written: the page's
  title is in the chunk text only, not in an event, so it is not read here.
- **Only what the answer was taken from.** `list_knowledge` and `get_outline` cite their first chunk so the judge sees what the model
  saw (hosts/quality_judge.py), but a library map is not a source of an answer: `STRUCTURE_TOOLS` are left out here (in SQL, so
  they do not use the read window either), and `find_mentions` cites one chunk per document (review of R5).
- **No passage text** (it can be long, and the widget is public), and at most `MAX_CITATIONS` sources.
- **The reader is the run's.** The run is read through `Runtime.result(run_id, principal)` first, the one check every run
  route uses (another subject's run is a 404, the same as a missing one), then its events under the principal's scope.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select

from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["MAX_CITATIONS", "STRUCTURE_TOOLS", "Citation", "cited_payloads", "citations_of", "not_structure", "run_citations"]

MAX_CITATIONS = 8
_READ = 200           # events read for one run: far more than 8 distinct sources, bounded however many a long run cites
_TITLE = 200
_URL = 2048
# The tools whose citations are the judge's, not a person's: they list the library and its outlines (retrieval/tools.py).
STRUCTURE_TOOLS = ("list_knowledge", "get_outline")


class Citation(BaseModel):
    """One source of an answer: where a person can read it (`url`, or `null` for a document) and what to call it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    url: str | None


def _citation(source: object) -> Citation | None:
    if not isinstance(source, str):
        return None
    from agentogami.capabilities.knowledge.store import cited_name   # here: a host whose agents have no knowledge never loads it
    place = " ".join(cited_name(source).replace("\0", "").split())
    if not place:
        return None
    is_page = place.lower().startswith(("http://", "https://")) and " " not in place and len(place) <= _URL
    return Citation(title=place[:_TITLE], url=place if is_page else None)


def not_structure(events):
    """The SQL condition that leaves out the citations of `STRUCTURE_TOOLS` (a payload without a tool name stays in)."""
    return func.coalesce(events.c.payload["tool"].astext, "").not_in(STRUCTURE_TOOLS)


def citations_of(payloads: list[object]) -> list[Citation]:
    """The distinct sources of `citation.emitted` payloads, in the order first cited, at most `MAX_CITATIONS`. A payload of a
    structure tool (`STRUCTURE_TOOLS`) is not a source of the answer and is skipped."""
    found: dict[str, Citation] = {}
    for payload in payloads:
        if isinstance(payload, dict) and payload.get("tool") in STRUCTURE_TOOLS:
            continue
        citation = _citation(payload.get("source") if isinstance(payload, dict) else None)
        if citation is not None and (citation.url or citation.title) not in found:
            found[citation.url or citation.title] = citation
            if len(found) == MAX_CITATIONS:
                break
    return list(found.values())


async def run_citations(kernel, principal, run_id: str) -> list[Citation]:
    """The sources of `run_id` for `principal`: `NotFound` (404) for a run it may not read, as for every run route."""
    await kernel.runtime.result(run_id, principal)
    async with kernel.host.units(scope_of(principal)) as uow:
        payloads = await cited_payloads(uow, run_id)
    return citations_of(payloads)


async def cited_payloads(uow, run_id: str) -> list[object]:
    """The `citation.emitted` payloads of `run_id` under the unit's scope, in event order, at most `_READ`, without the structure
    tools' (`not_structure`). The caller has proved it may read the run (a trial's own host reads its trial run)."""
    events = tables.outbox_events
    return list((await uow.session.execute(select(events.c.payload).where(
        *in_scope(events, uow.scope), events.c.run_id == run_id, events.c.type == "citation.emitted",
        not_structure(events)).order_by(events.c.seq).limit(_READ))).scalars().all())
