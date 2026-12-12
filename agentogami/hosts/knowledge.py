"""04.85 authenticated selection and ingestion orchestration (D147, design8.1/10.2).

The host is the only issuer of persisted client selections. The dispatched tool
consumes one exact selection. A claimed or uncertain job is never restarted;
results and gateway attempts are the evidence for partial work and cost.
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import PurePath
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import NoResultFound
from agentogami.adapters.renderer_policy import RenderOutcomeUnknown, RenderCancelledUnknown

from agentogami.capabilities.knowledge.ingest import (MAX_INTERNAL_COLUMNS, MAX_SELECTED, InternalColumnsRefused,
    SelectedPages, canonical_url, chunk_csv, chunk_document, chunk_page, drop_internal_columns, extract_document, fold_column_name,
    _RendererFactory, no_real_text, skip_reason, structured_document)
from agentogami.capabilities.knowledge import adapter as knowledge_tools
from agentogami.capabilities.knowledge.adapter import INGEST_TIMEOUT_S
from agentogami.capabilities.knowledge.lexical import lexical_literals
from agentogami.capabilities.knowledge.ocr_gate import gate_pages
from agentogami.capabilities.knowledge.outline import ingest_outline
from agentogami.capabilities.knowledge.text_normal import HEADED_TEXT_FORM, KNOWLEDGE_TEXT_FORM, STRUCTURED_TEXT_FORM, chunk_id
from agentogami.capabilities.knowledge.store import SOURCE_NO_TEXT, SOURCE_READY, KnowledgeChunk, selected_source_id
from agentogami.contracts import (BlobRef, GovernanceBypass, GuardViolation, KernelStop, LimitReached, LimitReason,
    NotFound, PrincipalKind, RunFence, RunStatus, StaleGeneration, StateUnavailable, TenantScope)
from agentogami.kernel.dispatch.read_artifact import resolve_artifact
from agentogami.kernel.dispatch.attachments import attachment_source, stored_text
from agentogami.kernel.dispatch.attachment_conversion import MAX_INPUT_BYTES, AttachmentConversionError, knowledge_pages
from agentogami.kernel.gateway.embeddings import _collect_embedding_attempts
from agentogami.kernel.gateway.guard import embedding_run
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.workspace_publication import read_origin
from agentogami.kernel.state.repositories import ArtifactRepository, in_scope
from agentogami.kernel.state.tables import outbox_events, reservations


logger = logging.getLogger(__name__)
# What the designer is told when the person's removal also left the draft (hosts/knowledge_removal.py): a fact, with the draft's hash
REMOVED_FROM_DRAFT = ("The draft no longer reads this document: the platform took it out on the client's removal, so no batch is "
                      "needed for that. build_hash is the draft's hash now.")


def _summary():
    from agentogami.hosts import knowledge_summary
    return knowledge_summary


def failure_state(error):
    """I7: uncertainty about a COMMIT never proves the source write failed."""
    return "unresolved" if (isinstance(error, StateUnavailable) and error.commit_unknown
        or isinstance(error, (RenderOutcomeUnknown, RenderCancelledUnknown))) else "failed"


@dataclasses.dataclass(frozen=True)
class StructureInput:
    """What the structure step (R3, R4) reads of one document: its pages, as R2 found them, or the whole text as the one page of a
    format that has none. `kind` is the format ('pdf', 'docx', 'md', 'txt'); `coverage_note` is the converter's scan warning."""
    kind: str
    pages: tuple[str, ...]
    bookmarks: tuple = ()
    headings: tuple = ()
    nul_share: float = 0.0
    coverage_note: str = ""
    blob: BlobRef | None = None     # The original file (a PDF's), which an OCR job reads again


def _structure_input(name, text, found, blob=None):
    """R4 (STUDY-2026-11 4.5, 11): the structure step's input for one uploaded document, or None when it keeps `chunk_document`.

    A PDF takes the pages R2 read and checked against `text`; none agreeing means none (no structure). A DOCX takes its text as the one
    page and R2's headings. Markdown and plain text are one page. A CSV (its internal columns were cut out of `text`, P69) and a web
    page (the caller never asks) are chunked as before. The converter's coverage warning is not part of the pages: it is carried
    separately (`StructureInput.coverage_note`) and shown on the first chunk's header, DECISION for R4 (kernel/dispatch/
    attachment_conversion.py:KnowledgePages)."""
    suffix = PurePath(name).suffix.lower().lstrip(".")
    if suffix == "pdf":
        if found is None or found.format != "pdf":
            return None
        return StructureInput("pdf", tuple(found.pages), tuple(found.bookmarks), nul_share=found.nul_share,
                              coverage_note=found.lead.strip(), blob=blob)
    if suffix == "docx":
        return None if found is None else StructureInput("docx", (text,), headings=tuple(found.headings))
    if suffix in ("md", "txt"):
        return StructureInput(suffix, (text,))
    return None


@dataclasses.dataclass(frozen=True)
class Layout:
    """What a web page or a CSV is cut by. `kind` 'page' (cut at `heading_lines`, `SelectedPages.read`'s) or 'csv' (cut at its
    records). A source without one (a document, or a page or CSV that cannot be cut this way) is chunked by `chunk_document`, form 1."""
    kind: str
    heading_lines: tuple = ()


def _layout(name):
    """The layout of an uploaded document: a CSV's records, or None."""
    return Layout("csv") if PurePath(name).suffix.lower() == ".csv" else None


@dataclasses.dataclass(frozen=True)
class ChunkPlan:
    """How one document is chunked: the chunk texts, their keyword literals (R1), and for a source cut by section (R4) the text form
    its chunk ids carry, each chunk's place and the document's anatomy. `form` is `KNOWLEDGE_TEXT_FORM` for every other source."""
    texts: list
    lexicals: list
    form: int = KNOWLEDGE_TEXT_FORM
    places: tuple | None = None       # (section_id, start_char, end_char, page_from, page_to) per chunk
    anatomy: dict | None = None
    ocr_pages: tuple = ()             # The OCR gate's pages of a PDF (ocr_gate.GatedPage), worst first


