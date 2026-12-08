"""05.38 the page-choice card's (05.59) and the ingest cards' host side (design 8.1/10.2).

Two owner-only reads for the Design chat: the pages of a site the client names (the sitemap proposal, with a cost estimate
the client sees before ticking) and the engine's record of every reading so far. Neither starts a reading: the client's
tick list is posted to `/api/knowledge/selections/*` for the designer's next run, and the designer reads it only through
the platform's `get_page_selection` tool and the ingest tools, which accept nothing else (04.85). Everything returned is
engine data or an untrusted list of URLs; no page text is returned.
"""
import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.exceptions import HTTPException

from agentogami.adapters.http.web import WebRequestRefused
from agentogami.capabilities.knowledge.store import KnowledgeStore
from agentogami.contracts import Principal, PrincipalKind, TenantScope
from agentogami.hosts.brain_page_choice import PageChoice, PlanUnreadable, latest_page_choice
from agentogami.hosts.knowledge_routes import job_view
from agentogami.hosts.knowledge_text import MAX_SECTIONS_PAGE, SECTIONS_PAGE, correctable, ocr_pages, source_sections
from agentogami.hosts.product_routes import ProductBody, read_body
from agentogami.kernel.policy import scope_of
from agentogami.hosts.agent_copy_origins import knowledge_origins
from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs

logger = logging.getLogger(__name__)

DEFAULT_INDEX = 'client-knowledge-m3'   # The packaged brain's bge-m3 index (brain.kernel.BRAIN_KNOWLEDGE_INDEX)
LEGACY_INDEX = 'client-knowledge'       # The index every workspace read into before the switch (text-embedding-3-small)


def knowledge_index(kernel):
    """The index this deployment's agent reads: its own `retrieval` index, else the packaged brain's."""
    retrieval = kernel.spec.capabilities.get('retrieval')
    return retrieval['index'] if isinstance(retrieval, dict) and isinstance(retrieval.get('index'), str) else DEFAULT_INDEX


def knowledge_indexes(kernel):
    """review: every index a workspace's sources may be in: the one this deployment reads new documents into, then the
    legacy one. The client must still see, and be able to remove, what it read before the switch."""
    current = knowledge_index(kernel)
    return (current,) if current == LEGACY_INDEX else (current, LEGACY_INDEX)


