"""04.96 / source provenance over the existing host ports."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import json

from sqlalchemy import select

from agentogami.capabilities.quality.generation import (Computation,GenerationRequest,RecordQuestion,
    coverage_report,generate_cases,record_cases)
from agentogami.capabilities.quality.generation_sources import upload_cases
from agentogami.capabilities.quality.models import QualityScope, canonical, plain
from agentogami.hosts.current_set_cases import current_set_case_versions
from agentogami.contracts import EffectClass, GuardViolation
from agentogami.kernel.dispatch.attachments import attachment_source, stored_text
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.repositories import ArtifactRepository
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope
from agentogami.capabilities.quality.generation import same_generation_request
from agentogami.capabilities.quality.workspace_arg import bound_args   


async def read_uploaded_cases(uow, artifacts, run, source):
    """Read under the caller's current fenced run; never infer it from a ref.

    The bound95 guard owns current invocation/permission checks and retains
    final source custody through publication. This reader reuses 's exact owner+conversation
    association and immutable original/text artifact mapping. Source.sha256 is
    the original upload hash; the converted payload has its own verified hash.
    """
    if source.kind != 'upload':
        raise GuardViolation('quality source requires its persisted trusted read proof')
    association = await attachment_source(uow, run.principal, run.session_id, source.source_id)
    if association is None:
        raise GuardViolation('quality upload is unavailable')
    repository = ArtifactRepository(uow.session, uow.scope)
    original = await repository.get(association['artifact_id'])
    converted = await repository.get(association['text_artifact_id'])
    if (original.owner != run.principal.subject_id or converted.owner != run.principal.subject_id
            or original.data_class != 'attachment' or converted.data_class != 'attachment'
            or original.sha256 != source.sha256):
        raise GuardViolation('quality upload is unavailable')
    # Existing source extraction bounds remain in force; no new converter,
    # untrusted URL fetch, model call or preview-as-complete fallback.
    text = await stored_text(artifacts, converted)
    try:
        entries = await asyncio.to_thread(json.loads, text)
    except (ValueError, TypeError, RecursionError):
        raise ValueError('quality upload requires structured question/scenario cases') from None
    return await asyncio.to_thread(upload_cases, entries, source_id=source.source_id)


async def coverage(units, actor, workspace_id, configured_tiles, evidence=None, builds=()):
    """G1 / T04.96c: which of the target spec's tiles have no APPROVED case, from the stored versions.

    Only the cases of the workspace's CURRENT set count (05.27): a case a later set replaced or dropped is still an
    approved version, but it is not tested with now, so it must not cover a tile.

    A read for the owner's workspace; nothing is staged, approved or generated. `configured_tiles`
    come from the target spec (generation.spec_tiles), never from the caller or the model.
    `evidence` is the designer's evidence log read as (setting -> tile, case digest -> its settings) (05.37,
    ext/brain/designer_ops.coverage_inputs). With none (no designer draft) the report says "not tracked" (None), not
    "none untested" ([]). A case covers a setting only when the log explicitly names its digest. An owner with no quality
    workspace yet has no approved case: all tiles are untested.
    """
    scope = QualityScope(client_id=actor.client_id,tenant_id=actor.tenant_id,
        workspace_id=workspace_id,subject_id=actor.subject_id)
    async with units(scope_of(actor)) as uow:
        versions = await current_set_case_versions(uow.session,scope,builds)
    if evidence is None:
        return coverage_report(tiles=tuple(configured_tiles),evidence_settings=None,versions=versions)
    settings,cases=evidence
    from agentogami.capabilities.quality.models import digest
    versions=tuple({**version,'evidence_settings':cases.get(digest(version['case']),())} for version in versions)
    return coverage_report(tiles=tuple(configured_tiles),evidence_settings=settings,versions=versions)


class QualityGeneration:
    """Private host composition; verify is the bound95 fence, never tool input."""
    def __init__(self, *, units, artifacts, sql_tools=None, knowledge=None, woo=None):
        self.units, self.artifacts = units, artifacts
        self.sql_tools=sql_tools
        self.knowledge=knowledge
        self.woo=woo
        self._proposal = ContextVar('quality_generation_proposal',default=None)

    def bind(self,*,sql_tools,kept_reads=None,woo=None):
        if kept_reads is not None and kept_reads.specs:
            from agentogami.hosts.quality_kept_sources import QualityKeptSources
            sql_tools=QualityKeptSources(kept_reads,sql_tools)
        return QualityGeneration(units=self.units,artifacts=self.artifacts,sql_tools=sql_tools,
            knowledge=self.knowledge,woo=woo)

    async def _read(self,uow,run,source,request,*,captured=None):
        if source.kind=='upload':
            return await read_uploaded_cases(uow,self.artifacts,run,source)
        reader={'sql':self.sql_tools,'woocommerce':self.woo}.get(source.kind)
        if reader is not None:
            from agentogami.adapters.sql import SqlResult
            row=(await reader.read_capture(uow,run,request.workspace_id,source)
                if captured is None else captured[source.source_id])
            payload=row['payload']
            result=SqlResult(payload['ok'],payload['error'],tuple(payload['rows']),
                tuple(payload['columns']),payload['capped'])
            # A closed code operation asks about this bounded sample, never
            # claims that a capped result is the complete source database.
            # G2: one sample gives one question set on ONE tile (never a copy per tile).
            questions=[RecordQuestion(input='How many rows are in this captured sample?',
                computation=Computation(operation='count'))]
            if source.sum_field is not None:   # G4: the total is computed by code, the question text too
                questions.append(RecordQuestion(
                    input=f'What is the total of {source.sum_field} in this captured sample?',
                    computation=Computation(operation='sum',field=source.sum_field)))
            return record_cases(result,source_id=source.source_id,tile=request.tile_of(source),
                row_cap=row['metadata']['row_cap'],questions=tuple(questions))
        if source.kind=='knowledge' and self.knowledge is not None:
            return await self.knowledge.cases(uow,run,request,source)
        raise GuardViolation('quality source requires its persisted trusted read proof')

    @asynccontextmanager
    async def proposal(self,action,request,*,identity,verify):
        payload = await self.generate(action,request,identity=identity,verify=verify)
        token = self._proposal.set((action,canonical(payload)))
        try:
            yield payload
        finally:
            self._proposal.reset(token)

    async def _captured(self,uow,run,workspace_id,sql_sources,woo_sources):
        """Every stored sample, task locks and SQL credentials first, then the Woo pair.

        One fixed order for all generations: task rows, sorted SQL credentials, the sorted Woo
        pair, and only then the quality root the caller takes next.
        """
        if not sql_sources and not woo_sources:
            return None
        captured={}
        if sql_sources:
            captured.update(await self.sql_tools.read_captures(uow,run,workspace_id,sql_sources))
        if woo_sources:
            captured.update(await self.woo.read_captures(uow,run,workspace_id,woo_sources))
        return captured

    async def guard_before_root(self,uow,run,action,*,observation=False):
        """Fixed95 seam: retain source locks in the actual final draft UOW.

        Observations can only prepare material. A real stage additionally
        requires this invocation's private payload pin, recomputed under the
        same source locks that remain held through its draft CAS and COMMIT.
        No nested unit, caller callback, READ dispatch or credential release.
        """
        if authorized_action() is not action or action.prepared.tool!='propose_cases':
            raise GuardViolation('quality generation requires its current native invocation')
        request = GenerationRequest.model_validate_json(canonical(bound_args(action.prepared)))
        pin = self._proposal.get()
        if not observation and (pin is None or pin[0] is not action):
            raise GuardViolation('quality generation lacks its exact prepared source payload')

        # Fixed ordering across uploads; each association and its immutable
        # artifact metadata are held before95 takes the quality workspace root.
        sql_sources=tuple(source for source in request.sources if source.kind=='sql')
        woo_sources=tuple(source for source in request.sources if source.kind=='woocommerce')
        knowledge_sources=tuple(source for source in request.sources if source.kind=='knowledge')
        if any(source.kind not in {'upload','sql','knowledge','woocommerce'} for source in request.sources):
            raise GuardViolation('quality source requires its persisted trusted read proof')
        if (sql_sources and self.sql_tools is None or knowledge_sources and self.knowledge is None
                or woo_sources and self.woo is None):
            raise GuardViolation('quality source requires its persisted trusted read proof')
        # Share-lock each exact index row (ingest replaces chunks under FOR UPDATE on it)
        # before the quality root; it is held through the draft CAS and COMMIT.
        for source in sorted(knowledge_sources,key=lambda item:item.source_id):
            await self.knowledge.read(uow,run,request.workspace_id,source)
        captured=await self._captured(uow,run,request.workspace_id,sql_sources,woo_sources)
        for source in sorted(request.sources,key=lambda item:(item.kind,item.source_id)):
            if source.kind in {'sql','knowledge','woocommerce'}:
                continue
            if source.kind!='upload':
                raise GuardViolation('quality source requires its persisted trusted read proof')
            source_rows = tables.attachment_sources
            association = (await uow.session.execute(select(source_rows).where(
                *in_scope(source_rows,uow.scope),source_rows.c.owner==run.principal.subject_id,
                source_rows.c.session_id==run.session_id,source_rows.c.artifact_id==source.source_id
            ).with_for_update())).mappings().first()
            if association is None:
                raise GuardViolation('quality upload is unavailable')
            await uow.session.execute(select(tables.artifacts).where(*in_scope(tables.artifacts,uow.scope),
                tables.artifacts.c.artifact_id.in_((association['artifact_id'],association['text_artifact_id']))
            ).order_by(tables.artifacts.c.artifact_id).with_for_update())

        async def locked_payload():
            async def resolve(_action,source):
                return await self._read(uow,run,source,request,captured=captured)
            return await generate_cases(action,request,resolve=resolve)

        payload = await locked_payload()
        if not observation and canonical(payload)!=pin[1]:
            raise GuardViolation('quality generation source payload changed before publication')
        async def before_commit():
            # Re-read only the exact already-locked source keys. This cannot
            # acquire a new source lock after the quality root lock.
            if not observation and canonical(await locked_payload())!=pin[1]:
                raise GuardViolation('quality generation source payload changed before publication')
        uow.before_commit(before_commit)

    async def guard_current_sources(self,uow,run,action):
        """Fixed95 final-use check, after payload and owner/reviewer awaits.

        The earlier pre-root guard already holds these exact source keys. No
        file read, READ dispatch or newly selected task/credential belongs here.
        """
        pin=self._proposal.get()
        if authorized_action() is not action or pin is None or pin[0] is not action:
            raise GuardViolation('quality generation lacks its exact prepared source payload')
        request=GenerationRequest.model_validate_json(canonical(bound_args(action.prepared)))
        sql_sources=tuple(source for source in request.sources if source.kind=='sql')
        woo_sources=tuple(source for source in request.sources if source.kind=='woocommerce')
        if sql_sources and self.sql_tools is None or woo_sources and self.woo is None:
            raise GuardViolation('quality source requires its persisted trusted read proof')
        await self._captured(uow,run,request.workspace_id,sql_sources,woo_sources)
        knowledge=tuple(source for source in request.sources if source.kind=='knowledge')
        if knowledge and self.knowledge is None:
            raise GuardViolation('quality source requires its persisted trusted read proof')
        for source in sorted(knowledge,key=lambda item:item.source_id):
            await self.knowledge.read(uow,run,request.workspace_id,source)

    async def generate(self, action, request, *, identity, verify):
        if (authorized_action() is not action or identity is None or not callable(verify)
                or type(request) is not GenerationRequest):
            raise GuardViolation('quality generation requires its current native invocation')
        if (action.prepared.tool != 'propose_cases'
                or action.prepared.effect is not EffectClass.WRITE_IDEMPOTENT
                or not same_generation_request(request, bound_args(action.prepared))):
            raise GuardViolation('quality generation differs from its native request')

        async def current():
            # This is95's shared bound native fence. Do not copy its policy,
            # lease, workspace ownership or live-call checks into another path.
            run = await verify(action, request, identity)
            if (run.principal != identity.principal or run.run_id != identity.run_id
                    or run.generation != identity.generation or run.session_id != identity.session_id
                    or run.root_run_id != identity.root_run_id or run.parent_run_id != identity.parent_run_id):
                raise GuardViolation('quality source differs from its current run')
            return run

        await current()

        async def resolve(_action, source):
            run = await current()
            async with self.units(scope_of(run.principal)) as uow:
                cases = await self._read(uow,run,source,request)
            await current()
            return cases

        payload = await generate_cases(action, request, resolve=resolve)
        await current()
        # This is material preparation only. proposal() pins its result while
        # the same live QualityService.stage performs guard_before_root again.
        return payload
