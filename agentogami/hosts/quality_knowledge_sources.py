"""04.96: cases from the client's own indexed knowledge, read-only and hash-pinned.

Follows the SQL/kept-query sources: the host reads under the caller's current
fenced run, binds the exact chunk to the SourceRef digest and keeps the index row
share-locked through the draft's COMMIT. No retrieval, embedding or model call is made;
the question is made by code (generation_sources.knowledge_chunk_passage). A chunk
qualifies only if its source was selected by a complete ingest job of this owner in this
workspace's runs (KnowledgeStore.owned_chunk); index names are tenant-wide, so the index alone
is not ownership. This is a narrower rule than blueprint._knowledge's newest-job check.
"""
from agentogami.capabilities.quality.generation_sources import (knowledge_cases, knowledge_chunk_digest,
    knowledge_chunk_passage, knowledge_ref_refusal, knowledge_source_ref)
from agentogami.contracts import GuardViolation, NotFound, TenantScope
from agentogami.hosts.agent_copy_origins import knowledge_origins
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs, verified_workspace

_UNAVAILABLE = 'quality knowledge source is unavailable or changed'
NOT_OWNED = 'not from a complete ingest in this workspace'


class QualityKnowledgeSources:
    def __init__(self, store):
        self.store = store

    async def read(self, uow, run, workspace_id, source):
        """The verified chunk record, share-locked on the caller's UOW."""
        index, separator, chunk_id = source.source_id.rpartition('/')
        if not separator or not index or not chunk_id:
            raise GuardViolation(_UNAVAILABLE)
        workspace = await verified_workspace(uow, run)
        if workspace is None or workspace.workspace_id != workspace_id:
            raise GuardViolation('quality knowledge workspace changed')
        associated = await associated_workspace_runs(uow, run.principal, workspace_id)
        # A copied workspace's ingest job names the copy's job run (agent_copy_origins); a chunk of it is then owned here too.
        run_ids = await knowledge_origins(uow.session, run.client_id, run.tenant_id, run.principal.subject_id, workspace_id,
                                          tuple(item.run_id for item, _ in associated))
        record = await self.store.owned_chunk(index, chunk_id,
            scope=TenantScope(client_id=run.client_id, tenant_id=run.tenant_id),
            owner_subject_id=run.principal.subject_id, run_ids=run_ids,
            connection=await uow.session.connection(), lock=True)
        if record is None or knowledge_chunk_digest(index, record) != source.sha256:
            raise GuardViolation(_UNAVAILABLE)
        return record

    async def cases(self, uow, run, request, source):
        record = await self.read(uow, run, request.workspace_id, source)
        passage = knowledge_chunk_passage(record)
        # G2: one chunk gives one case on ONE tile, never a copy per tile.
        return tuple(knowledge_cases([passage], source_id=source.source_id, tile=request.tile_of(source)))


class QualityKnowledgeRefs:
    """96-R: the SourceRef a quality-enabled spec's knowledge search hands the brain with a passage.

    Minted here, from the trusted chunk record under the caller's own run, and only for a chunk
    the reader above would accept (KnowledgeStore.owned_chunk): the retriever's passage is
    tenant-wide data and is never the source of the pin. A passage that does not qualify carries
    one bare refusal (`NOT_OWNED`, the same for every cause: another subject, an unfinished job,
    another workspace or page), so a same-text copy from elsewhere in the shared index is not
    mistaken for a withheld pin (P4, live d-faq 20261018T000147Z); one whose ref would not fit the
    case-source limits carries a clear refusal text.
    """
    def __init__(self, sources, units):
        self.sources, self.units = sources, units

    async def __call__(self, identity, index, passages):
        """{passage id: SourceRef arguments or a refusal text}, for every passage of a verified workspace run."""
        marks = {}
        if not passages:
            return marks
        async with self.units(scope_of(identity.principal)) as uow:
            try:
                run = await uow.runs.get(identity.run_id)
                workspace = await verified_workspace(uow, run)
                if run.principal != identity.principal or workspace is None:
                    return marks
                associated = await associated_workspace_runs(uow, run.principal, workspace.workspace_id)
            except (GuardViolation, NotFound):
                return marks
            run_ids = await knowledge_origins(uow.session, run.client_id, run.tenant_id, run.principal.subject_id, workspace.workspace_id,
                                              tuple(item.run_id for item, _ in associated))
            connection = await uow.session.connection()
            for passage in passages:
                record = await self.sources.store.owned_chunk(index, passage.id,
                    scope=TenantScope(client_id=run.client_id, tenant_id=run.tenant_id),
                    owner_subject_id=run.principal.subject_id, run_ids=run_ids, connection=connection)
                marks[passage.id] = (NOT_OWNED if record is None
                    else knowledge_ref_refusal(index, record) or knowledge_source_ref(index, record))
        return marks
