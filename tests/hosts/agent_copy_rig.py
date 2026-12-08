"""A real source workspace for the copy tests (Issue #111, spec copy-agent section 3 and 8): a real committed build on disk, real knowledge
rows, and a real stored report through the quality journal. The composer is a stand-in (no deployment file is loaded): `composer.validate`
is the only thing it answers, and that is covered with the real deployment in the Stack 1 journey."""
import hashlib
import json
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import insert

from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, selected_source_id
from agentogami.capabilities.knowledge.text_normal import chunk_id
from agentogami.capabilities.quality.models import digest, normalize_fixture
from agentogami.capabilities.quality.tables import versions
from agentogami.contracts import AgentSpec, Principal, PrincipalKind, SpecRef, TenantScope
from agentogami.hosts.product import ProductServices
from agentogami.hosts.quality_evaluation import QualityEvaluation
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from brain import designer_ops as ops
from tests.capabilities.test_quality_report_rollup import Pins, evaluate
from tests.hosts.test_quality_named_risk import Units
from tests.kernel.state.conftest import StateDb


def person(subject='u1', client='c1', tenant='t1', scopes=()):
    return Principal(client_id=client, tenant_id=tenant, subject_id=subject, kind=PrincipalKind.USER, scopes=frozenset(scopes))


INDEX, MODEL, DIMENSIONS = 'kb', 'openai/text-embedding-3-small', 1536
SPEC = {'spec_version': 1, 'name': 'ws', 'version': 'draft-1', 'profile': 'assist', 'instructions': 'Answer only from the documents.',
        'models': {'main': {'model': 'm:main', 'max_output_tokens': 100},
                   'embedding': {'model': 'openrouter:' + MODEL, 'max_output_tokens': 1}},
        'capabilities': {'retrieval': {'index': INDEX, 'sources': []}}, 'tools': {'modules': []}}


def vector(seed):
    return [float(seed % 7 + 1) / 10.0] + [0.0] * (DIMENSIONS - 1)


class FakeComposer:
    """`validate` is ok unless told otherwise; `register` records the spec it is given."""

    def __init__(self):
        self.registered, self.valid = [], True

    def validate(self, spec):
        return SimpleNamespace(ok=self.valid, as_report=lambda: {'refusals': ['no']})

    async def register(self, spec):
        self.registered.append(spec)
        return SpecRef(client_id='c1', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))


class Authority:
    def __init__(self, *actors):
        self.actors = {(a.client_id, a.tenant_id, a.subject_id): a for a in actors}

    async def current(self, client, tenant, subject):
        found = self.actors.get((client, tenant, subject))
        return None if found is None else SimpleNamespace(principal=found, roles=frozenset({'owner'}))


class Identity:
    """The deployment's own record of who has which email (`IdentityRegistry.email_of`): what `identity` is on the real host."""

    def __init__(self, emails):
        self.emails = {(a.client_id, a.tenant_id, a.subject_id): email for a, email in emails.items()}

    def email_of(self, client, tenant, subject):
        return self.emails.get((client, tenant, subject))


@dataclass
class Source:
    wid: str
    actor: Principal
    ref: SpecRef
    documents: list
    source_ids: list


