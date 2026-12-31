"""04.84 / connections-knowledge 4-6; design 8.1/10.2: native knowledge retrieval.

The host supplies its existing engine and ctx.models('embedding') handle. The
adapter creates no provider, pool or automatic context injection. Ingest (04.85)
may persist already embedded chunks through KnowledgeStore, never a raw model.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import json
import math
import re
from contextlib import asynccontextmanager

from sqlalchemy import (ARRAY, CheckConstraint, Column, Computed, DateTime, Float, ForeignKeyConstraint, Index,
    Integer, MetaData, Table, Text, UniqueConstraint, any_, bindparam, case, cast, delete, func,
    insert, literal, literal_column, select, true, tuple_, update)
from sqlalchemy.dialects.postgresql import JSONB, TSQUERY, TSVECTOR, insert as pg_insert
from sqlalchemy.types import UserDefinedType

from agentogami.contracts import Passage, TenantScope
from agentogami.capabilities.knowledge.lexical import fold_literal, lexical_literals, query_terms, tsquery_text
from agentogami.capabilities.knowledge.text_normal import normalize_knowledge_text


# Owner-approved fixed sizes; every additional size requires a forward migration.
SUPPORTED_DIMENSIONS = (768, 1024, 1536)


class Vector(UserDefinedType):
    cache_ok = True

    def __init__(self, dimensions=None):
        self.dimensions = dimensions

    def get_col_spec(self, **kw):
        return 'public.vector' + (f'({self.dimensions})' if self.dimensions else '')

    def bind_processor(self, dialect):
        return lambda value: json.dumps(value) if value is not None else None


metadata = MetaData()
indexes = Table('indexes', metadata,
    Column('client_id', Text, primary_key=True), Column('tenant_id', Text, primary_key=True),
    Column('name', Text, primary_key=True), Column('model_id', Text, nullable=False),
    Column('dimensions', Integer, nullable=False), Column('text_config', Text, nullable=False, server_default='simple'),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint('client_id', 'tenant_id', 'name', 'model_id', 'dimensions'),
    CheckConstraint('dimensions IN (768, 1024, 1536)'),
    CheckConstraint("dimensions > 0 AND text_config = 'simple'"), schema='cap_knowledge')
sources = Table('sources', metadata,
    Column('client_id', Text, primary_key=True), Column('tenant_id', Text, primary_key=True),
    Column('index_name', Text, primary_key=True), Column('source_id', Text, primary_key=True),
    Column('kind', Text, nullable=False), Column('source', Text, nullable=False),
    Column('content_sha256', Text, nullable=False),
    Column('status', Text, nullable=False, server_default='ready'),
    Column('fetched_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The workspace the source was ingested in, from the ingesting run's immutable origin.
    # NULL: ingested outside any workspace (a delivered project's `knowledge load`); only a run without a workspace
    # reads it. UNPROVED_WORKSPACE (''): a legacy row some job named but no single owner is proved; no run reads it.
    Column('workspace_id', Text),
    # R4 (0051): the document's anatomy (R3: sections, tables, figures, contents pages, removed running lines, terms; JSON, at most
    # anatomy.MAX_ANATOMY_BYTES). NULL: a source written before 0051, a CSV, a web page, or a document the structure step could not
    # read. It holds DOCUMENT TEXT (titles, terms, removed lines): exported and erased like the chunks (hosts/client_export_knowledge.py,
    # hosts/knowledge_erasure.py: the row goes with the source), replaced or cleared by every `replace_source`.
    Column('anatomy', JSONB(none_as_null=True)),     # None is SQL NULL, never the JSON value null
    # Issue #80, agentic-rag spec AR.7 (0055): the document's AI-written summary and the state of its one call: {"state":
    # attempted | done | failed, "sha": the content hash it was made for, "tries", "model", "at", and "text" (done) or "reason" (failed)}.
    # MODEL-WRITTEN AND UNTRUSTED: it is data on a card, never an instruction. NULL: no call was made (a source written before 0055, a
    # page, or a decision not to summarise). Written only by `claim_summary` / `finish_summary` below (design 8.1: one writer); kept by
    # `replace_source` only while the content hash is the same, so a summary never outlives the text it describes.
    Column('summary', JSONB(none_as_null=True)),
    ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name'],
        ['cap_knowledge.indexes.client_id', 'cap_knowledge.indexes.tenant_id', 'cap_knowledge.indexes.name']),
    CheckConstraint("kind IN ('page', 'document')"),
    CheckConstraint("anatomy IS NULL OR jsonb_typeof(anatomy) = 'object'", name='ck_knowledge_source_anatomy'),
    CheckConstraint("summary IS NULL OR jsonb_typeof(summary) = 'object'", name='ck_knowledge_source_summary'), schema='cap_knowledge')
Index('ix_knowledge_sources_workspace', sources.c.client_id, sources.c.tenant_id, sources.c.index_name,
      sources.c.workspace_id)
chunk_rows = Table('chunks', metadata,
    Column('client_id', Text, primary_key=True), Column('tenant_id', Text, primary_key=True),
    Column('index_name', Text, primary_key=True), Column('chunk_id', Text, primary_key=True),
    Column('source_id', Text, nullable=False), Column('position', Integer, nullable=False),
    Column('total', Integer, nullable=False), Column('text', Text, nullable=False),
    Column('model_id', Text, nullable=False), Column('dimensions', Integer, nullable=False),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column('embedding', Vector(), nullable=False),
    Column('text_vector', TSVECTOR, Computed("to_tsvector('simple'::regconfig, text)", persisted=True)),
    # R1 (0050): the keyword channel's input, the analyzer's own terms with their positions (lexical.lexical_literal), never
    # parsed by Postgres. NULL: written before 0050, found by the dense channel only. Not exported, not computed here.
    Column('lexical', TSVECTOR),
    # R4 (0051): where the chunk sits in its source's CLEANED text (anatomy.py): the section's id, the half-open span of the body
    # and its pages (1-based). NULL: written before 0051 or not chunked by section (a CSV, a web page, a fallback). The text of a
    # structured chunk ends with the body, `text[-(end_char - start_char):]` (ingest.chunk_body).
    Column('section_id', Text), Column('start_char', Integer), Column('end_char', Integer),
    Column('page_from', Integer), Column('page_to', Integer),
    ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name', 'source_id'],
        ['cap_knowledge.sources.client_id', 'cap_knowledge.sources.tenant_id',
         'cap_knowledge.sources.index_name', 'cap_knowledge.sources.source_id']),
    ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name', 'model_id', 'dimensions'],
        ['cap_knowledge.indexes.client_id', 'cap_knowledge.indexes.tenant_id',
         'cap_knowledge.indexes.name', 'cap_knowledge.indexes.model_id', 'cap_knowledge.indexes.dimensions']),
    CheckConstraint('position >= 1 AND total >= position'),
    CheckConstraint('public.vector_dims(embedding) = dimensions'),
    CheckConstraint('(start_char IS NULL AND end_char IS NULL) OR (start_char IS NOT NULL AND end_char IS NOT NULL AND start_char >= 0 AND start_char < end_char)',
                    name='ck_knowledge_chunk_span'),
    CheckConstraint('(page_from IS NULL AND page_to IS NULL) OR (page_from IS NOT NULL AND page_to IS NOT NULL AND page_from >= 1 AND page_from <= page_to)',
                    name='ck_knowledge_chunk_pages'),
    UniqueConstraint('client_id', 'tenant_id', 'index_name', 'source_id', 'position'),
    schema='cap_knowledge')
Index('ix_knowledge_text', chunk_rows.c.text_vector, postgresql_using='gin')
Index('ix_knowledge_chunks_lexical', chunk_rows.c.lexical, postgresql_using='gin',
      postgresql_where=chunk_rows.c.lexical.is_not(None))
ingest_results = Table('ingest_results', metadata,
    Column('client_id', Text, primary_key=True), Column('tenant_id', Text, primary_key=True),
    Column('job_id', Text, primary_key=True), Column('index_name', Text, nullable=False),
    Column('pages_read', Integer, nullable=False), Column('pages_skipped', JSONB, nullable=False),
    Column('chunks', Integer, nullable=False), Column('tokens', Integer, nullable=False),
    Column('cost', JSONB, nullable=False), Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column('state', Text, nullable=False, server_default='legacy'),
    Column('owner_subject_id', Text), Column('run_id', Text), Column('selection', JSONB),
    Column('attempt_ids', JSONB, nullable=False, server_default='[]'),
    ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name'],
        ['cap_knowledge.indexes.client_id', 'cap_knowledge.indexes.tenant_id', 'cap_knowledge.indexes.name']),
    CheckConstraint("state IN ('legacy', 'selected', 'running', 'complete', 'partial', 'failed', 'unresolved')"),
    CheckConstraint("state = 'legacy' OR (owner_subject_id IS NOT NULL AND run_id IS NOT NULL AND selection IS NOT NULL)"),
    schema='cap_knowledge')
# The OCR job of one document source, at most one per source, written only here (design 8.1): `set_ocr_job` in the
# ingest's own transaction, `claim_ocr_job`, `finish_ocr_job` and `replace_after_ocr` by the host's OCR worker
# (hosts/knowledge_ocr.py). `document` is {"name": the display name, "blob": the original file's BlobRef fields}; `pages` the gate's
# choice, worst first ([{"page", "lang", "quality", "words"}]); `result` what the worker found. The row goes with its source (ON DELETE
# CASCADE: a removal or an erasure); a replaced source's row is rewritten or deleted by that ingest.
ocr_jobs = Table('ocr_jobs', metadata,
    Column('client_id', Text, primary_key=True), Column('tenant_id', Text, primary_key=True),
    Column('index_name', Text, primary_key=True), Column('source_id', Text, primary_key=True),
    Column('workspace_id', Text), Column('content_sha256', Text, nullable=False),
    Column('document', JSONB, nullable=False), Column('pages', JSONB, nullable=False),
    Column('state', Text, nullable=False, server_default='pending'), Column('reason', Text),
    Column('attempts', Integer, nullable=False, server_default='0'),
    Column('not_before', DateTime(timezone=True)), Column('lease_until', DateTime(timezone=True)),
    Column('result', JSONB),
    Column('created_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column('updated_at', DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(['client_id', 'tenant_id', 'index_name', 'source_id'],
        ['cap_knowledge.sources.client_id', 'cap_knowledge.sources.tenant_id', 'cap_knowledge.sources.index_name',
         'cap_knowledge.sources.source_id'], name='fk_knowledge_ocr_jobs_source', ondelete='CASCADE'),
    CheckConstraint("state IN ('pending', 'running', 'done', 'failed', 'skipped')", name='ck_knowledge_ocr_state'),
    CheckConstraint('attempts >= 0', name='ck_knowledge_ocr_attempts'),
    CheckConstraint("jsonb_typeof(pages) = 'array' AND jsonb_typeof(document) = 'object'", name='ck_knowledge_ocr_json'),
    schema='cap_knowledge')
Index('ix_knowledge_ocr_jobs_state', ocr_jobs.c.client_id, ocr_jobs.c.state, ocr_jobs.c.created_at)
OCR_STATES = ('pending', 'running', 'done', 'failed', 'skipped')


@dataclass(frozen=True)
class KnowledgeChunk:
    id: str
    text: str
    embedding: object
    # R1: the tsvector literal of the analyzer's terms (lexical.lexical_literal). None: `replace_source` computes it, off the
    # event loop, so every writer (ingest, `knowledge load`, the tests) stores one.
    lexical: str | None = None
    # R4: where the chunk sits in its source's cleaned text (ingest.StructuredChunk): section id, half-open span, 1-based pages. All
    # None for a chunk that was not cut by section (a CSV, a web page, a fallback, an export that predates them).
    section_id: str | None = None
    start_char: int | None = None
    end_char: int | None = None
    page_from: int | None = None
    page_to: int | None = None


# R1: which keyword channel a retriever runs. 'legacy' is today's websearch_to_tsquery over `text_vector` ranked by
# ts_rank_cd, byte for byte. 'bm25' is BM25 over `chunks.lexical`. The host binds 'bm25' only for a spec that asks for it (R6);
# every hand-written rebuild of a retriever must pass the choice on (tests/capabilities/test_knowledge_lexical_pg.py scans for it).
KEYWORD_LEGACY = 'legacy'
KEYWORD_BM25 = 'bm25'
KEYWORDS = (KEYWORD_LEGACY, KEYWORD_BM25)

# The RRF weights of (dense, keyword), by keyword channel (REFERENCE-PARAMETERS "Knowledge keyword search", k 60 and x4 candidates
# for both). The legacy channel keeps 's 0.7 / 0.3 byte for byte, so a live agent's ranking does not change. NET-NEW for 'bm25':
# 0.5 / 0.5, measured with the production embedder (text-embedding-3-small) on the first customer's 8 Persian documents: 0.698 against
# 0.642 of whole questions found in the top 5, and 0.868 against 0.774 for an agent's short queries to one document (rag-rnd q1 logs).
FUSION_WEIGHTS = {KEYWORD_LEGACY: (.7, .3), KEYWORD_BM25: (.5, .5)}

# OBSERVED (Lucene's BM25Similarity defaults; REFERENCE-PARAMETERS "Knowledge keyword search").
BM25_K1 = 1.2
BM25_B = 0.75


def check_keyword(keyword):
    """The keyword channel name, or a ValueError: a typo must not silently fall back to the other channel."""
    if type(keyword) is not str or keyword not in KEYWORDS:
        raise ValueError(f'knowledge keyword channel must be one of {KEYWORDS}')
    return keyword


def bm25_statement(base, limit):
    """R1 / agentic-rag spec 4.1: BM25 over `chunks.lexical`, in ONE statement; bind `query` (a tsquery text built by
    `lexical.tsquery_text`) and `terms` (the same terms as an array). Core SQL, so the schema translate map applies.

    `base` is the caller's scope predicates (tenant, index, model, dimensions and the Readable subquery): N, the average
    length and every document frequency are counted over exactly those rows that hold a `lexical`, never over other
    tenants', workspaces' or unlisted sources' rows (idf from them would leak what they hold and skew the scores).

    score = sum over query terms of idf * tf (k1 + 1) / (tf + k1 (1 - b + b dl / avgdl)),
    idf = ln(1 + (N - df + 0.5) / (df + 0.5)); tf = the lexeme's position count in the chunk (at most 256, Postgres's cap);
    dl = length(lexical), the number of DISTINCT lexemes in the chunk (as the spec's probe measured), avgdl its mean over the
    scope. df is the number of scoped chunks holding the term, counted from the matching rows themselves (a window over the
    unnested lexemes), so no second pass over the table is needed. Ties break on chunk_id.
    Adapted from tools/rag_probes/sql_bm25.py (feature/agentic-rag), our own probe, with the statistics scoped."""
    held = chunk_rows.c.lexical.is_not(None)
    terms = bindparam('terms', type_=ARRAY(Text))
    # Only the query terms' entries are unnested: setweight(.., 'A', terms) marks exactly those lexemes (a term the chunk lacks is
    # ignored) and ts_filter keeps only the marked ones, positions intact, so a 231-lexeme chunk yields at most len(terms) rows
    # instead of 231 (measured 3x faster at 20,000 chunks, same scores to the last bit).
    narrowed = func.ts_filter(func.setweight(chunk_rows.c.lexical, literal_column("'A'"), terms), literal_column("'{a}'"))
    unnested = func.unnest(narrowed).table_valued('lexeme', 'positions').lateral()
    stats = select(func.count().cast(Float).label('n'), func.avg(func.length(chunk_rows.c.lexical)).cast(Float).label('avgdl')
                   ).where(*base, held).cte('stats')
    # tf and dl are computed here, per matched (chunk, term), so the window below sorts only (chunk_id, term, tf, dl) and never
    # the chunk's whole `lexical` (width ~1.4 kB: it spilled to disk). MATERIALIZED pins that: the planner may not push the window's
    # sort below this step. Same rows as before: the readable scope's, non-NULL.
    matched = select(chunk_rows.c.chunk_id, unnested.c.lexeme.label('term'),
                     func.coalesce(func.array_length(unnested.c.positions, 1), 1).cast(Float).label('tf'),
                     func.length(chunk_rows.c.lexical).cast(Float).label('dl')
                     ).select_from(chunk_rows).join(unnested, true()).where(*base, held,
        chunk_rows.c.lexical.op('@@')(cast(bindparam('query', type_=Text), TSQUERY)),
        unnested.c.lexeme == any_(terms)).cte('matched').prefix_with('MATERIALIZED')
    hits = select(matched.c.chunk_id, matched.c.term, matched.c.tf, matched.c.dl,
                  func.count().over(partition_by=matched.c.term).cast(Float).label('df')).cte('hits')
    score = func.sum(func.ln(1 + (stats.c.n - hits.c.df + .5) / (hits.c.df + .5))
                     * hits.c.tf * (BM25_K1 + 1) / (hits.c.tf + BM25_K1 * (1 - BM25_B + BM25_B * hits.c.dl / stats.c.avgdl)))
    return select(hits.c.chunk_id, score.label('score')).select_from(hits.join(stats, true())
        ).group_by(hits.c.chunk_id).order_by(score.desc(), hits.c.chunk_id).limit(limit)


SOURCE_READY, SOURCE_NO_TEXT = 'ready', 'no-text'   # `sources.status` (0018's column, default 'ready'); no migration
SOURCE_STATUSES = (SOURCE_READY, SOURCE_NO_TEXT)
_KEEP = object()   # replace_source's default `summary`: keep the stored one while the content hash is the same
COPY_BATCH = 500   # NET-NEW: rows per statement while importing a copied index; small enough for one prepared batch, large enough to stay quick
MAX_OWN_SOURCES = 1000   # the export's per-index source bound (client_export_knowledge.MAX_SOURCES)

# residue marker that 0037 gives a legacy source some job named but no single workspace is proved to own. It never
# equals a workspace id or NULL, so no search reads it; erasure still finds it through the jobs that named it.
UNPROVED_WORKSPACE = ''


def selected_source_id(selection, source):
    """The store key of one source a job selection names, or None for a malformed selection.

    A selection the host made for a workspace run carries that workspace (hosts/knowledge.py `_select`), so the same
    page ingested in two workspaces of one tenant is two sources, never one row the second ingest would take over. A
    selection without a workspace (made before 0037, or outside any workspace) keeps the original key,
    sha256(kind + ':' + source). Every reader of job selections (the ingest writer, `owned_chunk`, the export and the
    erasure census) uses this one function."""
    if not isinstance(selection, dict) or not isinstance(selection.get('kind'), str) or not isinstance(source, str):
        return None
    workspace = selection.get('workspace_id')
    if workspace is not None and (not isinstance(workspace, str) or not workspace):
        return None
    key = selection['kind'] + ':' + source
    return hashlib.sha256((key if workspace is None else workspace + '\n' + key).encode()).hexdigest()


@dataclass(frozen=True)
class Readable:
    """What one search may read: the caller's workspace (None: only sources ingested outside any workspace) and,
    when given, only these source ids of it. Built by the trusted host (hosts/knowledge_scope), never by a model."""
    workspace_id: str | None
    source_ids: tuple[str, ...] | None = None

    def __post_init__(self):
        if self.workspace_id is not None and (type(self.workspace_id) is not str or not self.workspace_id):
            raise ValueError('a knowledge read names a verified workspace or none')   # never the residue marker


def _readable_sources(scope, index, readable):
    """The source ids of `index` this search may read, as a subquery inside the same scoped statement."""
    found = select(sources.c.source_id).where(*_scope(sources, scope), sources.c.index_name == index,
        sources.c.workspace_id.is_not_distinct_from(readable.workspace_id))
    if readable.source_ids is not None:
        found = found.where(sources.c.source_id.in_(readable.source_ids))
    return found


def _scope(table, scope):
    if not isinstance(scope, TenantScope):
        raise TypeError('knowledge requires a TenantScope')
    return table.c.client_id == scope.client_id, table.c.tenant_id == scope.tenant_id


def _checked_vector(value, model_id, dimensions):
    if (value.model_id != model_id or value.dimensions != dimensions
            or len(value.vector) != dimensions):
        raise ValueError('index embedding model or dimensions differ; re-embed a new index')
    if (any(type(v) not in (int, float) or not math.isfinite(v) for v in value.vector)
            or not any(value.vector)):
        raise ValueError('embedding must be a finite nonzero vector')
    return tuple(value.vector)


class KnowledgeStore:
    """Internal capability-owned persistence, scoped on every operation (I4)."""
    def __init__(self, engine):
        self.engine = engine

    async def create_index(self, name, *, scope, model_id, dimensions):
        if not name or not model_id or type(dimensions) is not int or dimensions < 1:
            raise ValueError('index requires a name, model and positive dimensions')
        if dimensions not in SUPPORTED_DIMENSIONS:
            raise ValueError('embedding dimensions require a forward migration; supported: 768, 1024, 1536')
        async with self.engine.begin() as conn:
            await conn.execute(pg_insert(indexes).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
                name=name, model_id=model_id, dimensions=dimensions).on_conflict_do_nothing())
            row = (await conn.execute(select(indexes).where(*_scope(indexes, scope), indexes.c.name == name))).mappings().one()
            if (row['model_id'], row['dimensions']) != (model_id, dimensions):
                raise ValueError('index embedding model or dimensions differ; re-embed a new index')

    @asynccontextmanager
    async def _connection(self, connection):
        if connection is not None:
            yield connection
        else:
            async with self.engine.begin() as conn:
                yield conn

    async def index(self, name, *, scope, connection=None):
        async with self._connection(connection) as conn:
            return (await conn.execute(select(indexes).where(*_scope(indexes, scope),
                indexes.c.name == name))).mappings().one()

    async def source_hash(self, index, source_id, *, scope):
        async with self.engine.connect() as conn:
            return (await conn.execute(select(sources.c.content_sha256).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.source_id == source_id))).scalar_one_or_none()

    async def first_chunk_id(self, index, source_id, *, scope):
        """The id of the source's first chunk, or None: which text form it was chunked under (text_normal.chunk_id)."""
        async with self.engine.connect() as conn:
            return (await conn.execute(select(chunk_rows.c.chunk_id).where(*_scope(chunk_rows, scope),
                chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id,
                chunk_rows.c.position == 1))).scalar_one_or_none()

    async def job(self, job_id, *, scope, owner_subject_id, run_id):
        async with self.engine.connect() as conn:
            row = (await conn.execute(select(ingest_results).where(*_scope(ingest_results, scope),
                ingest_results.c.job_id == job_id, ingest_results.c.owner_subject_id == owner_subject_id,
                ingest_results.c.run_id == run_id))).mappings().first()
            return None if row is None else dict(row)

    async def blueprint_jobs(self, *, scope, owner_subject_id, run_ids, index_names, include_removals=False):
        """05.26 owned selections; the caller first proves each run's workspace.

        P70: a removal selection (`kind` 'remove') is not a reading: the Knowledge tile, the cards and the digest of the latest
        ingest never see it. Only the designer's pending-selection reader asks for them (`include_removals`)."""
        if not run_ids or not index_names:
            return []
        async with self.engine.connect() as conn:
            found = select(ingest_results,
                indexes.c.model_id.label('current_model_id'), indexes.c.dimensions.label('current_dimensions')
                ).join(indexes, (indexes.c.client_id == ingest_results.c.client_id)
                    & (indexes.c.tenant_id == ingest_results.c.tenant_id)
                    & (indexes.c.name == ingest_results.c.index_name)
                ).where(*_scope(ingest_results, scope), ingest_results.c.owner_subject_id == owner_subject_id,
                    ingest_results.c.run_id.in_(run_ids), ingest_results.c.index_name.in_(index_names))
            if not include_removals:
                found = found.where(ingest_results.c.selection['kind'].astext.is_distinct_from('remove'))
            rows = (await conn.execute(found.order_by(ingest_results.c.created_at.desc(),
                ingest_results.c.job_id))).mappings().all()
            return [dict(row) for row in rows]

    async def start_job(self, index, job_id, *, scope, cost, owner_subject_id, run_id, selection):
        async with self.engine.begin() as conn:
            result = await conn.execute(pg_insert(ingest_results).values(client_id=scope.client_id,
                tenant_id=scope.tenant_id, index_name=index, job_id=job_id, pages_read=0,
                pages_skipped=[], chunks=0, tokens=0, cost=cost, state='selected', owner_subject_id=owner_subject_id,
                run_id=run_id, selection=selection, attempt_ids=[]).on_conflict_do_nothing())
            return result.rowcount == 1

    async def finish_job(self, job_id, *, scope, owner_subject_id, run_id, pages_read, pages_skipped,
                         chunks, tokens, cost, state, attempt_ids):
        async with self.engine.begin() as conn:
            await conn.execute(update(ingest_results).where(*_scope(ingest_results, scope),
                ingest_results.c.job_id == job_id, ingest_results.c.owner_subject_id == owner_subject_id,
                ingest_results.c.run_id == run_id, ingest_results.c.state == 'running'
                ).values(pages_read=pages_read, pages_skipped=pages_skipped, chunks=chunks, tokens=tokens,
                    cost=cost, state=state, attempt_ids=list(attempt_ids)))

    async def claim_job(self, job_id, *, scope, owner_subject_id, run_id):
        async with self.engine.begin() as conn:
            result = await conn.execute(update(ingest_results).where(*_scope(ingest_results, scope),
                ingest_results.c.job_id == job_id, ingest_results.c.owner_subject_id == owner_subject_id,
                ingest_results.c.run_id == run_id, ingest_results.c.state == 'selected'
                ).values(state='running', cost={'amount': None, 'usage_complete': False}))
            return result.rowcount == 1

    async def checkpoint_attempts(self, job_id, *, scope, owner_subject_id, run_id, attempt_ids):
        async with self.engine.begin() as conn:
            result = await conn.execute(update(ingest_results).where(*_scope(ingest_results, scope),
                ingest_results.c.job_id == job_id, ingest_results.c.owner_subject_id == owner_subject_id,
                ingest_results.c.run_id == run_id, ingest_results.c.state == 'running'
                ).values(attempt_ids=list(attempt_ids)))
            if result.rowcount != 1:
                raise ValueError('knowledge job is no longer running')

    async def replace_source(self, index, source_id, *, scope, kind, source, content_sha256, chunks,
                             connection=None, workspace_id=None, must_exist=False, anatomy=None, summary=_KEEP, status=SOURCE_READY):
        """Write `source_id` with exactly `chunks`: the old chunks are deleted and the new inserted in the caller's one
        transaction, so a reader sees the old content or the new, never neither or both, and a failure leaves the old.

        P70 `must_exist`: a replacement of a named source that is already there (same index, tenant and workspace); a source
        that is not, or that is another workspace's, is refused and nothing is created or taken over. Benchmark: none found
        (hermes-agent@0a374d16 tools/memory_tool_store.py:MemoryStore._edit replaces an entry in one locked read-modify-write
        the same way); this is the existing delete-then-insert under the index row lock, kept whole.

        R4 `anatomy`: the document's anatomy (a JSON-able dict, or None), written to `sources.anatomy` in the same transaction as the
        chunks and replaced or CLEARED by every call, so an anatomy never outlives the content it describes. The caller bounds and
        scans it; this is the only writer of the column (design 8.1: one writer per table).

        Issue #80 `summary`: by default (`_KEEP`) the source's AI summary stays only while the content hash is the same; a record given here
        (a delivered project's loaded export) is written as it is; None clears it.

        `status`: `ready`, or `no-text` for a source the ingest read and found no real text in (a scan, kept so OCR can read it);
        written by every call, so an OCR rewrite of the text (`replace_after_ocr`) makes the source ready. Every reader of sources that
        lists, pins, exports or copies them reads only `ready` ones."""
        if status not in SOURCE_STATUSES:
            raise ValueError('knowledge source status is ready or no-text')
        # R1: the analysis is CPU work. A writer that already computed it (hosts/knowledge.py:_publish does, in its own
        # thread step, before it takes any lock) passes `lexical`; any other writer gets it here, still off the loop, before
        # this call touches the database.
        chunks = list(chunks)
        missing = [n for n, chunk in enumerate(chunks) if chunk.lexical is None]
        if missing:
            for n, literal in zip(missing, await asyncio.to_thread(lexical_literals, [chunks[n].text for n in missing])):
                chunks[n] = replace(chunks[n], lexical=literal)
        async with self._connection(connection) as conn:
            row = (await conn.execute(select(indexes).where(*_scope(indexes, scope),
                indexes.c.name == index).with_for_update())).mappings().one()
            vectors = [_checked_vector(chunk.embedding, row['model_id'], row['dimensions']) for chunk in chunks]
            # A source stays in the workspace it was ingested in. The index row lock above serializes every
            # writer of this index, so this read cannot race another replace.
            held = (await conn.execute(select(sources.c.workspace_id).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.source_id == source_id))).first()
            if held is not None and held[0] != workspace_id:
                raise ValueError('knowledge source belongs to another workspace')
            if must_exist and held is None:
                raise ValueError('knowledge source is unknown')
            await conn.execute(delete(chunk_rows).where(*_scope(chunk_rows, scope),
                chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id))
            await conn.execute(pg_insert(sources).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
                index_name=index, source_id=source_id, kind=kind, source=source, content_sha256=content_sha256,
                workspace_id=workspace_id, anatomy=anatomy, status=status,
                summary=None if summary is _KEEP else summary).on_conflict_do_update(index_elements=[sources.c.client_id,
                    sources.c.tenant_id, sources.c.index_name, sources.c.source_id], set_=dict(kind=kind, source=source,
                    content_sha256=content_sha256, fetched_at=func.now(), anatomy=anatomy, status=status,
                    # 0055: a summary belongs to one content hash: kept when the text is the same (an OCR rewrite, a re-chunk), gone
                    # when it changed (`sources.c.summary` here is the row's value before this write)
                    summary=case((sources.c.content_sha256 == content_sha256, sources.c.summary), else_=None) if summary is _KEEP else summary)))
            for position, (chunk, vector) in enumerate(zip(chunks, vectors), 1):
                await conn.execute(insert(chunk_rows).values(client_id=scope.client_id,
                    tenant_id=scope.tenant_id, index_name=index, chunk_id=chunk.id, source_id=source_id,
                    position=position, total=len(chunks), text=chunk.text, model_id=row['model_id'],
                    dimensions=row['dimensions'], embedding=vector, lexical=cast(chunk.lexical, TSVECTOR),
                    section_id=chunk.section_id, start_char=chunk.start_char, end_char=chunk.end_char,
                    page_from=chunk.page_from, page_to=chunk.page_to))

    async def import_copied(self, index, *, scope, model_id, dimensions, rows, chunks, jobs, connection):
        """Issue #111 (spec copy-agent section 1): write one index's copied knowledge on the caller's connection, every value exactly as
        given. Only `hosts/agent_copy.py` calls this, inside its target unit: no embedding, no analysis. `lexical` stays NULL where the
        source's was NULL, so this never goes through `replace_source`, whose analysis would fill it and change the copy's retrieval.

        The index row is locked first (FOR UPDATE), as every writer of an index does; an index pinned to another (model, dimensions)
        refuses. `rows` are source row dicts, `chunks` is an async iterable of chunk row dicts (the embedding and lexical as their pgvector and
        tsvector text forms), `jobs` are ready ingest_results rows. A source that already exists refuses (new ids are unique per copy).
        Returns the number of chunk rows written."""
        await connection.execute(pg_insert(indexes).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
            name=index, model_id=model_id, dimensions=dimensions).on_conflict_do_nothing())
        pinned = (await connection.execute(select(indexes).where(*_scope(indexes, scope), indexes.c.name == index)
            .with_for_update())).mappings().one()
        if (pinned['model_id'], pinned['dimensions']) != (model_id, dimensions):
            raise ValueError('knowledge index is pinned to another embedding model')
        for row in rows:
            await connection.execute(insert(sources).values(client_id=scope.client_id, tenant_id=scope.tenant_id, index_name=index, **row))
        statement = insert(chunk_rows).values(client_id=scope.client_id, tenant_id=scope.tenant_id, index_name=index,
            model_id=model_id, dimensions=dimensions, chunk_id=bindparam('chunk_id'), source_id=bindparam('source_id'),
            position=bindparam('position'), total=bindparam('total'), text=bindparam('text'),
            embedding=cast(bindparam('embedding', type_=Text), Vector()), lexical=cast(bindparam('lexical', type_=Text), TSVECTOR),
            section_id=bindparam('section_id'), start_char=bindparam('start_char'), end_char=bindparam('end_char'),
            page_from=bindparam('page_from'), page_to=bindparam('page_to'))
        written = 0
        batch = []
        async def flush():
            nonlocal batch
            if batch:
                await connection.execute(statement, batch)
                batch = []
        async for chunk in chunks:
            batch.append(chunk)
            written += 1
            if len(batch) >= COPY_BATCH:
                await flush()
        await flush()
        for job in jobs:
            await connection.execute(insert(ingest_results).values(client_id=scope.client_id, tenant_id=scope.tenant_id, **job))
        return written

    async def own_sources(self, index, *, scope, workspace_id, connection=None):
        """P70: the sources of `index` in the caller's tenant and workspace (None: ingested outside any workspace), as dicts of
        source_id, kind, source, content_sha256, status, in name order. The caller's own, and nobody else's: the way the host
        finds what a client may replace or remove (a source with no text too)."""
        async with self._connection(connection) as conn:
            rows = (await conn.execute(select(sources.c.source_id, sources.c.kind, sources.c.source, sources.c.content_sha256,
                                              sources.c.status)
                .where(*_scope(sources, scope), sources.c.index_name == index,
                       sources.c.workspace_id.is_not_distinct_from(workspace_id))
                .order_by(sources.c.source, sources.c.source_id).limit(MAX_OWN_SOURCES))).mappings().all()
            return [dict(row) for row in rows]

    async def removed_by_client(self, index, source_ids, *, scope, workspace_id, connection=None):
        """{source id: name} of the sources among `source_ids` that the client removed from `index` in this workspace and that
        are not in it now: each has a complete `remove` job, which only `remove_source` finishes and only under the selection the
        host issued for the person's own confirmed request (`KnowledgeIngestion.select_removal`). A source uploaded again
        since (same name, same id) is in the index and is not returned. Read-only."""
        wanted = set(source_ids)
        if not wanted or workspace_id is None:
            return {}
        selection = ingest_results.c.selection
        async with self._connection(connection) as conn:
            jobs = (await conn.execute(select(selection).where(*_scope(ingest_results, scope),
                ingest_results.c.index_name == index, ingest_results.c.state == 'complete',
                selection['kind'].astext == 'remove', selection['workspace_id'].astext == workspace_id)
                .order_by(ingest_results.c.created_at))).scalars().all()
            removed = {source_id: str(choice.get('source_name') or source_id) for choice in jobs
                       for source_id in choice.get('sources') or () if source_id in wanted}
            if not removed:
                return {}
            present = set((await conn.execute(select(sources.c.source_id).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.source_id.in_(sorted(removed)),
                sources.c.workspace_id.is_not_distinct_from(workspace_id)))).scalars().all())
        return {source_id: name for source_id, name in removed.items() if source_id not in present}

    # -- Issue #80, AR.7: the document's AI summary (sources.summary above; hosts/knowledge_summary.py) ---------------------------

    async def claim_summary(self, index, source_id, *, scope, workspace_id, content_sha256, model, now, max_tries):
        """The ONE place a summary call is allowed to start: record `attempted` BEFORE the call, under the source row's lock, and say
        whether this caller may make it. A call is made once per content hash (AR.7):

        - `done`: never again (a re-upload of the same file makes no call);
        - `attempted`: a call was started and its end was never recorded (a crash, a stop): its outcome is unknown, so it is not
          replayed blindly (I7); the document keeps its code-built card;
        - `failed`: tried again by an explicit re-upload, at most `max_tries` calls in all for this content;
        - none: the first call.

        False (and nothing written) when the source is not there as a document of this workspace holding exactly `content_sha256`
        (replaced, removed or moved meanwhile)."""
        async with self.engine.begin() as conn:
            row = (await conn.execute(select(sources.c.summary, sources.c.content_sha256, sources.c.kind).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.source_id == source_id,
                sources.c.workspace_id.is_not_distinct_from(workspace_id)).with_for_update())).first()
            if row is None or row[1] != content_sha256 or row[2] != 'document':
                return False
            held = row[0] if isinstance(row[0], dict) and row[0].get('sha') == content_sha256 else {}
            tries = held.get('tries') if type(held.get('tries')) is int else 0
            if held.get('state') in ('done', 'attempted') or tries >= max_tries:
                return False
            await conn.execute(update(sources).where(*_scope(sources, scope), sources.c.index_name == index,
                sources.c.source_id == source_id).values(summary={'state': 'attempted', 'sha': content_sha256, 'tries': tries + 1,
                'model': model, 'at': now}))
            return True

    async def summary_open(self, index, source_id, *, scope, content_sha256, max_tries):
        """Whether `claim_summary` could allow a call for this source's CURRENT content now (a read, no lock: only a cheap test before the
        sample is made; `claim_summary` is the authority)."""
        async with self.engine.connect() as conn:
            row = (await conn.execute(select(sources.c.summary, sources.c.content_sha256, sources.c.kind).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.source_id == source_id))).first()
        if row is None or row[1] != content_sha256 or row[2] != 'document':
            return False
        held = row[0] if isinstance(row[0], dict) and row[0].get('sha') == content_sha256 else {}
        tries = held.get('tries') if type(held.get('tries')) is int else 0
        return held.get('state') not in ('done', 'attempted') and tries < max_tries

    async def finish_summary(self, index, source_id, *, scope, workspace_id, content_sha256, state, record, refund=False):
        """The end of the call `claim_summary` allowed: `record` (the model's text or the reason, the attempt and the usage) with `state`
        `done` or `failed`, only while the source still holds this content and its summary is still this claim's `attempted`. A source
        replaced or removed since writes nothing (its new content has its own summary, or none). `refund` gives the try back (the run's limits
        refused the call before anything was sent, so it must not use up one of the document's tries). Returns whether it was written."""
        if state not in ('done', 'failed'):
            raise ValueError('a summary ends done or failed')
        async with self.engine.begin() as conn:
            row = (await conn.execute(select(sources.c.summary, sources.c.content_sha256).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.source_id == source_id,
                sources.c.workspace_id.is_not_distinct_from(workspace_id)).with_for_update())).first()
            if (row is None or row[1] != content_sha256 or not isinstance(row[0], dict)
                    or row[0].get('state') != 'attempted' or row[0].get('sha') != content_sha256):
                return False
            await conn.execute(update(sources).where(*_scope(sources, scope), sources.c.index_name == index,
                sources.c.source_id == source_id).values(summary={**row[0], **record, 'state': state, 'sha': content_sha256,
                **({'tries': max(0, row[0].get('tries', 1) - 1)} if refund else {})}))
            return True

    async def source_summaries(self, index, *, scope, workspace_id, connection=None):
        """{source_id: summary} of the caller's own sources of `index` in `workspace_id` that have one (the raw JSON object)."""
        async with self._connection(connection) as conn:
            rows = (await conn.execute(select(sources.c.source_id, sources.c.summary).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.workspace_id.is_not_distinct_from(workspace_id),
                sources.c.summary.is_not(None)).limit(MAX_OWN_SOURCES))).all()
            return {source_id: summary for source_id, summary in rows}

    async def source_status(self, index, source_id, *, scope):
        """The stored `status` of one source of the caller's tenant, or None when there is none."""
        async with self.engine.connect() as conn:
            return (await conn.execute(select(sources.c.status).where(*_scope(sources, scope), sources.c.index_name == index,
                sources.c.source_id == source_id))).scalar_one_or_none()

    async def ocr_states(self, index, *, scope, workspace_id):
        """{source_id: (state, reason)} of the OCR jobs of the caller's own sources of `index` in `workspace_id` (Studio's list)."""
        async with self.engine.connect() as conn:
            rows = (await conn.execute(select(ocr_jobs.c.source_id, ocr_jobs.c.state, ocr_jobs.c.reason).where(
                *_scope(ocr_jobs, scope), ocr_jobs.c.index_name == index,
                ocr_jobs.c.workspace_id.is_not_distinct_from(workspace_id)).limit(MAX_OWN_SOURCES))).all()
        return {source_id: (state, reason) for source_id, state, reason in rows}

    async def source_text(self, index, source_id, *, scope, workspace_id):
        """What the agent reads of one of the caller's own sources (its tenant and workspace), or None: the source row (kind,
        name, status, anatomy), its chunks in reading order and its OCR job of the current content (state, reason, result). A read only;
        nothing is written. Bounded by what one upload can hold (attachment_conversion.MAX_OUTPUT_BYTES)."""
        async with self.engine.connect() as conn:
            row = (await conn.execute(select(sources.c.source_id, sources.c.kind, sources.c.source, sources.c.status,
                                             sources.c.content_sha256, sources.c.anatomy).where(
                *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id == source_id,
                sources.c.workspace_id.is_not_distinct_from(workspace_id)))).mappings().first()
            if row is None:
                return None
            chunks = (await conn.execute(select(chunk_rows.c.position, chunk_rows.c.text, chunk_rows.c.section_id,
                chunk_rows.c.start_char, chunk_rows.c.end_char, chunk_rows.c.page_from, chunk_rows.c.page_to).where(
                *_scope(chunk_rows, scope), chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id)
                .order_by(chunk_rows.c.position))).mappings().all()
            ocr = (await conn.execute(select(ocr_jobs.c.state, ocr_jobs.c.reason, ocr_jobs.c.result).where(
                *_scope(ocr_jobs, scope), ocr_jobs.c.index_name == index, ocr_jobs.c.source_id == source_id,
                ocr_jobs.c.content_sha256 == row['content_sha256']))).mappings().first()
        return {**dict(row), 'chunks': [dict(chunk) for chunk in chunks], 'ocr': None if ocr is None else dict(ocr)}

    async def remove_source(self, index, source_id, *, scope, workspace_id, connection=None):
        """P70: delete one own source and every chunk of it in the caller's transaction; the number of chunks removed.

        Own means the caller's tenant, index and workspace: a source of another workspace, another tenant or another
        index, or one that is not there, is unknown and nothing is touched (None). The index row is locked FOR UPDATE, as
        replace_source and the erasure custodian do, so no writer interleaves with the deletes."""
        async with self._connection(connection) as conn:
            if (await conn.execute(select(indexes.c.name).where(*_scope(indexes, scope), indexes.c.name == index)
                    .with_for_update())).first() is None:
                return None
            held = (await conn.execute(select(sources.c.source_id).where(*_scope(sources, scope),
                sources.c.index_name == index, sources.c.source_id == source_id,
                sources.c.workspace_id.is_not_distinct_from(workspace_id)))).first()
            if held is None:
                return None
            removed = (await conn.execute(delete(chunk_rows).where(*_scope(chunk_rows, scope),
                chunk_rows.c.index_name == index, chunk_rows.c.source_id == source_id))).rowcount
            await conn.execute(delete(sources).where(*_scope(sources, scope), sources.c.index_name == index,
                sources.c.source_id == source_id))
            return removed

    # -- OCR jobs (hosts/knowledge_ocr.py; ocr_jobs above) ------------------------------------------------------------------------

    @staticmethod
    def _ocr_key(scope, index, source_id):
        return (*_scope(ocr_jobs, scope), ocr_jobs.c.index_name == index, ocr_jobs.c.source_id == source_id)

    async def set_ocr_job(self, index, source_id, *, scope, workspace_id, content_sha256, document, pages, reason=None,
                          connection=None):
        """The ingest's record of the pages of `source_id` its OCR gate chose, in the caller's transaction (the one that wrote the
        source's chunks): a pending job for this content, or with no pages no job at all (a job of older content is deleted).
        Returns whether a job is pending now."""
        key = self._ocr_key(scope, index, source_id)
        async with self._connection(connection) as conn:
            if not pages:
                await conn.execute(delete(ocr_jobs).where(*key))
                return False
            values = dict(workspace_id=workspace_id, content_sha256=content_sha256, document=document, pages=list(pages),
                          state='pending', reason=reason, attempts=0, not_before=None, lease_until=None, result=None,
                          updated_at=func.now())
            await conn.execute(pg_insert(ocr_jobs).values(client_id=scope.client_id, tenant_id=scope.tenant_id, index_name=index,
                source_id=source_id, **values).on_conflict_do_update(index_elements=[ocr_jobs.c.client_id, ocr_jobs.c.tenant_id,
                    ocr_jobs.c.index_name, ocr_jobs.c.source_id], set_={**values, 'created_at': func.now()}))
            return True

    async def add_missing_ocr_job(self, index, source_id, *, scope, workspace_id, content_sha256, document, pages, reason=None,
                                  connection=None):
        """Issue #80, gap 1: the same file uploaded again. A source that holds exactly this content (hash, as a document, in this
        workspace) and has NO job row gets a pending job for `pages`; a job that FAILED is started again (state pending, attempts 0, the
        fresh pages): the person uploaded the same file on purpose, once per upload, and the worker's own bounds (MAX_ATTEMPTS tries, a
        wait between them, local OCR, the operator's embedding budget) end it again; nothing retries by itself. A job that is pending,
        running, done or skipped is left exactly as it is. Chunks and the source row are never touched.

        The index row is locked FOR UPDATE first, as `replace_source`, `remove_source` and `replace_after_ocr` do, so a replacement or a
        removal of the source cannot interleave (a removed source has no row to select, so no foreign-key error). Returns whether a job
        was added or restarted."""
        if not pages:
            return False
        chosen = select(sources.c.client_id, sources.c.tenant_id, sources.c.index_name, sources.c.source_id,
                        literal(workspace_id, Text), literal(content_sha256, Text), literal(document, JSONB), literal(list(pages), JSONB),
                        literal('pending', Text), literal(reason, Text)).where(
            *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id == source_id,
            sources.c.content_sha256 == content_sha256, sources.c.kind == 'document',
            sources.c.workspace_id.is_not_distinct_from(workspace_id))
        insert_job = pg_insert(ocr_jobs)
        statement = insert_job.from_select(
            ['client_id', 'tenant_id', 'index_name', 'source_id', 'workspace_id', 'content_sha256', 'document', 'pages', 'state', 'reason'],
            chosen).on_conflict_do_update(
            index_elements=[ocr_jobs.c.client_id, ocr_jobs.c.tenant_id, ocr_jobs.c.index_name, ocr_jobs.c.source_id],
            set_=dict(workspace_id=insert_job.excluded.workspace_id, content_sha256=insert_job.excluded.content_sha256,
                      document=insert_job.excluded.document, pages=insert_job.excluded.pages, state='pending',
                      reason=insert_job.excluded.reason, attempts=0, not_before=None, lease_until=None, result=None,
                      created_at=func.now(), updated_at=func.now()),
            where=ocr_jobs.c.state == 'failed').returning(ocr_jobs.c.source_id)
        async with self._connection(connection) as conn:
            await conn.execute(select(indexes.c.name).where(*_scope(indexes, scope), indexes.c.name == index).with_for_update())
            return (await conn.execute(statement)).first() is not None

    async def ocr_done(self, index, source_id, *, scope, content_sha256):
        """Whether this content's OCR job of `source_id` is done (its text was replaced, or nothing better was found)."""
        async with self.engine.connect() as conn:
            return (await conn.execute(select(ocr_jobs.c.state).where(*self._ocr_key(scope, index, source_id),
                ocr_jobs.c.content_sha256 == content_sha256))).scalar_one_or_none() == 'done'

    async def mark_ocr_off(self, *, client_id):
        """This deployment runs no OCR: every job of its client that waits (or was left running by the last host) is pending with the
        reason `ocr-off`, its attempts untouched. The host calls it at start, when no worker can be running. Returns how many."""
        async with self.engine.begin() as conn:
            done = await conn.execute(update(ocr_jobs).where(ocr_jobs.c.client_id == client_id, ocr_jobs.c.state.in_(('pending', 'running')))
                .values(state='pending', reason='ocr-off', lease_until=None, not_before=None, updated_at=func.now()))
            return done.rowcount

    async def claim_ocr_job(self, *, client_id, lease_s):
        """One OCR job of this deployment's client to work on, or None: the oldest pending one whose wait is over, or a running one
        whose worker's lease ran out (a crash). It becomes 'running' under a lease of `lease_s` seconds and its attempt is counted;
        SKIP LOCKED, so two workers never take one job. The trusted host worker's only read across tenants; every later write names
        the job's own tenant, index, source, content hash and attempt."""
        now = func.now()
        due = select(ocr_jobs.c.client_id, ocr_jobs.c.tenant_id, ocr_jobs.c.index_name, ocr_jobs.c.source_id).where(
            ocr_jobs.c.client_id == client_id,
            ((ocr_jobs.c.state == 'pending') & (ocr_jobs.c.not_before.is_(None) | (ocr_jobs.c.not_before <= now)))
            | ((ocr_jobs.c.state == 'running') & (ocr_jobs.c.lease_until < now))
        ).order_by(ocr_jobs.c.created_at, ocr_jobs.c.source_id).limit(1).with_for_update(skip_locked=True)
        async with self.engine.begin() as conn:
            row = (await conn.execute(update(ocr_jobs).where(tuple_(ocr_jobs.c.client_id, ocr_jobs.c.tenant_id,
                ocr_jobs.c.index_name, ocr_jobs.c.source_id).in_(due)).values(state='running', attempts=ocr_jobs.c.attempts + 1,
                reason=None, lease_until=now + func.make_interval(0, 0, 0, 0, 0, 0, float(lease_s)), updated_at=now)
                .returning(*ocr_jobs.c))).mappings().first()
            return None if row is None else dict(row)

    async def finish_ocr_job(self, index, source_id, *, scope, content_sha256, attempts, state, reason, result=None,
                             retry_after_s=None, refund_attempt=False):
        """The worker's outcome of the job it claimed (`content_sha256` and `attempts` as claimed): 'done' (nothing better was found,
        so nothing is written), 'failed' or 'skipped' with a fixed reason word, or with `retry_after_s` back to 'pending' to be tried
        again after that wait. A job it no longer holds (deleted with its source, or written again by a newer ingest) is left alone.
        Returns whether the row was this claim's."""
        if state not in ('done', 'failed', 'skipped', 'pending') or (state == 'pending') != (retry_after_s is not None):
            raise ValueError('an OCR job ends done, failed or skipped, or waits pending for a retry')
        values = dict(state=state, reason=reason, result=result, lease_until=None, updated_at=func.now())
        if refund_attempt and state == 'pending':   # a host stop gave the claim back: the try is not counted (review M1)
            values['attempts'] = func.greatest(ocr_jobs.c.attempts - 1, 0)
        if retry_after_s is not None:
            values['not_before'] = func.now() + func.make_interval(0, 0, 0, 0, 0, 0, float(retry_after_s))
        async with self.engine.begin() as conn:
            done = await conn.execute(update(ocr_jobs).where(*self._ocr_key(scope, index, source_id),
                ocr_jobs.c.state == 'running', ocr_jobs.c.content_sha256 == content_sha256, ocr_jobs.c.attempts == attempts)
                .values(**values))
            return done.rowcount == 1

    async def renew_ocr_lease(self, index, source_id, *, scope, content_sha256, attempts, lease_s):
        """The worker still holds its claim (running, the same content hash and attempt): its lease is renewed and True; else False,
        and the worker stops (the source was replaced, removed or erased, and its job with it)."""
        async with self.engine.begin() as conn:
            renewed = await conn.execute(update(ocr_jobs).where(*self._ocr_key(scope, index, source_id),
                ocr_jobs.c.state == 'running', ocr_jobs.c.content_sha256 == content_sha256, ocr_jobs.c.attempts == attempts)
                .values(lease_until=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, float(lease_s)), updated_at=func.now()))
            return renewed.rowcount == 1

    async def replace_after_ocr(self, index, source_id, *, scope, workspace_id, content_sha256, attempts, title, chunks,
                                anatomy, result):
        """The OCR worker's one write of a source's new text, in ONE transaction: under the index row lock (`replace_source`'s, taken
        first), only while the source is still there as a document, in `workspace_id`, with `content_sha256`, and the job is
        still the one claimed (running, the same hash and attempt). Then `replace_source` (must_exist, the hash unchanged) and the job
        'done' with `result`. Returns 'done', or 'changed' when nothing was written (replaced, removed, moved or taken over meanwhile).
        The chunks carry their `lexical` already, so no analysis runs while the lock is held."""
        if any(chunk.lexical is None for chunk in chunks):
            raise ValueError('OCR chunks carry their keyword terms')
        async with self.engine.begin() as conn:
            await conn.execute(select(indexes.c.name).where(*_scope(indexes, scope), indexes.c.name == index).with_for_update())
            held = (await conn.execute(select(sources.c.content_sha256, sources.c.workspace_id, sources.c.kind).where(
                *_scope(sources, scope), sources.c.index_name == index, sources.c.source_id == source_id))).first()
            job = (await conn.execute(select(ocr_jobs.c.state, ocr_jobs.c.content_sha256, ocr_jobs.c.attempts).where(
                *self._ocr_key(scope, index, source_id)).with_for_update())).first()
            if (held is None or tuple(held) != (content_sha256, workspace_id, 'document') or job is None
                    or tuple(job) != ('running', content_sha256, attempts)):
                return 'changed'
            await self.replace_source(index, source_id, scope=scope, kind='document', source=title, content_sha256=content_sha256,
                chunks=chunks, connection=conn, workspace_id=workspace_id, must_exist=True, anatomy=anatomy)
            await conn.execute(update(ocr_jobs).where(*self._ocr_key(scope, index, source_id)).values(
                state='done', reason=None, result=result, lease_until=None, updated_at=func.now()))
            return 'done'

    async def read_chunks_for_reindex(self, index_name, *, scope, workspace_id=None):
        """Read all chunks of `index_name` (optionally filtered to `workspace_id`) for zero-downtime background
        re-embedding. Holds zero write locks while the caller embeds batches over the network."""
        stmt = (
            select(
                chunk_rows.c.chunk_id,
                chunk_rows.c.source_id,
                chunk_rows.c.position,
                chunk_rows.c.total,
                chunk_rows.c.text,
                cast(chunk_rows.c.lexical, Text).label('lexical_text'),
                chunk_rows.c.section_id,
                chunk_rows.c.start_char,
                chunk_rows.c.end_char,
                chunk_rows.c.page_from,
                chunk_rows.c.page_to,
            )
            .join(
                sources,
                (sources.c.client_id == chunk_rows.c.client_id)
                & (sources.c.tenant_id == chunk_rows.c.tenant_id)
                & (sources.c.index_name == chunk_rows.c.index_name)
                & (sources.c.source_id == chunk_rows.c.source_id),
            )
            .where(*_scope(chunk_rows, scope), chunk_rows.c.index_name == index_name)
            .order_by(chunk_rows.c.source_id, chunk_rows.c.position)
        )
        if workspace_id is not None:
            stmt = stmt.where(sources.c.workspace_id == workspace_id)
        async with self.engine.connect() as conn:
            idx_row = (
                await conn.execute(
                    select(indexes.c.model_id, indexes.c.dimensions).where(
                        *_scope(indexes, scope), indexes.c.name == index_name
                    )
                )
            ).mappings().first()
            if idx_row is None:
                return None, []
            rows = (await conn.execute(stmt)).mappings().all()
            return dict(idx_row), [dict(r) for r in rows]

    async def swap_index_embeddings(
        self,
        index_name,
        *,
        scope,
        target_model_id,
        target_dimensions,
        reembedded_rows,
    ):
        """Atomically update `(model_id, dimensions)` on `cap_knowledge.indexes` and swap pre-computed vectors into
        `cap_knowledge.chunks` in ONE fast transaction (`FOR UPDATE` on the index row). Preserves `sources` (`anatomy`,
        `summary`), `ocr_jobs`, `ingest_results`, `lexical`, and section/page coordinates with zero search downtime."""
        if target_dimensions not in SUPPORTED_DIMENSIONS:
            raise ValueError(f'target_dimensions must be one of {SUPPORTED_DIMENSIONS}')
        if not isinstance(target_model_id, str) or not target_model_id.strip():
            raise ValueError('target_model_id must be a non-empty string')
        for row in reembedded_rows:
            vec = row.get('embedding')
            if not isinstance(vec, (list, tuple)) or len(vec) != target_dimensions:
                raise ValueError('every re-embedded chunk vector must match target_dimensions')

        async with self.engine.begin() as conn:
            locked = (
                await conn.execute(
                    select(indexes.c.name)
                    .where(*_scope(indexes, scope), indexes.c.name == index_name)
                    .with_for_update()
                )
            ).first()
            if locked is None:
                raise ValueError(f'knowledge index {index_name!r} does not exist')
            await conn.execute(
                delete(chunk_rows).where(*_scope(chunk_rows, scope), chunk_rows.c.index_name == index_name)
            )
            await conn.execute(
                update(indexes)
                .where(*_scope(indexes, scope), indexes.c.name == index_name)
                .values(model_id=target_model_id.strip(), dimensions=target_dimensions)
            )
            if reembedded_rows:
                payloads = [
                    {
                        'client_id': scope.client_id,
                        'tenant_id': scope.tenant_id,
                        'index_name': index_name,
                        'chunk_id': row['chunk_id'],
                        'source_id': row['source_id'],
                        'position': row['position'],
                        'total': row['total'],
                        'text': row['text'],
                        'model_id': target_model_id.strip(),
                        'dimensions': target_dimensions,
                        'embedding': list(row['embedding']),
                        'lexical': cast(literal(row['lexical_text']), TSVECTOR) if row.get('lexical_text') else None,
                        'section_id': row.get('section_id'),
                        'start_char': row.get('start_char'),
                        'end_char': row.get('end_char'),
                        'page_from': row.get('page_from'),
                        'page_to': row.get('page_to'),
                    }
                    for row in reembedded_rows
                ]
                for item in payloads:
                    await conn.execute(insert(chunk_rows).values(**item))
        return len(reembedded_rows)

    async def owned_chunk(self, index, chunk_id, *, scope, owner_subject_id, run_ids, connection, lock=False):
        """04.96: one exact chunk, only of a source that this owner's workspace runs completely ingested.

        Read-only, on the caller's connection and scoped like every other read (I4). Index names are
        tenant-wide, so ownership is per source: the chunk's source must be one that a complete ingest
        job of this owner, run in the given workspace runs, selected (the source key hosts/knowledge.py
        _publish writes: `selected_source_id`). This is narrower than the index-level
        "any chunk of the index", and unlike blueprint._knowledge it takes any such complete job, not
        only the newest, and does not check model, skipped pages or usage.
        ``lock`` takes the index row FOR SHARE: replace_source takes it FOR UPDATE before it deletes
        chunks, so a held share keeps the read chunk unchanged until the caller's COMMIT.
        """
        if not run_ids:
            return None
        jobs = (await connection.execute(select(ingest_results.c.selection).where(*_scope(ingest_results, scope),
            ingest_results.c.index_name == index, ingest_results.c.owner_subject_id == owner_subject_id,
            ingest_results.c.run_id.in_(tuple(run_ids)), ingest_results.c.state == 'complete'))).scalars().all()
        selected = {selected_source_id(job, source)
                    for job in jobs if isinstance(job, dict) and isinstance(job.get('sources'), list)
                    for source in job['sources']} - {None}
        if not selected:
            return None
        if lock:
            # Lock order: callers hold the quality root (test-world copy_knowledge: root, then this share)
            # or take this share before it (quality's final UOW). Both only SHARE the index row, and
            # PostgreSQL grants FOR SHARE on an already share-locked row without queueing behind a
            # waiting FOR UPDATE (replace_source), so neither order can deadlock; ingest never holds
            # the root or any lock these callers want after the index.
            await connection.execute(select(indexes.c.name).where(*_scope(indexes, scope),
                indexes.c.name == index).with_for_update(read=True))
        rows = await self._records(connection, scope, index, (chunk_id,))
        if not rows or rows[0]['source_id'] not in selected:
            return None
        row = dict(rows[0])
        row['citation'] = PgvectorRetriever._passage(row, 1.).source
        row['content_sha256'] = (await connection.execute(select(sources.c.content_sha256).where(
            *_scope(sources, scope), sources.c.index_name == index,
            sources.c.source_id == row['source_id']))).scalar_one()
        return row

    async def _records(self, conn, scope, index, ids, readable=None):
        # reference get_owned: both owner predicates on the authoritative record read.
        # A `readable` caller also gets only its workspace's (and its list's) sources.
        # Every column but `lexical` (R1): a passage never needs the analyzer's terms. Besides the source name it carries the five
        # structure columns (R4: section_id, start_char, end_char, page_from, page_to), which a passage read (R5, R6) uses.
        # And the source's kind (page or document), which a passage's address is written by.
        found = select(*(column for column in chunk_rows.c if column.name != 'lexical'), sources.c.source, sources.c.kind).join(sources,
            (sources.c.client_id == chunk_rows.c.client_id) & (sources.c.tenant_id == chunk_rows.c.tenant_id)
            & (sources.c.index_name == chunk_rows.c.index_name) & (sources.c.source_id == chunk_rows.c.source_id)
        ).where(*_scope(chunk_rows, scope), chunk_rows.c.index_name == index, chunk_rows.c.chunk_id.in_(ids))
        if readable is not None:
            found = found.where(sources.c.workspace_id.is_not_distinct_from(readable.workspace_id))
            if readable.source_ids is not None:
                found = found.where(sources.c.source_id.in_(readable.source_ids))
        return (await conn.execute(found)).mappings().all()