class _View(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class Estimate(_View):
    tokens: int
    amount: int
    currency: str
    estimated: bool


class PlanPage(_View):
    url: str
    noise: list[str]
    suggested: bool
    estimate: Estimate


class PagePlan(_View):
    """The page proposal as the picker shows it: URLs, fixed noise labels and an estimate. Never page text. `source` says where
    the list came from: the site's sitemap, or (a sitemap on another site, missing, broken or empty: G6) its own links, and `note`
    says so in plain words (empty when the sitemap was used)."""
    pages: list[PlanPage]
    truncated: bool
    estimate: Estimate
    source: Literal['sitemap', 'links']
    note: str


class IngestJob(_View):
    """One reading, from the engine's ingest result (no private authority snapshot)."""
    job_id: str
    index_name: str
    run_id: str
    state: Literal['selected', 'running', 'complete', 'partial', 'failed', 'unresolved']
    pages_read: int
    pages_skipped: list[dict[str, Any]]
    chunks: int
    tokens: int
    cost: dict[str, Any]


class SummaryView(_View):
    """Issue #80, AR.7: one source's AI summary as Studio shows it. `text` is MODEL-WRITTEN AND UNTRUSTED (screened by the host, shown
    as plain text and labelled "Written by AI"); `writing` (a call started a short while ago: Studio keeps looking), `failed` and `unfinished` carry no text (a fixed sentence says no summary was made)."""
    state: Literal['done', 'writing', 'failed', 'unfinished']
    text: str | None = None


class KnowledgeSource(_View):
    """P70: one file or page the agent has read, by the name the client sees: what the client may replace or remove. The ids are
    the store's own; no page text, hash or chunk is returned. The one text it may carry is a finished AI summary of an uploaded
    document: screened, and labelled untrusted (`summary`)."""
    source_id: str
    kind: Literal['page', 'document']
    source: str
    index: str   # review: which index holds it (the current one, or the legacy `client-knowledge`); removals name it
    # Issue #80, AR.7: the AI summary: {"state": "done", "text": ...} (MODEL-WRITTEN, UNTRUSTED: Studio shows it labelled "Written
    # by AI" as plain text), {"state": "failed" | "unfinished"}, or None (no call was made: an older source, or none for this plan).
    summary: SummaryView | None = None
    # (3), from the engine's records only: `ready` False for a source the ingest read and found no text in (a scan, waiting for
    # OCR or past it); `ocr` the state of its OCR job while that is not done: waiting (queued or running), off (this deployment runs no
    # OCR) or failed (it ran and could not read the pages). Studio says both in plain words.
    ready: bool = True
    ocr: Literal['waiting', 'off', 'failed'] | None = None
    # When the client last corrected this source's text in Studio (the host-issued correction selection's time, ISO 8601), while
    # that correction is still what the source holds; None when it was never corrected or a file uploaded since took its place.
    corrected_at: str | None = None


class TextSection(_View):
    """One section of what the agent reads: the heading path at the top of its passages and its text (DOCUMENT TEXT: Studio shows it
    as plain text, never as markup). `ocr_quality`: the lowest word-check score of its pages that OCR read (0 to 1), None when none was."""
    heading: str
    text: str
    page_from: int | None = None
    page_to: int | None = None
    ocr_quality: float | None = None


class SourceText(_View):
    """The text the agent reads of one source, a page of its sections in reading order (`total` of them). The state as in
    the list (`ready`, `ocr`), the converter's note on pages it could not read (`coverage_note`), and whether the client may correct it."""
    source_id: str
    kind: Literal['page', 'document']
    source: str
    index: str
    ready: bool
    ocr: Literal['waiting', 'off', 'failed'] | None = None
    coverage_note: str | None = None
    correctable: bool
    corrected_at: str | None = None
    total: int
    offset: int
    sections: list[TextSection]


def ocr_view(job):
    """The OCR state Studio shows for a source's job `(state, reason)`, or None (no job, or done)."""
    if job is None or job[0] == 'done':
        return None
    if job[0] in ('failed', 'skipped'):
        return 'failed'
    return 'off' if job[1] == 'ocr-off' else 'waiting'


class SummaryOffer(_View):
    """Issue #80, `rag-spec-pay`: what the documents card says BEFORE a file is chosen. `available`: a new document gets an AI summary
    on this account (the deployment has a row for its plan and the switch is on). `credits`: the estimate of one full-size summary, or None
    when this account is not charged (`charged` False) or the host cannot price it (`charged` True)."""
    available: bool
    credits: int | None
    charged: bool = True   # False: this account is not charged for credits (no price to show); True with no `credits`: charged, price unknown


class KnowledgeState(_View):
    workspace_id: str
    index: str
    available: bool
    jobs: list[IngestJob]
    sources: list[KnowledgeSource]
    summary_offer: SummaryOffer | None = None


class PagesBody(ProductBody):
    url: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=2048)]


async def ingest_jobs(kernel, actor, wid, index, rows=None):
    """The owner's readings of this workspace on this index (a name, or a tuple of them), newest first (the 05.26 rule: only the
    workspace's own runs). `rows`: those already read by `own_jobs`."""
    rows = await own_jobs(kernel, actor, wid, index) if rows is None else rows
    return [{**job_view(row), 'run_id': row['run_id']} for row in rows]


def corrections(jobs):
    """{(index, source id): the time of its correction} from the owner's readings (newest first, `blueprint_jobs` rows). A document
    source is written again only by a selection that `replaces` it, so the newest such reading that wrote chunks says what it holds now:
    a correction the client typed (its host-issued `corrected` time) or a file (no mark). Machine truth from the host's own records."""
    found = {}
    for row in jobs:
        choice = row.get('selection') or {}
        key = (row.get('index_name'), choice.get('replaces'))
        if (not isinstance(key[1], str) or key in found or choice.get('kind') != 'document'
                or row.get('state') not in ('complete', 'partial') or not row.get('chunks')):
            continue
        corrected = choice.get('corrected')
        found[key] = corrected.get('at') if isinstance(corrected, dict) and isinstance(corrected.get('at'), str) else None
    return found