def _chunk_and_analyse(title, text, structure=None, layout=None):
    """The chunk plan of a document, with each chunk's keyword terms (R1): one thread step.

    With a `structure` input the document is cut by section (R4, `ingest.structured_document`); if that cannot be done soundly
    (no structure, an anatomy that failed, an invariant that does not hold) it is chunked exactly as before, `chunk_document`, and the
    source keeps `KNOWLEDGE_TEXT_FORM` and its chunk ids. Nothing of the document is logged.

    A PDF's pages (R2's, as read) also go through the OCR gate here (pure, milliseconds), so `_publish` can record the
    document's OCR job in the transaction that writes its chunks. Only a PDF whose original file is known is gated."""
    gated = ()
    if structure is not None and structure.kind == "pdf" and structure.blob is not None:
        gated = tuple(gate_pages(structure.pages))
    if structure is not None:
        made = structured_document(title, structure.pages, kind=structure.kind, bookmarks=structure.bookmarks,
                                   headings=structure.headings, nul_share=structure.nul_share,
                                   coverage_note=structure.coverage_note)
        if made is not None:
            texts = [chunk.text for chunk in made.chunks]
            return ChunkPlan(texts, lexical_literals(texts), STRUCTURED_TEXT_FORM,
                             tuple((c.section_id, c.start_char, c.end_char, c.page_from, c.page_to) for c in made.chunks),
                             made.anatomy, gated)
    if layout is not None:
        # A page's heading path or a CSV's column names on every chunk (form 3); None keeps chunk_document and form 1
        texts = chunk_page(title, text, layout.heading_lines) if layout.kind == "page" else chunk_csv(title, text)
        if texts is not None:
            return ChunkPlan(texts, lexical_literals(texts), HEADED_TEXT_FORM)
    texts = chunk_document(title, text)
    return ChunkPlan(texts, lexical_literals(texts), ocr_pages=gated)


def _agreeing(found, text):
    """`found` when its pages (PDF) or headings (DOCX) agree with `text`, else None. One thread step: it walks the whole text."""
    if found.format == "pdf":
        if found.text.replace("\0", " ") != text:
            return None
        # R3's `signals.nul_share` is measured here, on the pages as read: after this replacement none of them holds a U+0000.
        total = sum(map(len, found.pages)) or 1
        nul_share = sum(page.count("\0") for page in found.pages) / total
        return dataclasses.replace(found, pages=tuple(page.replace("\0", " ") for page in found.pages), nul_share=nul_share)
    squashed, position = " ".join(text.split()), 0
    for _level, heading in found.headings:
        position = squashed.find(heading, position)
        if position < 0:
            return None
        position += len(heading)
    return found


async def _document_pages(raw, name, text):
    """R2 (study 4.1): the document's pages, PDF bookmarks or DOCX headings from a second reading of its bytes, kept
    only when they AGREE with `text`, the text this ingest hashes and chunks. Returns None, never an error, when they do not, when
    the format has no pages, or when the reader refuses, times out or fails in any way: the ingest then goes on exactly as it did
    before R2. Nothing of the document is recorded here, so no error can carry any of it. Cancellation still propagates.

    PDF: the reader's pages joined as the converter joins them (note and all), after the ingest's own U+0000 step
    (`extract_document` replaces it by a space on the whole text, so each page does too, after the strip), must equal `text`.
    DOCX: the heading list is all that is read, so each heading must occur in the text, in order, whitespace collapsed.
    The reader never changes `text`."""
    try:
        found = await knowledge_pages(raw, name)
        return None if found is None else await asyncio.to_thread(_agreeing, found, text)
    except Exception:
        return None


class PageRefused(GuardViolation):
    """P64: a refusal that is about ONE page (its embedding came back with the wrong number of vectors), not about the run, the
    owner, the policy or the index. The job skips that page by name and goes on. Every other GuardViolation here (the run, its
    owner, scope, policy or workspace changed; the index model changed; the selection is malformed) is about the whole job and
    still stops it, because the next page would meet the same refusal after its paid embedding."""


@dataclasses.dataclass(frozen=True)
class PendingSummary:
    """One document published and waiting for its summary call (Issue #80, AR.7): the bounded sample (small: at most 12,000
    tokens), never the document, so a job of many large documents keeps only the samples."""
    source_id: str
    content_sha256: str
    title: str
    sample: str
    row: object
    workspace_id: str | None