class PgvectorRetriever:
    """Retriever port: native cosine + simple FTS, weighted RRF without a score floor.

    ``readable``: None reads the whole tenant index, for trusted callers whose rows are already only the
    caller's (the 04.97 test world's pinned copy); the production host always passes one (hosts/knowledge_scope).

    ``keyword`` (R1): 'legacy' (the default) runs today's keyword channel exactly; 'bm25' runs `bm25_statement` over
    `chunks.lexical`. Every rebuild of a retriever carries it (see KEYWORD_LEGACY)."""
    def __init__(self, store, *, index, embedder, floor=.1, readable=None, keyword=KEYWORD_LEGACY):
        if type(floor) not in (int, float) or not math.isfinite(floor) or not 0 <= floor <= 1:
            raise ValueError('cosine floor must be between zero and one')
        if readable is not None and type(readable) is not Readable:
            raise TypeError('knowledge readable scope must be the host-built Readable')
        self.store, self.index, self.embedder, self.floor, self.readable = store, index, embedder, floor, readable
        self.keyword = check_keyword(keyword)

    def with_cosine_floor(self, floor):
        return type(self)(self.store, index=self.index, embedder=self.embedder, floor=floor, readable=self.readable,
                          keyword=self.keyword)

    def with_keyword(self, keyword):
        """R6: the same retriever on another keyword channel ('legacy' or 'bm25'); the descriptor binds 'bm25' for a spec that sets
        `retrieval.tools`. Every other setting is carried over."""
        return type(self)(self.store, index=self.index, embedder=self.embedder, floor=self.floor, readable=self.readable,
                          keyword=keyword)

    def _base(self, scope, index, only=None):
        """The predicates every read of this retriever starts from: the caller's scope, this index and model, and only
        the readable sources, in the same statement."""
        dimensions = index['dimensions']
        if dimensions not in SUPPORTED_DIMENSIONS:
            raise ValueError('embedding dimensions require a forward migration')
        base = (*_scope(chunk_rows, scope), chunk_rows.c.index_name == self.index,
                chunk_rows.c.model_id == index['model_id'],
                chunk_rows.c.dimensions == literal_column(str(dimensions)))
        if self.readable is not None:
            
            # (KnowledgeChunk.workspace_id == workspace_id, then source_id IN the agent's AgentSource rows), with
            # changes: the workspace lives on the source row, so chunks are filtered by the readable source ids
            # in the same statement; an agent without a list is decided by the host, not "whole KB".
            base += (chunk_rows.c.source_id.in_(_readable_sources(scope, self.index, self.readable)),)
        if only is not None:
            base += (chunk_rows.c.source_id.in_(only),)    # R5: a search narrowed to sources the caller named (all of them readable)
        return base

    @staticmethod
    async def _bm25(conn, base, query, limit):
        """[(chunk_id, score)] best first, from `bm25_statement`; nothing (and no statement) when the query has no term. The
        analysis runs off the loop: a hostile query can be large."""
        terms = await asyncio.to_thread(query_terms, query)
        if not terms:
            return []
        rows = await conn.execute(bm25_statement(base, limit), {'query': tsquery_text(terms), 'terms': list(terms)})
        return [(chunk_id, score) for chunk_id, score in rows.all()]

    async def keyword_hits(self, query, *, scope, limit):
        """R1: the BM25 keyword channel alone, [(chunk_id, score)] best first, inside this retriever's scope. Not part of the
        Retriever port: the tests and the later search tools read the scores through it."""
        if type(limit) is not int or limit < 1:
            raise ValueError('limit must be positive')
        if self.readable is not None and self.readable.source_ids == ():
            return []
        async with self.store.engine.connect() as conn:
            index = (await conn.execute(select(indexes).where(*_scope(indexes, scope),
                indexes.c.name == self.index))).mappings().first()
            if index is None:
                return []
            return await self._bm25(conn, self._base(scope, index), query, limit)

    async def search(self, query, *, scope, top_k):
        if type(top_k) is not int or top_k < 1:
            raise ValueError('top_k must be positive')
        asked = query   # the analyzer folds the keyword query itself (lexical.fold); only the dense query needs this
        query = normalize_knowledge_text(query)   # the stored chunks are normalised (ingest.chunk_document): the query must agree
        if self.readable is not None and self.readable.source_ids == ():
            return []   # Nothing to read, so nothing is embedded or paid for
        async with self.store.engine.connect() as conn:
            index = (await conn.execute(select(indexes).where(*_scope(indexes, scope),
                indexes.c.name == self.index))).mappings().first()
        if index is None:
            return []
        values = await self._embedded(index, query)    # No connection is held idle while the provider answers (or backs off)
        from agentogami.capabilities.knowledge.structured_read import passage_addresses
        async with self._found(index, values, query, asked, scope, top_k) as (conn, ordered, _):
            addresses = await passage_addresses(conn, scope, self.index, [row for row, _ in ordered])
            return [self._passage(row, score, addresses.get(row['chunk_id'])) for row, score in ordered]

    async def _embedded(self, index, query):
        vector, = await self.embedder.embed([query])
        return _checked_vector(vector, index['model_id'], index['dimensions'])

    @asynccontextmanager
    async def _found(self, index, values, query, asked, scope, top_k, only=None):
        """`(connection, ranked, candidates)` as `_ranked` gives them, on an open connection for what the caller still reads. With a
        reranker on the embedding handle (the deployment's own, `GovernedReranker.order`), the best `top_k * 4` go to it and it
        picks the `top_k`; each passage keeps its fused score, which the spec's score floor is compared with."""
        reranker = getattr(self.embedder, 'reranker', None)
        async with self.store.engine.connect() as conn:
            ordered, candidates = await self._ranked(conn, index, values, query, asked, scope, top_k, only,
                                                     None if reranker is None else top_k * 4)
            if reranker is None or len(ordered) < 2:
                yield conn, ordered, candidates
                return
        best = await reranker.order(asked, [row['text'] for row, _ in ordered], top_n=top_k)   # no connection is held idle
        async with self.store.engine.connect() as conn:
            yield conn, [ordered[place] for place in best], candidates

    async def _ranked(self, conn, index, values, query, asked, scope, top_k, only=None, keep=None):
        """`(ranked, candidates)`: the `keep` (default `top_k`) best (record, fused score) pairs, and every fused candidate's record by
        chunk id (both channels, up to `top_k * 4` each, before the cut). `only` (R5): source ids to search, all already readable."""
        dimensions = index['dimensions']
        base = self._base(scope, index, only)   # also refuses a size the migrations did not index
        # Match the migration's partial expression index exactly. The size is
        # an allowlisted literal so prepared queries can prove its predicate.
        distance = cast(chunk_rows.c.embedding, Vector(dimensions)).op('OPERATOR(public.<=>)')(
            cast(bindparam('vector', type_=Vector()), Vector(dimensions)))
        # Ported from langgraph@49cce0c libs/checkpoint-postgres/langgraph/store/postgres/base.py:BasePostgresStore._prepare_batch_search_queries
        # with changes: fixed dimension cast/predicate, cosine-only floor,
        # x4 candidates and stable rank ties within the selected candidate set.
        candidates = select(chunk_rows.c.chunk_id, distance.label('distance')).where(*base,
            1 - distance >= self.floor).order_by(distance).limit(top_k * 4).subquery()
        vector_query = select(candidates.c.chunk_id).order_by(candidates.c.distance, candidates.c.chunk_id)
        # HNSW applies the owner/index/model filters after its candidate
        # budget. NET-NEW: at most three searches (40/160/640 candidates),
        # then exact scoped ranking; sparse tenants cannot be starved by
        # closer foreign vectors. SET LOCAL is rolled back with this read
        # transaction and never changes the pooled connection's defaults.
        for effort in (40, 160, 640):
            await conn.execute(select(func.set_config('hnsw.ef_search', str(effort), True)))
            vector_results = (await conn.execute(vector_query, {'vector': values})).scalars().all()
            if len(vector_results) == top_k * 4:
                break
        else:
            # Materialize only authorized vectors before computing distance:
            # this cannot use the global ANN index or cast another size.
            scoped = select(chunk_rows.c.chunk_id, chunk_rows.c.embedding).where(*base).cte(
                'scoped_vectors').prefix_with('MATERIALIZED')
            exact_distance = cast(scoped.c.embedding, Vector(dimensions)).op('OPERATOR(public.<=>)')(
                cast(bindparam('vector', type_=Vector()), Vector(dimensions)))
            vector_results = (await conn.execute(select(scoped.c.chunk_id).where(
                1 - exact_distance >= self.floor).order_by(exact_distance, scoped.c.chunk_id).limit(top_k * 4),
                {'vector': values})).scalars().all()
        if self.keyword == KEYWORD_BM25:
            text_results = [chunk_id for chunk_id, _ in await self._bm25(conn, base, asked, top_k * 4)]
        else:
            query_text = func.websearch_to_tsquery(literal_column("'simple'::regconfig"), query)
            text_results = (await conn.execute(select(chunk_rows.c.chunk_id).where(*base,
                chunk_rows.c.text_vector.op('@@')(query_text)).order_by(
                func.ts_rank_cd(chunk_rows.c.text_vector, query_text).desc(), chunk_rows.c.chunk_id).limit(top_k * 4))).scalars().all()
        
        # with changes: candidates x4, fixed weights/k, deterministic ties.
        vector_ranks = {chunk_id: i + 1 for i, chunk_id in enumerate(vector_results)}
        text_ranks = {chunk_id: i + 1 for i, chunk_id in enumerate(text_results)}
        vector_weight, text_weight = FUSION_WEIGHTS[self.keyword]
        rrf_scores = {}
        for chunk_id in set(vector_ranks) | set(text_ranks):
            score = 0.0
            if chunk_id in vector_ranks:
                score += vector_weight * (1 / (60 + vector_ranks[chunk_id]))
            if chunk_id in text_ranks:
                score += text_weight * (1 / (60 + text_ranks[chunk_id]))
            rrf_scores[chunk_id] = score
        rows = await self.store._records(conn, scope, self.index, tuple(rrf_scores), self.readable)
        records = {row['chunk_id']: row for row in rows if row['tenant_id'] == scope.tenant_id
                   and row['client_id'] == scope.client_id}
        ordered = sorted(records, key=lambda key: (-rrf_scores[key], key))[:keep or top_k]
        return [(records[key], rrf_scores[key]) for key in ordered], records

    # -- R5 (STUDY-2026-11 5, 9): the optional `retrieval.structure.StructuredRetriever` face. The SQL is in structured_read.py (a lazy
    # import: that module imports this one's tables). What the agent writes as a source is matched only against the sources this
    # retriever's `Readable` allows, so a foreign, an unlisted and an unknown source are all "unknown" and nothing here can tell them apart.

    def _nothing(self):
        """An agent with an empty list reads nothing, and no statement is made."""
        return self.readable is not None and self.readable.source_ids == ()

    async def search_in(self, query, *, scope, top_k, sources):
        """Hybrid search narrowed to `sources` (refs or exact names; None: every readable source), with where each passage sits and
        how many of the fused candidates each source holds. Same channels, fusion and floor as `search`."""
        from agentogami.capabilities.knowledge import structured_read as read
        from agentogami.capabilities.retrieval.structure import SearchIn, Unreadable
        if type(top_k) is not int or top_k < 1:
            raise ValueError('top_k must be positive')
        asked = query
        query = normalize_knowledge_text(query)
        if self._nothing():
            return SearchIn(refusal=None if not sources else Unreadable(unknown=tuple(sources)))
        async with self.store.engine.connect() as conn:
            index = (await conn.execute(select(indexes).where(*_scope(indexes, scope),
                indexes.c.name == self.index))).mappings().first()
            only = None
            if sources is not None:
                only, refusal, _ = await read.resolve(conn, scope, self.index, self.readable, sources)
                if refusal is not None:
                    return SearchIn(refusal=refusal)
        if index is None:
            return SearchIn()
        values = await self._embedded(index, query)    # As `search`, the first read's connection is closed first
        async with self._found(index, values, query, asked, scope, top_k, only) as (conn, ordered, candidates):
            found, hits = await read.found_passages(conn, scope, self.index, self, ordered, candidates)
            return SearchIn(passages=found, hits=hits)

    async def catalog(self, *, scope, offset):
        """One card per readable source, in name order, `offset` on (see `structured_read.catalog`)."""
        from agentogami.capabilities.knowledge import structured_read as read
        from agentogami.capabilities.retrieval.structure import Catalog
        if type(offset) is not int or offset < 0:
            raise ValueError('offset must not be negative')
        if self._nothing():
            return Catalog(offset=offset)
        async with self.store.engine.connect() as conn:
            return await read.catalog(conn, scope, self.index, self.readable, offset, self.keyword)

    async def pinned_documents(self, *, scope, pins, package=None):
        """The readable sources of `pins` ((source id, content_sha256), ...) read whole while unchanged
        (`structured_read.pinned_documents`, `package` too), for the agent's pinned block; () for an empty list."""
        from agentogami.capabilities.knowledge import structured_read as read
        if self._nothing() or not pins:
            return ()
        async with self.store.engine.connect() as conn:
            return await read.pinned_documents(conn, scope, self.index, self.readable, pins, package)

    async def outline(self, source, *, scope, kind, depth, offset):
        """The sections (to `depth`), tables, figures or appendices of one readable source, `offset` on."""
        from agentogami.capabilities.knowledge import structured_read as read
        from agentogami.capabilities.retrieval.structure import OUTLINE_KINDS, Outline, Unreadable
        if kind not in OUTLINE_KINDS or type(depth) is not int or not 1 <= depth <= 6 or type(offset) is not int or offset < 0:
            raise ValueError('outline needs a kind, a depth from 1 to 6 and a non-negative offset')
        if self._nothing():
            return Outline(refusal=Unreadable(unknown=(source,)))
        async with self.store.engine.connect() as conn:
            ids, refusal, rows = await read.resolve(conn, scope, self.index, self.readable, [source])
            if refusal is not None:
                return Outline(refusal=refusal)
            return await read.outline(conn, scope, self.index, ids[0], dict(rows)[ids[0]], kind, depth, offset)

    async def mentions(self, phrase, *, scope, sources, offset, limit):
        """Every place `phrase` appears literally (one fold on both sides), with complete counts per source and `limit` places from
        `offset`, within a time budget (see `structured_read.mentions`)."""
        from agentogami.capabilities.knowledge import structured_read as read
        from agentogami.capabilities.retrieval.structure import Mentions, Unreadable
        if (type(phrase) is not str or type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1):
            raise ValueError('mentions needs a phrase, a non-negative offset and a positive limit')
        if self._nothing():
            return Mentions(offset=offset, refusal=None if not sources else Unreadable(unknown=tuple(sources)))
        if len(fold_literal(phrase.strip())) < 2:
            return Mentions(offset=offset)      # nothing to look for (the tool says so); an empty needle would match everywhere
        async with self.store.engine.connect() as conn:
            return await read.mentions(conn, scope, self.index, self.readable, phrase, sources, offset, limit)

    # -- R6 (STUDY-2026-11 5, 9): the optional `retrieval.structure.ReadingRetriever` face, the same rules as the four above: a source the
    # caller names is matched only against the readable ones, and a passage id only against readable chunks.

    async def read_section(self, source, section, *, scope):
        """One section of one readable source with its chunks, or the candidates of an ambiguous title (`structured_read.read_section`)."""
        from agentogami.capabilities.knowledge import structured_read as read
        from agentogami.capabilities.retrieval.structure import SectionRead, Unreadable
        if type(source) is not str or type(section) is not str:
            raise ValueError('read_section needs a source and a section')
        if self._nothing():
            return SectionRead(refusal=Unreadable(unknown=(source,)))
        async with self.store.engine.connect() as conn:
            return await read.read_section(conn, scope, self.index, self.readable, source, section)

    async def read_pages(self, source, first, last, *, scope):
        """The page layout of one readable source and the chunks that touch pages `first`..`last` (`structured_read.read_pages`)."""
        from agentogami.capabilities.knowledge import structured_read as read
        from agentogami.capabilities.retrieval.structure import PagesRead, Unreadable
        if type(source) is not str or type(first) is not int or type(last) is not int:
            raise ValueError('read_pages needs a source and two page numbers')
        if self._nothing():
            return PagesRead(refusal=Unreadable(unknown=(source,)))
        async with self.store.engine.connect() as conn:
            return await read.read_pages(conn, scope, self.index, self.readable, source, first, last)

    async def read_around(self, passage_id, *, scope, before, after):
        """The window of the source's cleaned text around one readable passage (`structured_read.read_around`)."""
        from agentogami.capabilities.knowledge import structured_read as read
        from agentogami.capabilities.retrieval.structure import AroundRead
        if type(passage_id) is not str or type(before) is not int or type(after) is not int or before < 0 or after < 0:
            raise ValueError('read_around needs a passage id and two non-negative sizes')
        if self._nothing():
            return AroundRead()
        async with self.store.engine.connect() as conn:
            return await read.read_around(conn, scope, self.index, self.readable, self.store, passage_id, before, after)

    async def fetch(self, passage_id, *, scope):
        async with self.store.engine.connect() as conn:
            if self.readable is not None and self.readable.source_ids == ():
                return None
            rows = await self.store._records(conn, scope, self.index, (passage_id,), self.readable)
            if not rows:
                return None
            from agentogami.capabilities.knowledge.structured_read import passage_addresses
            addresses = await passage_addresses(conn, scope, self.index, rows)
            return self._passage(rows[0], 1., addresses.get(rows[0]['chunk_id']))

    @staticmethod
    def _passage(row, score, address=None):
        # Ported from openclaw@c074824a2 extensions/memory-core/src/tools.citations.ts:formatCitation
        # with changes: page URL/document name and 's one-based chunk range. `address`, where it sits in its source
        # (`structured_read.passage_address`).
        source = f"{row['source']} (chunk {row['position']} of {row['total']})"
        return Passage(id=row['chunk_id'], text=row['text'], source=source, score=score, tenant_id=row['tenant_id'],
                       address=address)


_CHUNK_RANGE = re.compile(r' \(chunk \d+ of \d+\)$')


def cited_name(source):
    """The page URL or document name in a passage's source label: `PgvectorRetriever._passage`'s `(chunk N of M)` range taken
    off. formatCitation (openclaw tools.citations.ts L32) writes `path` then `#L<start>-L<end>`; a reader that wants the
    place without the range takes the same split. A label without the range (a web tool's URL) is returned as it is."""
    return _CHUNK_RANGE.sub('', source, count=1)