async def own_jobs(kernel, actor, wid, index):
    """The owner's raw reading rows of this workspace on these indexes, newest first (the 05.26 rule: only the workspace's own runs)."""
    async with kernel.host.units(scope_of(actor)) as uow:
        # A copied workspace's ingest jobs name the copy's job run (agent_copy_origins), found by the same exact rule.
        run_ids = await knowledge_origins(uow.session, actor.client_id, actor.tenant_id, actor.subject_id, wid,
                                          tuple(run.run_id for run, _ in await associated_workspace_runs(uow, actor, wid)))
    return await KnowledgeStore(kernel.host.engine).blueprint_jobs(
        scope=TenantScope(client_id=actor.client_id, tenant_id=actor.tenant_id), owner_subject_id=actor.subject_id,
        run_ids=run_ids, index_names=(index,) if isinstance(index, str) else tuple(index))


async def own_sources(kernel, actor, wid, index, corrected=None):
    """The sources of this workspace on this index (the caller's own: the store reads only its tenant and workspace)."""
    from agentogami.hosts.knowledge_summary import view_of
    store, scope = KnowledgeStore(kernel.host.engine), TenantScope(client_id=actor.client_id, tenant_id=actor.tenant_id)
    rows = await store.own_sources(index, scope=scope, workspace_id=wid)
    summaries = await store.source_summaries(index, scope=scope, workspace_id=wid)
    jobs = await store.ocr_states(index, scope=scope, workspace_id=wid)
    return [{**{name: row[name] for name in ('source_id', 'kind', 'source')}, 'index': index,
             'summary': view_of(summaries.get(row['source_id'])), 'ready': row['status'] == 'ready',
             'ocr': ocr_view(jobs.get(row['source_id'])),
             'corrected_at': (corrected or {}).get((index, row['source_id']))} for row in rows]


async def summary_offer(kernel, actor):
    """Issue #80: the estimate the documents card shows before a file is chosen, or None (summaries off, or a read that failed: no sentence)."""
    port = getattr(kernel.knowledge, 'summary', None)
    if port is None or not port.enabled:
        return None    # summaries are off on this deployment (the default): the card says nothing about them, and shows no price
    try:
        return await port.preview(actor.tenant_id)
    except Exception:  # noqa: BLE001 - only a sentence of the card depends on it
        return None