async def seed_source(engine, products: ProductServices, actor: Principal, *, docs=2, chunks_per=2, form=1, carryable=True, legacy_ids=False,
                      skills=False, secret_in=None, extra_tool=False, sensitive_case=False, manifest_extra=None, world_names_owner=False, draft_edit=None):
    """A built, tested agent of this shape: retrieval over `docs` documents, a final eligible report on the current set and world."""
    wid = products.create(actor)
    store = products.owned(actor, wid)
    knowledge = KnowledgeStore(engine)
    scope = TenantScope(client_id=actor.client_id, tenant_id=actor.tenant_id)
    await knowledge.create_index(INDEX, scope=scope, model_id=MODEL, dimensions=DIMENSIONS)
    source_ids, documents = [], []
    for number in range(1, docs + 1):
        artifact = 'artifact-' + uuid4().hex
        source_id = selected_source_id({'kind': 'document', 'workspace_id': wid}, artifact)
        content = hashlib.sha256(f'doc-{number}-{wid}'.encode()).hexdigest()
        chunks = []
        for position in range(1, chunks_per + 1):
            text = (f'Document {number} passage {position}: the warranty lasts two years.'
                    if not (secret_in and number == 1 and position == 1) else 'sk-ant-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKL token')
            cid = (hashlib.sha256((source_id + content + str(position)).encode()).hexdigest() if legacy_ids else chunk_id(source_id, content, position, form))
            chunks.append(KnowledgeChunk(cid, text, _embedding(number, position)))
        await knowledge.replace_source(INDEX, source_id, scope=scope, kind='document', source=f'doc-{number}.pdf', content_sha256=content,
                                       chunks=chunks, workspace_id=wid, anatomy={'sections': [{'title': f'Section {number}'}]})
        source_ids.append(source_id)
        documents.append({'source_id': source_id, 'content': content, 'name': f'doc-{number}.pdf', 'chunks': chunks_per})
    spec = dict(SPEC, name=wid)
    spec = json.loads(json.dumps(spec))
    spec['capabilities']['retrieval']['sources'] = sorted(source_ids)
    if skills:
        spec['skills'] = [{'path': 'skills/x', 'hash': 'sha256:' + 'a' * 64, 'listed': True}]
    if extra_tool:
        spec['tools'] = {'modules': ['client.tools']}
    draft = ops.DraftState(spec=spec, spec_hash=spec_hash(AgentSpec.model_validate(spec)), purpose_at='sha256:' + 'c' * 64,
                           knowledge_names={document['source_id']: document['name'] for document in documents})
    manifest_spec = dict(spec, version=draft.spec_hash)
    built_spec = AgentSpec.model_validate(manifest_spec)
    ref = SpecRef(client_id=actor.client_id, name=wid, version=draft.spec_hash, spec_hash=spec_hash(built_spec))
    source_hash = 'sha256:' + draft.spec_hash
    manifest = {'source_hash': source_hash, 'spec_ref': ref.model_dump(mode='json'), 'policy_hash': 'sha256:p',
                'metadata': {'name': wid, 'version': draft.spec_hash, 'model': 'm:main', 'max_output_tokens': 100, 'profile': 'assist', 'audience': 'customer',
                             'tool_modules': [], 'mcp_tools': {}, 'capability_configs': {}, 'skill_pins': []},
                'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None, 'content_hash': 'sha256:x'},
                'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None, 'content_hash': 'sha256:y'},
                'kept_queries': [], 'deployment_spec_hash': 'd' * 64, 'spec': built_spec.model_dump(mode='json'), 'mapping': {'entries': [], 'tools': []}, 'typed': True,
                'knowledge_sources': [{'source_id': document['source_id'], 'name': document['name']} for document in documents],
                'self_test_cap': {'amount': 1000000, 'currency': 'USD'}, 'purpose': 'Help customers.'}
    if manifest_extra:
        manifest.update(manifest_extra(documents))
    folder = store._find(wid)
    (folder / 'needs' / 'user-needs.md').write_bytes('- [S1] Help customers find warranty answers.\n'.encode())
    store.write_resource = None
    written = draft
    if draft_edit is not None:   # the draft a person kept editing after this build: the file the copy path reads is then not what was built (review, critical 1)
        edited = json.loads(json.dumps(spec))
        draft_edit(edited)
        written = draft.model_copy(update={'spec': edited, 'spec_hash': spec_hash(AgentSpec.model_validate(edited))})
    (folder / 'design' / 'agent-draft.json').write_text(ops.dumps(written), encoding='utf-8')
    (folder / 'design' / 'spec-provenance').mkdir(parents=True, exist_ok=True)
    (folder / 'design' / 'spec' / 'v1.json').write_text(json.dumps({'v': 1, 'toggles': {}, 'system_prompt': built_spec.instructions}), encoding='utf-8')
    (folder / 'design' / 'spec-provenance' / 'v1.json').write_text(json.dumps({'version': 1, 'proposal_hash': source_hash, 'engine': {'version': 'x', 'commit': 'c'},
        'research': {}, 'resolved_defaults': {}, 'schema': 1, 'recorded_at': 'now'}), encoding='utf-8')
    store.commit_agent_binding(wid, expected_version=None, expected_agent_id=None, version=1, agent_id=f'agent_{wid}_1', reason='build', spec_hash=source_hash,
                               built={'built': True, 'agent_id': f'agent_{wid}_1', 'spec_version': 1, 'spec_ref': ref.model_dump(mode='json')}, key='build-key-1', spec_ref=ref, _kernel_manifest=manifest)
    store.set_agent_name(wid, name='Warranty agent', principal={'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id})
    pins = Pins(scope=dict(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=wid, subject_id=actor.subject_id))
    if sensitive_case:
        pins = pins.with_(cases=(pins.cases[0].model_copy(update={'privacy': 'sensitive'}), *pins.cases[1:]))
    synthetic = {'orders': [{'id': 1, 'tenant_id': actor.tenant_id, 'owner': actor.subject_id, 'note': f'{actor.tenant_id} lives in prose'}]} if world_names_owner else {}
    schema = {'engine': 'postgresql', 'schemas': []}
    if world_names_owner:
        schema = {'engine': 'postgresql', 'schemas': [{'name': 'demo', 'tables': [{'name': 'orders', 'columns': [{'name': key, 'type': 'text', 'nullable': False} for key in ('id', 'tenant_id', 'owner', 'note')],
                                                                                  'primary_keys': ['id'], 'foreign_keys': [], 'row_count': 1}]}]}
    fixture = {'schema': schema, 'sample_rows': {}, 'synthetic_rows': synthetic, 'recorded_responses': [],
               'knowledge_refs': await _refs(engine, actor, documents), 'provenance': 'synthetic:agentogami-demo-v1', 'privacy': 'normal', 'allowed_judge_providers': ['x']}
    normalized = normalize_fixture(fixture).model_dump(mode='json', by_alias=True)
    fixture_digest = digest(normalized)
    pins = pins.with_(fixture=(fixture_digest, fixture_digest))
    await evaluate(engine, pins, ref)
    set_digest = pins.manifest.sha256
    set_op, fixture_op = uuid4().hex, uuid4().hex
    async with engine.begin() as conn:
        scope_values = dict(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=wid)
        for case in pins.cases:
            payload = case.model_dump(mode='json')
            await conn.execute(insert(versions).values(version_key=digest([wid, 'case', digest(payload)]), version_id=digest(payload), revision=0, kind='case',
                payload=payload, sha256=digest(payload), approval_id='a1', op_id=set_op, state='approved', **scope_values))
        await conn.execute(insert(versions).values(version_key=digest([wid, 'set', set_digest]), version_id=set_digest, revision=0, kind='set', payload=pins.manifest.model_dump(mode='json'),
            sha256=set_digest, approval_id='a1', op_id=set_op, state='approved', **scope_values))
        await conn.execute(insert(versions).values(version_key=digest([wid, 'fixture', fixture_digest]), version_id=fixture_digest, revision=0, kind='fixture', payload=normalized,
            sha256=fixture_digest, approval_id='a1', op_id=fixture_op, state='approved', **scope_values))
        for op_id in (set_op, fixture_op):
            row = StateDb.operation_row(op_id=op_id, client_id=actor.client_id, tenant_id=actor.tenant_id, idempotency_key=op_id, run_id='run-' + op_id, tool_call_id='call-' + op_id)
            await conn.execute(insert(tables.operations).values(**row))
    from agentogami.kernel.runtime import workspace_lifecycle
    from agentogami.kernel.events.registry import WorkspaceAttribution
    from agentogami.contracts import Scope
    async with SqlUnitOfWorkFactory(engine)(Scope(client_id=actor.client_id, tenant_id=actor.tenant_id)) as uow:
        await workspace_lifecycle.register_workspace(uow, WorkspaceAttribution(workspace_id=wid, client_id=actor.client_id, tenant_id=actor.tenant_id,
                                                                               subject_id=actor.subject_id, kind='user'))
    return Source(wid=wid, actor=actor, ref=ref, documents=documents, source_ids=source_ids)


def _embedding(number, position):
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    return EmbeddingVector(MODEL, DIMENSIONS, tuple(vector(number * 10 + position)))


async def _refs(engine, actor, documents):
    from agentogami.capabilities.knowledge.store import chunk_rows
    from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression
    from sqlalchemy import select
    refs = []
    async with engine.connect() as conn:
        for document in documents:
            size = (await conn.execute(select(knowledge_bytes_expression()).where(chunk_rows.c.client_id == actor.client_id, chunk_rows.c.tenant_id == actor.tenant_id,
                chunk_rows.c.index_name == INDEX, chunk_rows.c.source_id == document['source_id']))).scalar_one()
            refs.append({'index_name': INDEX, 'source_id': document['source_id'], 'content_sha256': document['content'], 'chunk_count': document['chunks'], 'byte_count': int(size)})
    return refs


def ports_of(engine, products, *actors, composer=None, now=None, emails=None, retirement=None):
    from agentogami.hosts.agent_copy import Ports
    authority = Authority(*actors)
    evaluation = QualityEvaluation(units=Units(engine), fence=None, recovered_fence=None, authority=authority, products=products, clock=None, snapshot=None, client_root=None)
    return Ports(products=products, units=SqlUnitOfWorkFactory(engine), engine=engine, authority=authority, composer=composer or FakeComposer(), evaluation=evaluation,
                 currency='USD', client_root=None, client_id='c1', now=now, identity=None if emails is None else Identity(emails), retirement=retirement)


async def start_for(ports, actor, wid, *, request_key='key-1', language='en'):
    from agentogami.hosts.agent_copy import preview_own_agent, copy_own_agent
    view = await preview_own_agent(ports, actor, wid, language=language)
    assert view['ok'], view['refusals']
    return await copy_own_agent(ports, actor, wid, request_key=request_key, spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                                travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language=language), view