class KnowledgeIngestion:
    def __init__(self, store, *, units, fetcher, fence, authority, currency, artifacts=None, registry=None,
                 new_index: tuple[str, int] | None = None, _renderer_factory: _RendererFactory | None = None,
                 ocr_enabled: bool = False, page_scraper=None):
        self.store, self.units, self.fetcher = store, units, fetcher
        # 05.38: (model id, dimensions) the first selection of an unknown index creates it with; None keeps the
        # index an operator step (the selection of a missing index is then refused).
        self.new_index = new_index
        # Models & Providers: async (tenant id) -> (model id, dimensions) of the tenant's saved embedding default, or None. Set
        # by the host after the kernel's model choices exist; it decides only what a NEW index of that tenant is made with (an
        # existing index stays bound to its model; changing it is a re-index). None: `new_index` for every tenant.
        self.new_index_for = None
        self.fence, self.authority, self.currency = fence, authority, currency
        self.artifacts, self.registry = artifacts, registry
        self._renderer_factory = _renderer_factory
        # Whether this deployment runs the OCR service (AGENTOGAMI_OCR_URL, hosts/knowledge_ocr.py). Off, a PDF's job is still
        # recorded, pending with the reason `ocr-off`, so it runs once the service is configured.
        self.ocr_enabled = ocr_enabled
        # The page-rendering service (hosts/knowledge_wiring.WaterCrawlPages) for a chosen page built by JavaScript, or None
        self.page_scraper = page_scraper
        # Issue #80, AR.7: the AI summary of each uploaded document (hosts/knowledge_summary.SummaryPort), set by the host after
        # the kernel and billing exist (like `registry`); None gives no summary at all and changes nothing else.
        self.summary = None
        self._clock = time.monotonic   # the summary phase's clock (a test's fake clock replaces it)
        # async (principal, workspace id): what follows a completed removal, set by the host where the workspaces live
        # (hosts/knowledge_removal.removal_follower: the workspace's draft stops reading the source). None changes nothing.
        self.removed = None
        # async (deps, workspace id) -> the progress of that workspace's open self-tests (empty: none); a removal waits while it moves
        self.self_tests = self._open_self_tests

    async def _actor(self, actor):
        current = await self.authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
        if actor.kind is not PrincipalKind.USER or current is None or current.principal != actor:
            raise GuardViolation("Knowledge selection requires the current authenticated client")

    async def select_pages(self, actor, run_id, index, urls):
        await self._actor(actor)
        urls = tuple(canonical_url(url) for url in urls)
        return await self._select(actor, run_id, index, "pages", list(dict.fromkeys(urls)))

    async def select_document(self, actor, run_id, index, artifact_id, *, internal_columns=(), replaces=None, correction=False):
        """P69: `internal_columns` are the CSV columns the client marked internal. They are stored inside the authenticated
        selection (this issuer is the only writer), so the dispatched ingest cuts exactly these out before chunking, embedding
        and hashing, and no tool argument can add or drop one.

        P70: `replaces` is the name or id of one of the caller's own document sources that this upload takes the place of
        (the weekly catalog refresh). The host resolves it here to exactly one source and stores its id in the selection;
        the ingest then writes the new chunks under that source in one transaction, so the old ones are gone and the new ones
        there together, or the old ones stay. A name or id that is not one such source, or is ambiguous, is refused.

        `correction`: the upload is the text the client typed to correct `replaces` (required). The source must be one a client may
        correct (`knowledge_text.correctable`: a document, not a CSV); the selection records when (`corrected.at`, this host's clock), and
        the ingest reads the text as Markdown under the source's own name."""
        await self._actor(actor)
        if correction and (replaces is None or internal_columns):
            raise GuardViolation("A correction replaces one source and cuts no columns")
        names, seen = [], set()
        for name in internal_columns:
            name = name.strip()
            if name and fold_column_name(name) not in seen:
                seen.add(fold_column_name(name))
                names.append(name)
        if len(names) > MAX_INTERNAL_COLUMNS:
            raise GuardViolation("Too many internal columns")
        async def resolve(scope, workspace_id):
            found = await self._own_source(index, replaces, scope, workspace_id, kind="document")
            if not correction:
                return {"replaces": found["source_id"], "replaces_name": found["source"]}
            from agentogami.hosts.knowledge_text import correctable
            if not correctable(found["kind"], found["source"]):
                raise GuardViolation("Knowledge source cannot be corrected as text")
            return {"replaces": found["source_id"], "replaces_name": found["source"],
                    "corrected": {"at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
        return await self._select(actor, run_id, index, "document", [artifact_id],
            extra={"internal_columns": names} if names else {}, resolve=None if replaces is None else resolve)

    async def select_removal(self, actor, run_id, index, source):
        """P70: the client's approval to delete one of its own sources (by name or id) and every chunk of it. Issued here, never
        by a tool argument: `remove_source` consumes exactly this selection. The source is pinned by id and content hash, so a
        source replaced since the client chose it is not removed under that choice. An unknown, ambiguous or foreign source
        (another workspace, tenant or index) is refused as unknown."""
        await self._actor(actor)
        async def resolve(scope, workspace_id):
            found = await self._own_source(index, source, scope, workspace_id)
            return {"sources": [found["source_id"]], "source_name": found["source"], "source_sha256": found["content_sha256"]}
        return await self._select(actor, run_id, index, "remove", [], create=False, resolve=resolve)

    async def _own_source(self, index, wanted, scope, workspace_id, *, kind=None):
        """The one source of the caller's workspace that `wanted` names by exact id, else by exact name; refused when there is
        none or more than one. Pattern from hermes-agent@0a374d16 tools/memory_tool_store.py:_find_unique_match/_locate (an
        exact match first; an ambiguous one is refused, not guessed), with changes: our rows are sources, never a substring."""
        rows = await self.store.own_sources(index, scope=scope, workspace_id=workspace_id)
        exact = [row for row in rows if row["source_id"] == wanted] or [row for row in rows if row["source"] == wanted]
        if len(exact) != 1 or (kind is not None and exact[0]["kind"] != kind):
            raise GuardViolation("Knowledge source is unknown or not unique")
        return exact[0]

    async def _select(self, actor, run_id, index, kind, selected, *, extra=None, create=True, resolve=None):
        # reference stored_content_service.py:get_owned: all owner coordinates.
        scope = TenantScope(client_id=actor.client_id, tenant_id=actor.tenant_id)
        async with self.units(scope_of(actor)) as uow:
            run = await uow.runs.get(run_id)
            if run.principal != actor:
                raise NotFound("Knowledge run is unavailable")
            # The sources this job writes belong to the run's workspace (its immutable origin).
            origin = await read_origin(uow, run_id)
        chosen = None if self.new_index_for is None else await self.new_index_for(actor.tenant_id)
        new_index = self.new_index if chosen is None else chosen
        try:
            model = await self.store.index(index, scope=scope)
        except NoResultFound:
            if new_index is None or not create:
                raise
            await self.store.create_index(index, scope=scope, model_id=new_index[0], dimensions=new_index[1])
            model = await self.store.index(index, scope=scope)
        # With the tenant's own default, the run's embedder already follows the model an existing index is bound to
        # (hosts/byok_runtime.AgentModelChoices._embedding); `_publish` still checks embedder against index before paying.
        if create and chosen is None and new_index is not None and (model["model_id"], model["dimensions"]) != tuple(new_index):
            # This reader embeds with another model than the index is pinned to (a page held across the switch still offers the
            # old index), so the store would refuse every vector after it was paid for. Refused now; a removal embeds nothing.
            raise GuardViolation("Knowledge index holds another embedding model")
        job_id = uuid4().hex
        workspace_id = None if origin is None else origin.workspace_id
        more = {} if resolve is None else await resolve(scope, workspace_id)   # P70: what only the store can say
        selection = {"principal": actor.model_dump(mode="json"),
            "scope": run.scope.model_dump(mode="json"),
            "model_id": model["model_id"], "dimensions": model["dimensions"], "kind": kind, "sources": selected,
            "workspace_id": workspace_id, **(extra or {}), **more}
        await self.store.start_job(index, job_id, scope=scope, owner_subject_id=actor.subject_id,
            run_id=run_id, selection=selection, cost={"amount": 0, "currency": self.currency, "usage_complete": True})
        return job_id

    async def _current(self, uow, deps):
        identity = deps.identity
        run = await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        await self._actor(identity.principal)
        if (run.status is not RunStatus.RUNNING or run.principal != identity.principal
                or run.session_id != identity.session_id or run.scope != deps.scope
                or run.cancel_requested or deps.stop.is_set()):
            raise GuardViolation("Knowledge run owner, scope or cancellation changed")
        revision = await current_revision(uow)
        if (revision is None and identity.policy_revision != 0) or (
                revision is not None and revision.revision != identity.policy_revision):
            raise GuardViolation("Knowledge run policy changed")
        return run

    @staticmethod
    async def _same_workspace(uow, deps, choice):
        """The run that writes is still in the workspace its selection was made for (fail closed)."""
        origin = await read_origin(uow, deps.identity.run_id)
        if (None if origin is None else origin.workspace_id) != choice.get("workspace_id"):
            raise GuardViolation("Knowledge run workspace differs from the selection")

    async def _publish(self, deps, choice, source, title, text, embedder, structure=None, summaries=None, layout=None,
                       status=SOURCE_READY):
        scope = TenantScope(client_id=deps.identity.principal.client_id, tenant_id=deps.identity.principal.tenant_id)
        # P70: a selection that replaces a source writes under that source's id (the host resolved it for this workspace).
        replaces = choice.get("replaces")
        source_id = replaces or selected_source_id(choice, source)
        if source_id is None or (replaces is not None and (not isinstance(replaces, str) or choice["kind"] != "document")):
            raise GuardViolation("Knowledge selection is malformed")
        digest = hashlib.sha256((title + "\n" + text).encode("utf-8")).hexdigest()
        # Hash before paid embedding and before any source/chunk mutation.
        # Round 17's whole-line chunker ("chunks hold whole lines", G3 run 3) left sources ingested before it with their old
        # chunks; 's form version below resolves that too: every source chunked before re-chunks on its next upload.
        # The skip compares the content hash (over the raw text; pins cite it) AND the text form: the source's first chunk id
        # carries the form version (text_normal.chunk_id), so a source chunked before the Persian normaliser has a different id
        # and is re-chunked here, its old chunks deleted by replace_source in the same transaction. No column, no migration.
        # R4: the form of the source's chunk ids is the form it would be chunked in NOW. A document with a structure input is analysed first
        # (one thread step, no lock held), because only that says whether it is cut by section (form 2) or falls back (form 1); a
        # CSV, a web page and a fallback skip against form 1 as before, so an unchanged re-ingest of those costs nothing, while a PDF
        # chunked under form 1 differs once from its form-2 id, is cut again, and then skips.
        # A page or a CSV is cut first too, since only that says whether it is headed (form 3) or falls back (form 1).
        plan = (None if structure is None and layout is None
                else await asyncio.to_thread(_chunk_and_analyse, title, text, structure, layout))
        form = KNOWLEDGE_TEXT_FORM if plan is None else plan.form
        # R4 review: a structured source is an upgrade and unchanged content never goes back down. R2's reader is optional (it returns
        # None when its slot is busy for 5 s, on timeout and on failure), so the same PDF can arrive with no pages and a plan of form 1;
        # the stored form-2 chunks (with their anatomy and spans) then still count as current, and nothing is embedded or rewritten.
        current_ids = {chunk_id(source_id, digest, 1, form), chunk_id(source_id, digest, 1, STRUCTURED_TEXT_FORM)}
        if await self.store.source_hash(choice["index"], source_id, scope=scope) == digest:
            first = await self.store.first_chunk_id(choice["index"], source_id, scope=scope)
            # OCR'd text whose rebuild fell back to form 1 (its structure step failed on the new pages) is current
            # too while this content's OCR job is done: the same file uploaded again never goes back to the broken layer.
            if first in current_ids or (first == chunk_id(source_id, digest, 1, KNOWLEDGE_TEXT_FORM)
                                        and await self.store.ocr_done(choice["index"], source_id, scope=scope, content_sha256=digest)):
                # Issue #80, gap 1: an unchanged PDF that has no OCR job at all (it was ingested before OCR went live, or before
                # the gate chose its pages) and whose pages fail the word check gets the job now. Nothing is embedded or rewritten;
                # a job in any state (done, failed, skipped, waiting) is a decision already taken and is left as it is.
                if plan is not None and plan.ocr_pages and choice["kind"] == "document":
                    await self._queue_missing_ocr(deps, choice, source_id, digest, title, structure.blob, plan, scope)
                # Issue #80, the same file again makes no second summary call (`claim_summary` refuses a `done` or an unfinished
                # one); only a source with none yet, or one whose call FAILED, is offered one more (at most MAX_TRIES in all).
                if summaries is not None and await self.store.summary_open(choice["index"], source_id, scope=scope,
                                                                           content_sha256=digest, max_tries=_summary().MAX_TRIES):
                    await self._offer_summary(deps, choice, source_id, digest, title, text, plan, structure, scope, summaries)
                return 0
        async with self.units(scope_of(deps.identity.principal)) as uow:
            await self._current(uow, deps)
        # R1: the chunks' keyword terms are built in the same off-loop step, before any lock is taken; replace_source
        # stores them with the chunks, so the keyword channel is never behind the dense one.
        plan = plan or await asyncio.to_thread(_chunk_and_analyse, title, text)
        texts, lexicals = plan.texts, plan.lexicals
        # review: a job selected before the switch (for the index of the old model) and run by a reader on the new one would be
        # embedded and billed, then refused at the write. Compare the models first: nothing is sent, nothing is paid.
        # Strict: compose accepts only a GovernedEmbedder here, which names its model; one that does not is refused too.
        if getattr(embedder, "model_id", None) != choice["model_id"]:
            raise GuardViolation("Knowledge index holds another embedding model")
        vectors = await embedder.embed(texts)
        if len(vectors) != len(texts):
            raise PageRefused("Knowledge embedding count differs from chunks")
        async with self.units(scope_of(deps.identity.principal)) as uow:
            # Run/policy locks stay held THROUGH the same source/chunk COMMIT.
            await self._current(uow, deps)
            await self._same_workspace(uow, deps, choice)
            conn = await uow.session.connection()
            current = await self.store.index(choice["index"], scope=scope, connection=conn)
            if (current["model_id"], current["dimensions"]) != (choice["model_id"], choice["dimensions"]):
                raise GuardViolation("Knowledge index model changed")
            places = plan.places or (None,) * len(texts)
            chunks = [KnowledgeChunk(chunk_id(source_id, digest, n, plan.form), value, vector, literal, *(place or ()))
                for n, (value, vector, literal, place) in enumerate(zip(texts, vectors, lexicals, places), 1)]
            await self.store.replace_source(choice["index"], source_id, scope=scope,
                kind="page" if choice["kind"] == "pages" else "document",
                source=source if choice["kind"] == "pages" else title,
                content_sha256=digest, chunks=chunks, connection=conn, workspace_id=choice.get("workspace_id"),
                must_exist=replaces is not None, anatomy=plan.anatomy, status=status)
            if choice["kind"] == "document":
                # The document's OCR job, in this same transaction: pending for this content when the gate chose pages of a
                # PDF, else none (a job of the source's older content is deleted). The worker re-checks the hash before it writes.
                blob = None if structure is None else structure.blob
                await self.store.set_ocr_job(choice["index"], source_id, scope=scope, workspace_id=choice.get("workspace_id"),
                    content_sha256=digest, connection=conn, reason=None if self.ocr_enabled else "ocr-off",
                    pages=[gated._asdict() for gated in plan.ocr_pages] if blob is not None else [],
                    document={"name": title, "format": "pdf",
                              "blob": None if blob is None else {"name": blob.name, "sha256": blob.sha256, "size": blob.size}})
            async def recheck():
                await self._current(uow, deps)
            uow.before_commit(recheck)
        await self._offer_summary(deps, choice, source_id, digest, title, text, plan, structure, scope, summaries)
        return len(chunks)

    async def _offer_summary(self, deps, choice, source_id, digest, title, text, plan, structure, scope, summaries):
        """Issue #80, AR.7: after a document's chunks are committed, decide whether it is to have an AI summary and, if so, keep its
        bounded sample for the summary step that runs once every document of the job is published (`_write_summaries`). Never raises:
        the document is already ingested, and a summary is never what fails an ingest.

        Before OCR: the sample is taken from the text as ingested, WITHOUT the pages the OCR gate flagged (their text layer is broken),
        and OCR's later rewrite of those pages makes no second call (once per content hash); a document that is mostly flagged has too
        little readable text and gets no call. No row for this account's plan, the deployment's switch off, or a page (a website) gives
        nothing either."""
        if summaries is None or self.summary is None or choice["kind"] != "document":
            return
        try:
            row = await self.summary.row_for(deps.identity.principal.tenant_id)
            if row is None:
                return
            summary = _summary()
            pages = structure.pages if structure is not None and structure.kind == "pdf" else None
            weak = frozenset(gated.page for gated in plan.ocr_pages) if plan is not None else frozenset()
            if plan is not None and plan.anatomy:
                headings = [section.get("title") for section in plan.anatomy.get("sections") or () if isinstance(section, dict)]
            else:
                headings = [heading for _level, heading in structure.headings] if structure is not None else []
            sample = await asyncio.to_thread(summary.build_sample, text, pages=pages, weak=weak,
                                             headings=[title for title in headings if isinstance(title, str)])
            if sample is not None:
                summaries.append(PendingSummary(source_id, digest, title, sample, row, choice.get("workspace_id")))
        except (KernelStop, GovernanceBypass, GuardViolation, StaleGeneration, StateUnavailable):
            raise
        except Exception as error:  # noqa: BLE001 - nothing of the document or the provider goes into a log
            logger.warning("document summary: the sample could not be made (%s); the document keeps its card", type(error).__name__)

    async def _write_summaries(self, deps, choice, pending, started):
        """Issue #80, AR.7: the summary calls of this job's documents, one governed call each, AFTER every document is published AND the
        job row is final, inside what is left of the tool call's time and of the run's: until `min(started + INGEST_TIMEOUT_S - JOB_MARGIN_S,
        now + the run's time left - 180 s)`, so a slow call cannot carry the tool past the 600 s at which dispatch would cancel a WRITE_UNSAFE
        ingest as uncertain. A document the time does not reach keeps no summary and is summarised when the same file is uploaded again.
        Per document: the run is checked, `claim_summary` records `attempted` first (once per content hash; an unfinished earlier call is
        never replayed blindly, I7), then the call, then the screened text or a fixed reason. A refused, failed, cut, screened or otherwise
        failed call is a card without a summary, never a failed job; a stop, a governance error, a stale run or a state failure propagates
        and leaves the call `attempted`. A refusal at admission (the run's limits) gives its try back."""
        if not pending or self.summary is None:
            return
        summary = _summary()
        scope = TenantScope(client_id=deps.identity.principal.client_id, tenant_id=deps.identity.principal.tenant_id)
        until = min(started + INGEST_TIMEOUT_S - summary.JOB_MARGIN_S,
                    self._clock() + await self.summary.time_left(deps) - summary.RUN_MARGIN_S)
        for item in pending:
            if until - self._clock() < summary.MIN_CALL_S:
                break
            async with self.units(scope_of(deps.identity.principal)) as uow:
                await self._current(uow, deps)    # a stale run never claims (and so never blocks a document's summary)
            if not await self.store.claim_summary(choice["index"], item.source_id, scope=scope, workspace_id=item.workspace_id,
                    content_sha256=item.content_sha256, model=item.row.label, now=summary.now_text(), max_tries=summary.MAX_TRIES):
                continue
            state, record, refund = "failed", {}, False
            before = await self._summary_attempts(deps)
            try:
                written = await summary.run_bounded(self.summary.write(deps, item.row, item.title, item.sample), until=until, now=self._clock)
            except summary.Refused as refused:
                # A refusal gives its try back only when it is a limit of the run (not the window) AND the run admitted no attempt of this role
                # during the call: a retry refused after a first attempt was sent leaves that attempt's outcome unknown, so it keeps its try.
                refund = refused.reason == "budget" and await self._summary_attempts(deps) == before
                record = summary.failed_record(refused.reason)
            except TimeoutError:
                logger.warning("document summary: a call did not end in time; its outcome is unknown and it is not repeated")
                continue   # left `attempted`: the provider may have answered
            except (KernelStop, GovernanceBypass, GuardViolation, StaleGeneration, StateUnavailable):
                raise      # left `attempted`
            except Exception as error:  # noqa: BLE001 - nothing of the document, the provider or the model goes into a log
                logger.warning("document summary: a call failed (%s)", type(error).__name__)
                record = summary.failed_record("model")
            else:
                text, reason = summary.screen(written.text)
                if text is None:
                    record = summary.failed_record(reason)
                else:
                    state, record = "done", {"text": text, "attempt_id": written.attempt_id, "input_tokens": written.input_tokens,
                                             "output_tokens": written.output_tokens}
            await asyncio.shield(self.store.finish_summary(choice["index"], item.source_id, scope=scope, workspace_id=item.workspace_id,
                content_sha256=item.content_sha256, state=state, record=record, refund=refund))

    async def _summary_attempts(self, deps):
        """How many `summarizer`-role attempts this run has had admitted (its reservations): the structural sign that a call reached the provider
        or may have (an attempt is admitted before it is sent). None when it cannot be read, which never equals a number: no refund."""
        try:
            async with self.units(scope_of(deps.identity.principal)) as uow:
                found = (await uow.session.execute(select(func.count()).select_from(reservations).where(
                    *in_scope(reservations, scope_of(deps.identity.principal)), reservations.c.run_id == deps.identity.run_id,
                    reservations.c.role == "summarizer"))).scalar_one()
            return found
        except Exception:  # noqa: BLE001 - unreadable: no refund
            return object()

    async def _queue_missing_ocr(self, deps, choice, source_id, digest, title, blob, plan, scope):
        """The skip path's one write (Issue #80, gap 1): the same guards as the ingest's own commit (current run and policy, the
        selection's workspace), then `add_missing_ocr_job`, which writes only while the source still holds this content and has no job."""
        async with self.units(scope_of(deps.identity.principal)) as uow:
            await self._current(uow, deps)
            await self._same_workspace(uow, deps, choice)
            conn = await uow.session.connection()
            await self.store.add_missing_ocr_job(choice["index"], source_id, scope=scope, workspace_id=choice.get("workspace_id"),
                content_sha256=digest, connection=conn, reason=None if self.ocr_enabled else "ocr-off",
                pages=[gated._asdict() for gated in plan.ocr_pages],
                document={"name": title, "format": "pdf", "blob": {"name": blob.name, "sha256": blob.sha256, "size": blob.size}})
            async def recheck():
                await self._current(uow, deps)
            uow.before_commit(recheck)

    async def _accounting(self, deps, attempts):
        scope = scope_of(deps.identity.principal)
        async with self.units(scope) as uow:
            found = (await uow.session.execute(select(reservations).where(*in_scope(reservations, scope),
                reservations.c.run_id == deps.identity.run_id, reservations.c.role == "embedding",
                reservations.c.attempt_id.in_(attempts)))).mappings().all()
            events = (await uow.session.execute(select(outbox_events.c.payload).where(*in_scope(outbox_events, scope),
                outbox_events.c.run_id == deps.identity.run_id, outbox_events.c.type == "attempt.settled",
                outbox_events.c.attempt_id.in_(attempts)))).scalars().all()
        currencies = {row["currency"] for row in found}
        if currencies - {self.currency}:
            raise GuardViolation("Knowledge attempt currency changed")
        unresolved = any(row["actual"] is None for row in found)
        known = sum(row["actual"] for row in found if row["actual"] is not None)
        return sum(event.get("usage", {}).get("input_tokens", 0) for event in events), {
            "amount": None if unresolved else known, "settled_known": known,
            "held": sum(row["held"] for row in found), "currency": self.currency, "usage_complete": not unresolved}

    async def _document(self, deps, ref, internal_columns=()):
        if self.artifacts is None or self.registry is None:
            raise GuardViolation("Knowledge artifact access is unavailable")
        # Reuse read/search's complete tenant/owner/session/producer-scope proof.
        await resolve_artifact(units=self.units, registry=self.registry, deps=deps, ref=ref)
        async with self.units(scope_of(deps.identity.principal)) as uow:
            run = await self._current(uow, deps)
            original = await ArtifactRepository(uow.session, uow.scope).get(ref)
            if original.size > MAX_INPUT_BYTES:
                raise AttachmentConversionError("Knowledge artifact exceeds input byte limit")
            attached = await attachment_source(uow, run.principal, run.session_id, ref)
            text_row = None
            if attached is not None:
                # the upload already converted this file and stored the text (AttachmentService.ingest): read it, do not convert again
                text_row = await ArtifactRepository(uow.session, uow.scope).get(attached["text_artifact_id"])
                if text_row.owner != run.principal.subject_id:    # as attachment_texts: the caller's own text, else unknown
                    raise NotFound("unknown attachment reference")
            name = attached["display_name"] if attached is not None else {
                "text/plain": "artifact.txt", "text/markdown": "artifact.md", "text/csv": "artifact.csv",
                "application/pdf": "artifact.pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "artifact.docx",
            }.get(original.media_type.split(";", 1)[0])
            if name is None:
                raise GuardViolation("Unsupported knowledge artifact type")
        blob = BlobRef(name=original.name, sha256=original.sha256, size=original.size)
        raw = await self.artifacts.open(blob)
        converted = None if text_row is None else await stored_text(self.artifacts, text_row)
        text = await extract_document(raw, name, converted)
        # R2: pages for the structure step (R3, R4), checked against `text`, which stays the hash and chunking input untouched.
        pages = None if internal_columns else await _document_pages(raw, name, text)
        if internal_columns:
            # P69: the client's internal columns are cut out here, before chunking and before the content hash, so they never
            # reach a chunk, an embedding, the digest or a search result. A file that is not a CSV, or lacks a named column, is
            # refused (the caller skips the source by name): it is never ingested whole.
            if PurePath(name).suffix.lower() != ".csv":
                raise InternalColumnsRefused("internal-columns-need-csv")
            text = await asyncio.to_thread(drop_internal_columns, text, internal_columns)
        # The citation keeps the document's display name; id remains the key.
        return name, text, pages, blob

    async def ingest_pages(self, index, urls, *, selection, deps, embedder):
        return await self._ingest(index, list(dict.fromkeys(canonical_url(url) for url in urls)),
            kind="pages", selection=selection, deps=deps, embedder=embedder)

    async def ingest_document(self, index, artifact_id, *, selection, deps, embedder):
        return await self._ingest(index, [artifact_id], kind="document", selection=selection, deps=deps, embedder=embedder)

    async def remove_source(self, index, source_id, *, selection, deps):
        """P70: delete the source the client's removal selection names, and every chunk of it, in one transaction.

        Consumes exactly one host-issued `remove` selection (this principal, scope, index, workspace and source id): the model
        cannot confirm itself. Claimed once like an ingest: a replay returns the job row and changes nothing. The source must
        still be the caller's own and unchanged since the client chose it (its content hash); otherwise the job fails and
        nothing is deleted. No model or network call is made, so the job costs nothing."""
        scope = TenantScope(client_id=deps.identity.principal.client_id, tenant_id=deps.identity.principal.tenant_id)
        owner = {"scope": scope, "owner_subject_id": deps.identity.principal.subject_id, "run_id": deps.identity.run_id}
        row = await self.store.job(selection, **owner)
        choice = None if row is None else row["selection"]
        if (not choice or choice["principal"] != deps.identity.principal.model_dump(mode="json")
                or row["index_name"] != index or choice["kind"] != "remove" or choice["sources"] != [source_id]
                or choice["scope"] != deps.scope.model_dump(mode="json")):
            raise GuardViolation("Knowledge removal differs from the authenticated client selection")
        await self._after_self_tests(deps, choice.get("workspace_id"))
        if not await self.store.claim_job(selection, **owner):
            return await self.store.job(selection, **owner)
        removed, terminal, failure, skipped = 0, "complete", None, []
        try:
            async with self.units(scope_of(deps.identity.principal)) as uow:
                await self._current(uow, deps)
                await self._same_workspace(uow, deps, choice)
                conn = await uow.session.connection()
                current = await self.store.index(index, scope=scope, connection=conn)
                if (current["model_id"], current["dimensions"]) != (choice["model_id"], choice["dimensions"]):
                    raise GuardViolation("Knowledge index model changed")
                held = [found for found in await self.store.own_sources(index, scope=scope,
                    workspace_id=choice.get("workspace_id"), connection=conn) if found["source_id"] == source_id]
                if not held:
                    raise NotFound("Knowledge source is unavailable")
                if held[0]["content_sha256"] != choice.get("source_sha256"):
                    raise GuardViolation("Knowledge source changed since the client chose it")
                removed = await self.store.remove_source(index, source_id, scope=scope,
                    workspace_id=choice.get("workspace_id"), connection=conn)
                async def recheck():
                    await self._current(uow, deps)
                uow.before_commit(recheck)
        except BaseException as error:
            failure, terminal = error, failure_state(error)
            skipped = [{"source": source_id, "reason": type(error).__name__}]
        finally:
            await asyncio.shield(self.store.finish_job(selection, **owner, pages_read=0, pages_skipped=skipped, chunks=0,
                tokens=0, cost={"amount": 0, "currency": self.currency, "usage_complete": True},
                state=terminal, attempt_ids=[]))
        if failure is not None:
            raise failure
        followed = None
        if self.removed is not None and choice.get("workspace_id"):
            # The person's confirmed removal is done, so the agent's draft stops reading the source in the same action. The
            # source is already gone: a follow-up that fails is repeated before the designer's next call, never undone here.
            try:
                followed = await self.removed(deps.identity.principal, choice["workspace_id"])
            except Exception:  # noqa: BLE001 - the removal stands; the designer's next call puts the draft right
                logger.warning("knowledge removal %s: the draft could not follow it yet", selection, exc_info=True)
        row = await self.store.job(selection, **owner)
        draft = {} if not isinstance(followed, str) else {"build_hash": "sha256:" + followed, "draft": REMOVED_FROM_DRAFT}
        return {**row, "removed": {"source": choice.get("source_name"), "source_id": source_id, "chunks": removed, **draft}}

    async def _open_self_tests(self, deps, workspace_id) -> tuple:
        """The workspace's admitted or running self-tests as (evaluation, phase, cases done), read-only
        (`quality_progress.open_evaluations`); () when there is none."""
        if workspace_id is None:
            return ()
        from agentogami.hosts.quality_progress import open_evaluations
        principal = deps.identity.principal
        async with self.units(scope_of(principal)) as uow:
            found = await open_evaluations(await uow.session.connection(), client_id=principal.client_id,
                                           tenant_id=principal.tenant_id, workspace_id=workspace_id)
        return tuple((item['evaluation_id'], item['phase'], item['done']) for item in found)

    async def _after_self_tests(self, deps, workspace_id):
        """A removal waits for the workspace's self-test before it deletes anything: its cases copy the agent's documents into
        their test world one by one, so a document deleted mid-test made the rest invalid (final end-to-end test, 2026-12-11). It goes
        ahead once none is open, once the open ones have shown no progress for `REMOVAL_STALL_S`, or after `REMOVAL_WAIT_S`:
        the person's removal is never refused for a test."""
        started = moved = self._clock()
        seen = await self.self_tests(deps, workspace_id)
        while seen:
            now = self._clock()
            if now - moved >= knowledge_tools.REMOVAL_STALL_S or now - started >= knowledge_tools.REMOVAL_WAIT_S:
                logger.info("knowledge removal: a self-test of workspace %s is still open; the removal goes ahead", workspace_id)
                return
            await asyncio.sleep(knowledge_tools.REMOVAL_POLL_S)
            current = await self.self_tests(deps, workspace_id)
            if current != seen:
                seen, moved = current, self._clock()

    async def _ingest(self, index, selected, *, kind, selection, deps, embedder):
        started = self._clock()   # the tool call's clock starts here: the summary phase is bounded by what is left of it
        scope = TenantScope(client_id=deps.identity.principal.client_id, tenant_id=deps.identity.principal.tenant_id)
        owner = {"scope": scope, "owner_subject_id": deps.identity.principal.subject_id,
                 "run_id": deps.identity.run_id}
        row = await self.store.job(selection, **owner)
        choice = None if row is None else row["selection"]
        if (not choice or choice["principal"] != deps.identity.principal.model_dump(mode="json")
                or row["index_name"] != index
                or choice["kind"] != kind or choice["sources"] != selected
                or choice["scope"] != deps.scope.model_dump(mode="json")):
            raise GuardViolation("Knowledge ingest differs from the authenticated client selection")
        choice = {**choice, "index": index}
        if not await self.store.claim_job(selection, **owner):
            # Includes crash/unknown COMMIT: the existing row is evidence, not
            # permission to resend HTTP or paid model requests (I7).
            return await self.store.job(selection, **owner)
        pages, chunks, completed, skipped, terminal, failure = 0, 0, 0, [], "complete", None
        reader = None
        read = []   # (source, title, text, headings) of each source read, for the outline (05.59 b)
        # Each source's structure input (`StructureInput`, from R2's pages when they agreed; None for a web page, a CSV, a PDF without
        # agreeing pages) is local to its loop turn, so one document's pages are gone before the next is read: R4 hands it to
        # `_publish`, which cuts the document by section (R3's anatomy) or falls back to `chunk_document`. The converter's coverage
        # note (`KnowledgePages.lead`) is not in R3's cleaned text; DECISION (R4): it is kept in the anatomy (`coverage_note`) and
        # shown on the first chunk's header (`_structure_input`, `ingest.chunk_structured`).
        finished_sources = set()
        summaries = []   # Issue #80: the documents published in this job that wait for their summary call (`_write_summaries`)
        async def checkpoint(attempt_ids):
            await self.store.checkpoint_attempts(selection, **owner, attempt_ids=attempt_ids)
        # This check precedes collector creation so an unbound/refused job is
        # still finalized. Existing terminal/unknown jobs remain read-only.
        if embedding_run() is None:
            await self.store.finish_job(selection, **owner, pages_read=0,
                pages_skipped=[{"source": source, "reason": "GovernanceBypass"} for source in selected],
                chunks=0, tokens=0, cost={"amount": 0, "currency": self.currency, "usage_complete": True},
                state="failed", attempt_ids=[])
            raise GuardViolation("Knowledge ingestion requires the active governed tool run")
        with _collect_embedding_attempts(on_attempt=checkpoint) as receipt:
            try:
                if not selected or len(selected) > MAX_SELECTED:
                    raise GuardViolation("Knowledge selection requires between 1 and 200 pages")
                async def renderer_current():
                    async with self.units(scope_of(deps.identity.principal)) as uow:
                        await self._current(uow, deps)
                renderer = None if self._renderer_factory is None or kind != "pages" else self._renderer_factory.bind(
                    documents=tuple(selected), current=renderer_current, stop=deps.stop, job_id=selection,
                    owner_id=hashlib.sha256(json.dumps({"principal": deps.identity.principal.model_dump(mode="json"),
                        "run_id": deps.identity.run_id}, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                    generation=deps.identity.generation)
                reader = SelectedPages(self.fetcher, selected, renderer=renderer,
                                       scraper=self.page_scraper) if kind == "pages" else None
                for source in selected:
                    try:
                        async with self.units(scope_of(deps.identity.principal)) as uow:
                            await self._current(uow, deps)
                        if reader is not None:
                            page = await reader.read(source)
                            title, text, headings = page["title"] or source, page["text"], page.get("headings", ())
                            structure, layout = None, Layout("page", tuple(page.get("heading_lines", ())))
                        else:
                            try:
                                title, text, structure, blob = await self._document(
                                    deps, source, choice.get("internal_columns", ()))
                            except InternalColumnsRefused as refused:
                                # P69: skipped by name, never ingested whole; `columns` are the names the client typed.
                                skipped.append({"source": source, "reason": refused.reason,
                                    **({"columns": list(refused.missing)} if refused.missing else {})})
                                finished_sources.add(source)
                                continue
                            headings, layout = (), _layout(title)
                            structure = _structure_input(title, text, structure, blob)
                            if choice.get("corrected") is not None:
                                # The client's typed correction: a text file only, read as Markdown under the corrected
                                # source's own name (the host resolved it), so its headings are `#` lines and its title is unchanged
                                if PurePath(title).suffix.lower() not in (".md", ".txt"):
                                    skipped.append({"source": source, "reason": "correction-not-text"})
                                    finished_sources.add(source)
                                    continue
                                title, layout = choice["replaces_name"], None
                                structure = StructureInput("md", (text,))
                        # A PDF whose pages hold no text (a scan) is stored, so OCR can read it, but as `no-text`:
                        # never listed as ready, not counted as read, not in the outline, and skipped with its reason on the job
                        empty = structure is not None and structure.kind == "pdf" and no_real_text(structure.pages)
                        if empty:
                            count = await self._publish(deps, choice, source, title, text, embedder, structure, summaries, layout,
                                                        status=SOURCE_NO_TEXT)
                            source_id = choice.get("replaces") or selected_source_id(choice, source)
                            if await self.store.source_status(index, source_id, scope=scope) != SOURCE_READY:
                                skipped.append({"source": source, "reason": "scanned-no-text"})
                                finished_sources.add(source)
                                continue
                            # the same file, already read by OCR: an unchanged, ready source
                        pages += 1
                        read.append((source if reader is not None else title, title, text, headings))
                        if not empty:
                            count = await self._publish(deps, choice, source, title, text, embedder, structure, summaries, layout)
                        structure = None   # the pages are not kept past this document
                        completed += 1
                        if count:
                            chunks += count
                        else:
                            skipped.append({"source": source, "reason": "unchanged"})
                        finished_sources.add(source)
                    except LimitReached as error:
                        # P64: the embedding window check (the gateway's hard guard) refused a chunk no request can carry.
                        # That is this page's fault: skip it, name why, go on. Any other limit still stops the run.
                        if error.reason is not LimitReason.CONTEXT:
                            raise
                        skipped.append({"source": source, "reason": "too-long-for-embedding-window"})
                        finished_sources.add(source)
                        terminal = "partial" if completed else "failed"
                    except PageRefused:
                        # P64: this page only; the sweep's other per-page refusals already skip by name below.
                        skipped.append({"source": source, "reason": "embedding-count-mismatch"})
                        finished_sources.add(source)
                        terminal = "partial" if completed else "failed"
                    # DECISION-NEEDED: StateUnavailable stays a whole-job stop (I7/I12: with commit_unknown the write may have
                    # landed, and an unreachable store fails the next page too). The sweep triage asked to skip it per page;
                    # skipping would end a job `partial` for a database outage and spend a paid embedding on every later page.
                    except (KernelStop, GovernanceBypass, GuardViolation, StaleGeneration, StateUnavailable,
                            RenderOutcomeUnknown, RenderCancelledUnknown):
                        raise
                    except Exception as error:
                        # Content/provider/parser diagnostics never enter rows.
                        # The fixed code of what the engine saw (robots, blocked, not-found, blank, scanned-no-text...)
                        skipped.append({"source": source, "reason": skip_reason(error)})
                        finished_sources.add(source)
                        terminal = "partial" if completed else "failed"
                if any(item["reason"] != "unchanged" for item in skipped):
                    terminal = "partial" if completed else "failed"
            except BaseException as error:
                failure, terminal = error, failure_state(error)
                if completed and terminal == "failed":
                    terminal = "partial"
                skipped.extend({"source": source, "reason": type(error).__name__}
                    for source in selected if source not in finished_sources)
            finally:
                async def finish():
                    try:
                        tokens, cost = await self._accounting(deps, receipt.attempt_ids)
                    except Exception:
                        tokens, cost = 0, {"amount": None, "currency": self.currency, "usage_complete": False}
                    if reader is not None and reader.rendered:
                        # The pages sent to the page-rendering service, each a paid call outside this ledger, shown on the reading
                        cost = {**cost, "rendered_pages": reader.rendered}
                    await self.store.finish_job(selection, **owner, pages_read=pages,
                        pages_skipped=skipped, chunks=chunks, tokens=tokens,
                        cost=cost, state=terminal, attempt_ids=receipt.attempt_ids)
                await asyncio.shield(finish())
        if failure is not None:
            raise failure
        # Issue #80 (review C2): the job is final (its row, its cost, its state) BEFORE any summary call, so nothing a summary does can leave the
        # ingest `uncertain`; the summaries get what is left of the tool call's time and of the run's.
        # Review N1: nothing here may turn the finished ingest into an error. A stop (KernelStop) and a governance error still propagate; a
        # cancellation is a BaseException and does too; any other failure (a database blip in a claim or a finish) is logged by its class
        # name only, and the job row, already final, is returned.
        try:
            await self._write_summaries(deps, choice, summaries, started)
        except (KernelStop, GovernanceBypass):
            raise
        except Exception as error:  # noqa: BLE001 - the ingest is complete; a summary is never what fails it
            logger.warning("document summary: the summary step stopped (%s); the ingest is complete", type(error).__name__)
        row = await self.store.job(selection, **owner)
        # 05.59 (b): deterministic, no model call; off the loop because a CSV or a long document is parsed to count its rows.
        return row if row is None else {**row, "outline": await asyncio.to_thread(ingest_outline, read)}