def knowledge_cards_router(kernel, products, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{ws_id}/designer', tags=['designer'])

    async def human(principal, ws_id):
        await asyncio.to_thread(products.owned, principal, ws_id)
        current = await authenticator.current(principal.client_id, principal.tenant_id, principal.subject_id)
        if principal.kind is not PrincipalKind.USER or current is None or current.principal != principal:
            raise HTTPException(403, 'Reading your knowledge requires the current workspace owner.')

    @router.get('/knowledge', response_model=KnowledgeState)
    async def knowledge(ws_id: str, principal: actor):
        await human(principal, ws_id)
        index = knowledge_index(kernel)
        service = kernel.knowledge
        indexes = knowledge_indexes(kernel)   # review: the legacy index's readings and sources too, each labelled
        rows = [] if service is None else await own_jobs(kernel, principal, ws_id, indexes)
        jobs = await ingest_jobs(kernel, principal, ws_id, indexes, rows)
        corrected = corrections(rows)
        sources = [] if service is None else [row for name in indexes
                                              for row in await own_sources(kernel, principal, ws_id, name, corrected)]
        offer = None if service is None else await summary_offer(kernel, principal)
        return {'workspace_id': ws_id, 'index': index, 'available': service is not None, 'jobs': jobs, 'sources': sources,
                'summary_offer': offer}

    @router.get('/knowledge/sources/{source_id}/text', response_model=SourceText)
    async def source_text(ws_id: str, source_id: str, principal: actor, index: str | None = None, offset: str = '0',
                          limit: str = str(SECTIONS_PAGE)):
        """What the agent reads of one of this workspace's sources, a page of its sections. Owner-only, as the list; a source of
        another workspace or tenant, or an index this deployment does not read, is not found, and the refusal is logged (no ids).
        `index` defaults to the one Studio lists. The parameters are text and are checked only AFTER the ownership check, so a caller who
        does not own the workspace gets the unknown-workspace answer whatever it sent (test_workspace_tenancy_sweep)."""
        await human(principal, ws_id)
        try:
            offset, limit = int(offset), int(limit)
        except ValueError:
            raise HTTPException(422, 'offset and limit are whole numbers') from None
        if offset < 0 or not 1 <= limit <= MAX_SECTIONS_PAGE:
            raise HTTPException(422, f'offset is 0 or more and limit is 1 to {MAX_SECTIONS_PAGE}')
        index = knowledge_index(kernel) if index is None else index
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        found = None
        if kernel.knowledge is not None and index in knowledge_indexes(kernel):
            found = await KnowledgeStore(kernel.host.engine).source_text(index, source_id, scope=scope, workspace_id=ws_id)
        if found is None:
            logger.warning('knowledge source text refused')
            raise HTTPException(404, 'Knowledge source is unavailable')
        sections, quality = source_sections(found['chunks'], found['anatomy']), ocr_pages(found['ocr'])
        def scored(section):
            pages = [] if section['page_from'] is None else [quality[page] for page in range(section['page_from'], section['page_to'] + 1)
                                                             if quality.get(page) is not None]
            return {**section, 'ocr_quality': min(pages) if pages else None}
        anatomy = found['anatomy'] if isinstance(found['anatomy'], dict) else {}
        corrected = corrections(await own_jobs(kernel, principal, ws_id, index)).get((index, source_id))
        job = found['ocr']
        return {'source_id': source_id, 'kind': found['kind'], 'source': found['source'], 'index': index,
                'ready': found['status'] == 'ready', 'ocr': ocr_view(None if job is None else (job['state'], job['reason'])),
                'coverage_note': anatomy.get('coverage_note') if isinstance(anatomy.get('coverage_note'), str) else None,
                'correctable': correctable(found['kind'], found['source']), 'corrected_at': corrected,
                'total': len(sections), 'offset': offset, 'sections': [scored(item) for item in sections[offset:offset + limit]]}

    @router.get('/page-choice', response_model=PageChoice | None)
    async def page_choice(ws_id: str, principal: actor):
        """05.59: the card for the brain's latest site map (owner-only; the plan its own propose_pages call produced), or null when the
        brain has mapped none: an ordinary answer on every designer page, not a 404 in the browser's console (DevOps report, 2026-11-06)."""
        await human(principal, ws_id)
        try:
            choice = None if kernel.knowledge is None else await latest_page_choice(kernel, principal, ws_id, knowledge_index(kernel))
        except PlanUnreadable:
            # The brain mapped a site and told the client about the card: Studio says this one with a Retry (never a missing card).
            raise HTTPException(503, 'The site map is saved but could not be read just now. Nothing has been read; try again.') from None
        return choice

    async def body(request: Request, ws_id: str, principal: actor):
        await human(principal, ws_id)
        return await read_body(request, PagesBody)

    @router.post('/pages/propose', response_model=PagePlan)
    async def propose(ws_id: str, principal: actor, value: Annotated[PagesBody, Depends(body)]):
        """Studio no longer calls this (the page-choice card reads the brain's own plan, `/page-choice`). It stays for the live driver
        (`live_driver.py:page_picker`), which maps a site over HTTP and issues its selection itself, and for its tests (D17, G6)."""
        host = getattr(kernel, '_knowledge', None)
        discovery = None if host is None else host.discovery
        if discovery is None:
            raise HTTPException(404, 'Reading websites is not available here.')
        try:
            plan = await discovery.propose_pages(value.url, suggested=())
        except (WebRequestRefused, ValueError):
            raise HTTPException(422, 'That address cannot be read.') from None
        except Exception:
            raise HTTPException(502, 'That address could not be reached.') from None
        # The URL list, the fixed noise labels, the estimate and where the list came from: no tree and no page text.
        return {'pages': plan['pages'], 'truncated': plan['truncated'], 'estimate': plan['estimate'],
                'source': plan['source'], 'note': plan['note']}

    return router
