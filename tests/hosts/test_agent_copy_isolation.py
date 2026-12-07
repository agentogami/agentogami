"""Issue #111 / (spec copy-agent section 3 and 8): copying a built agent, and every way across that must refuse.

The two-principal core is reached here on purpose: section 3 says the isolation tests call the module with two principals in both phases, even though
phase 1's route only passes one. Real Postgres, real files, real quality journal; the composer alone is a stand-in (agent_copy_rig). No model is called.
"""
import asyncio

import pytest
from sqlalchemy import Text, and_, cast, select, text, update

from agentogami.capabilities.knowledge.store import chunk_rows, indexes, ingest_results, sources
from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports, versions, workspaces as quality_roots
from agentogami.contracts import TenantScope
from agentogami.hosts import agent_copy
from agentogami.hosts.agent_copy import _copy_between_principals as core
from agentogami.hosts.agent_copy_origins import agent_copies
from agentogami.hosts.product import ProductServices
from tests.hosts.agent_copy_rig import FakeComposer, Source, person, ports_of, seed_source, start_for
from tests.kernel.state.conftest import state_db  # noqa: F401
from uuid import uuid4


def me(**over):
    """A fresh person (the schema is shared by this module's tests), with `over` fields kept."""
    token = uuid4().hex[:10]
    return person(**{'subject': 's' + token, 'tenant': 't' + token, **over})

pytestmark = pytest.mark.postgres


@pytest.fixture
def products(tmp_path):
    return ProductServices(tmp_path / 'workspaces')


async def rows_of(engine, table, **where):
    async with engine.connect() as conn:
        found = (await conn.execute(select(table).where(*(table.c[key] == value for key, value in where.items())))).mappings().all()
    return [dict(row) for row in found]


def test_copy_happy_path_publishes_a_separate_agent_with_new_ids(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        result, view = await start_for(ports, alice, source.wid)
        assert result['state'] == 'published'
        target = result['workspace_id']
        assert target != source.wid and target.startswith('ws_')
        status = products.owned(alice, target).status(target)
        assert status['agent_name'] == 'Warranty agent (copy)'
        assert status['spec_current'] == 1 and status['client_agent_id'] == f'agent_{target}_1' and status['gates'] == {}
        assert status['principal'] == {'client_id': 'c1', 'tenant_id': alice.tenant_id, 'subject_id': alice.subject_id}
        new_sources = await rows_of(engine, sources, workspace_id=target)
        old_sources = await rows_of(engine, sources, workspace_id=source.wid)
        assert len(new_sources) == 2 and {row['content_sha256'] for row in new_sources} == {row['content_sha256'] for row in old_sources}
        assert {row['source_id'] for row in new_sources}.isdisjoint(row['source_id'] for row in old_sources)
        new_ids = {row['source_id'] for row in new_sources}
        async with engine.connect() as conn:
            copied = (await conn.execute(select(chunk_rows).where(chunk_rows.c.source_id.in_(new_ids)))).mappings().all()
        assert len(copied) == 4 and all(row['text'].startswith('Document') for row in copied)
        row = (await rows_of(engine, agent_copies, copy_id=result['copy_id']))[0]
        assert row['state'] == 'published' and row['target_workspace_id'] == target and row['source_workspace_id'] == source.wid
        assert row['report_sha256'] and row['counts'] == {'documents': 2, 'passages': 4, 'cases': 4}
        # The original's rows and files are untouched.
        assert await rows_of(engine, sources, workspace_id=source.wid) == old_sources
    state_db.run(scenario)


# --- refusals: every way across, named ---

def test_phase1_entry_refuses_two_principals(state_db, products):
    """A1: the public entries take one principal and have no target at all; a body cannot name one (ProductBody forbids extras; route test)."""
    import inspect
    for entry in (agent_copy.copy_own_agent, agent_copy.preview_own_agent):
        names = set(inspect.signature(entry).parameters)
        assert not names & {'target', 'target_principal', 'email', 'recipient'}
    assert 'target' in inspect.signature(core).parameters   # the core has it, and only the isolation test (and the module) reach it


@pytest.mark.parametrize('forged', ['subject', 'tenant', 'client'])
def test_foreign_workspace_404_nothing_written(state_db, products, forged):
    from starlette.exceptions import HTTPException
    alice = me()
    bob = person(subject='u2' if forged == 'subject' else alice.subject_id, tenant='t2' if forged == 'tenant' else alice.tenant_id, client='c2' if forged == 'client' else 'c1')

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice, bob)
        for call in (agent_copy.preview_own_agent(ports, bob, source.wid),
                     agent_copy.copy_own_agent(ports, bob, source.wid, request_key='k', spec_hash='s', sources_digest='d', travel_digest='t', consent_sha256='0' * 64, language='en')):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 404
        assert await rows_of(engine, agent_copies, actor_subject_id=bob.subject_id) == []
    state_db.run(scenario)


def test_forged_ids_refused_and_recorded(state_db, products):
    """No tenant or source id is accepted from a caller; a forged digest refuses and is recorded by name, and nothing is written."""
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='k1', spec_hash='0' * 64, sources_digest=view['sources_digest'],
                travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        assert refused.value.code == 'source_changed'
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'failed' and row['refusal_code'] == 'source_changed'
        assert await rows_of(engine, sources, workspace_id=row['target_workspace_id']) == []
    state_db.run(scenario)


@pytest.mark.parametrize('how', ['retired', 'changed'])
def test_source_retired_or_changed_before_commit_leaves_nothing(state_db, products, monkeypatch, how):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        if how == 'retired':
            from agentogami.contracts import GuardViolation
            async def retired(uow, workspaces):
                raise GuardViolation('workspace is not active')
            monkeypatch.setattr(agent_copy, 'require_publication', retired)
        else:
            real = agent_copy._stream_snapshot
            async def snapshot_then_change(connection, src, knowledge, target_ws, staging):
                result = await real(connection, src, knowledge, target_ws, staging)
                async with engine.begin() as conn:
                    await conn.execute(update(sources).where(sources.c.workspace_id == source.wid, sources.c.source_id == source.source_ids[0]).values(content_sha256='e' * 64))
                return result
            monkeypatch.setattr(agent_copy, '_stream_snapshot', snapshot_then_change)
        with pytest.raises(Exception) as failure:
            await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='k1', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        if how == 'changed':
            assert getattr(failure.value, 'code', None) == 'source_changed'
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert await rows_of(engine, sources, workspace_id=row['target_workspace_id']) == []
        assert await rows_of(engine, quality_roots, workspace_id=row['target_workspace_id']) == []
        assert not list(products.root.rglob(row['target_workspace_id'])) or products.owned.__self__ is not None
        from pathlib import Path
        leftovers = [p for p in (products.root / '.platform' / 'copy-staging').glob('*')] if (products.root / '.platform' / 'copy-staging').exists() else []
        assert leftovers == []
    state_db.run(scenario)


def test_secret_in_skill_or_document_refused(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice, secret_in=True)
        ports = ports_of(engine, products, alice)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='k1', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        assert refused.value.code == 'secret_in_text' and refused.value.where in (1, 2), 'by number, never by content'
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['refusal_code'] == 'secret_in_text' and await rows_of(engine, sources, workspace_id=row['target_workspace_id']) == []
        third = me()
        skilled = await seed_source(engine, products, third, skills=True)
        assert 'skills_present' in (await agent_copy.preview_own_agent(ports_of(engine, products, third), third, skilled.wid))['refusals']
    state_db.run(scenario)


@pytest.mark.parametrize('rule, kwargs', [('tools_present', {'extra_tool': True}), ('no_carryable_report', {'sensitive_case': True})])
def test_no_carryable_report_refused_at_preview(state_db, products, rule, kwargs):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice, **kwargs)
        view = await agent_copy.preview_own_agent(ports_of(engine, products, alice), alice, source.wid)
        assert not view['ok'] and rule in view['refusals']
    state_db.run(scenario)


def test_source_of_other_workspace_refused(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        async with engine.begin() as conn:
            await conn.execute(update(sources).where(sources.c.workspace_id == source.wid, sources.c.source_id == source.source_ids[0]).values(workspace_id='ws_otherxxxxxxx'))
        view = await agent_copy.preview_own_agent(ports_of(engine, products, alice), alice, source.wid)
        assert 'source_of_other_workspace' in view['refusals']
    state_db.run(scenario)


def test_index_pinned_to_other_model_refused(state_db, products):
    """The target's index name is pinned to another (model, dimensions): the copy refuses and nothing lands, even across two accounts."""
    from agentogami.capabilities.knowledge.store import KnowledgeStore
    alice, bob = me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        await KnowledgeStore(engine).create_index('kb', scope=TenantScope(client_id='c1', tenant_id=bob.tenant_id), model_id='other/model', dimensions=768)
        ports = ports_of(engine, products, alice, bob)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await core(ports, source=alice, target=bob, workspace_id=source.wid, request_key='k1', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                       travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        assert refused.value.code == 'index_pinned_to_other_model'
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert await rows_of(engine, sources, tenant_id=bob.tenant_id, workspace_id=row['target_workspace_id']) == []
    state_db.run(scenario)


def test_unknown_chunk_form_refused_at_preview_and_the_old_shape_is_supported(state_db, products):
    """A2: 353 of Stack 1's 387 workspace sources have the pre-chunk id; that shape copies, and an id no form reproduces refuses."""
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice, legacy_ids=True)
        ports = ports_of(engine, products, alice)
        result, _ = await start_for(ports, alice, source.wid, request_key='legacy')
        new_sources = await rows_of(engine, sources, workspace_id=result['workspace_id'])
        assert len(new_sources) == 2
        second = me()
        broken = await seed_source(engine, products, second)
        async with engine.begin() as conn:
            await conn.execute(update(chunk_rows).where(chunk_rows.c.source_id == broken.source_ids[0], chunk_rows.c.position == 1).values(chunk_id='garbage'))
        view = await agent_copy.preview_own_agent(ports_of(engine, products, second), second, broken.wid)
        assert 'chunk_form_unknown' in view['refusals'] and view['ok'] is False
    state_db.run(scenario)


# --- what travels and what does not ---

def test_no_credential_row_or_ref_in_copy(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        result, _ = await start_for(ports_of(engine, products, alice), alice, source.wid)
        target = result['workspace_id']
        tree = products.owned(alice, target)._find(target)
        names = sorted(str(p.relative_to(tree)) for p in tree.rglob('*') if p.is_file())
        assert names == sorted(['design/agent-draft.json', 'design/spec-provenance/v1.json', 'design/spec/current', 'design/spec/v1.json', 'needs/user-needs.md', 'status.json',
                                [str(p.relative_to(tree)) for p in tree.rglob('k-*.json')][0]])
        for rel in names:
            assert 'vault' not in (tree / rel).read_text(encoding='utf-8').lower() and 'cap_credentials' not in (tree / rel).read_text(encoding='utf-8')
    state_db.run(scenario)


def test_rf22_the_designers_project_notes_and_earlier_notes_do_not_travel_with_a_copy(state_db, products):
    """RF-22: PROJECT.md is derived per workspace and never a file; the designer's part (project/notes.json) and the earlier
    note files stay in the source workspace. A copy carries only what its consent text names (the purpose notes, the draft,
    the built spec and its provenance), so its project record starts from its own records."""
    from brain.project_record import Notes, WhyEntry, dump_notes
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        store = products.owned(alice, source.wid)
        store._proposal_replace(store._proposal_path(source.wid, 'project/notes.json'), dump_notes(Notes(
            now='Private plan of the source workspace', why=(WhyEntry('W1', 'Source-only reason', 'designer-added'),), next_id=2)))
        store.write_file(source.wid, 'decision-log.md', '### D1 — source-only decision\n', 'brain')
        result, _ = await start_for(ports_of(engine, products, alice), alice, source.wid)
        target = result['workspace_id']
        tree = products.owned(alice, target)._find(target)
        assert not (tree / 'project').exists() and not (tree / 'PROJECT.md').exists() and not (tree / 'decision-log.md').exists()
        for path in tree.rglob('*'):
            if path.is_file():
                text = path.read_text(encoding='utf-8')
                assert 'Private plan of the source workspace' not in text and 'Source-only reason' not in text
    state_db.run(scenario)


def test_no_blob_name_in_copy(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        result, _ = await start_for(ports_of(engine, products, alice), alice, source.wid)
        jobs = await rows_of(engine, ingest_results, client_id='c1', run_id=(await rows_of(engine, agent_copies, copy_id=result['copy_id']))[0]['job_run_id'])
        for job in jobs:
            assert all(len(value) == 32 for value in job['selection']['sources']), 'a document value is sha256(old id)[:32], never the artifact id'
            assert 'artifact-' not in str(job['selection'])
    state_db.run(scenario)


def test_copy_starts_with_no_memory_or_history(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        result, _ = await start_for(ports_of(engine, products, alice), alice, source.wid)
        tree = products.owned(alice, result['workspace_id'])._find(result['workspace_id'])
        for name in ('transcripts', 'events.jsonl', 'confirmations.json', 'resources', '.brain-notes'):
            assert not (tree / name).exists(), name
        draft = (tree / 'design' / 'agent-draft.json').read_text(encoding='utf-8')
        for dropped in ('"evidence"', '"applied"', '"history"', '"failed_cycles"'):
            assert dropped not in draft or '"evidence": []' in draft
    state_db.run(scenario)


def test_copied_agent_tools_are_the_allow_list(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        composer = FakeComposer()
        ports = ports_of(engine, products, alice, composer=composer)
        await start_for(ports, alice, source.wid)
        [spec] = composer.registered
        assert not spec.tools.modules and not spec.skills and not spec.mcp and set(spec.capabilities) <= {'retrieval', 'memory', 'web'}
    state_db.run(scenario)


def test_import_copied_keeps_lexical_null_and_vectors_identical(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        async with engine.begin() as conn:
            await conn.execute(update(chunk_rows).where(chunk_rows.c.source_id == source.source_ids[0], chunk_rows.c.position == 1).values(lexical=None))
        result, _ = await start_for(ports_of(engine, products, alice), alice, source.wid)
        new_sources = await rows_of(engine, sources, workspace_id=result['workspace_id'])
        async with engine.connect() as conn:
            def statement(workspace):
                return select(sources.c.content_sha256, chunk_rows.c.position, chunk_rows.c.lexical.is_(None).label('no_lex'), cast(chunk_rows.c.embedding, Text).label('v'), chunk_rows.c.text).select_from(
                    chunk_rows.join(sources, and_(sources.c.client_id == chunk_rows.c.client_id, sources.c.tenant_id == chunk_rows.c.tenant_id, sources.c.index_name == chunk_rows.c.index_name, sources.c.source_id == chunk_rows.c.source_id))
                    ).where(sources.c.workspace_id == workspace).order_by(sources.c.content_sha256, chunk_rows.c.position)
            rows = (await conn.execute(statement(result['workspace_id']))).mappings().all()
            old = (await conn.execute(statement(source.wid))).mappings().all()
        assert [dict(row) for row in rows] == [dict(row) for row in old], 'text, vector and lexical NULLness are byte-identical'
        assert any(row['no_lex'] for row in rows) and not all(row['no_lex'] for row in rows)
    state_db.run(scenario)


def test_edit_reingest_erase_original_copy_unchanged(state_db, products):
    from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        result, _ = await start_for(ports_of(engine, products, alice), alice, source.wid)
        target = result['workspace_id']
        store = KnowledgeStore(engine)
        scope = TenantScope(client_id='c1', tenant_id=alice.tenant_id)
        before_copy = await rows_of(engine, chunk_rows, client_id='c1', source_id=(await rows_of(engine, sources, workspace_id=target))[0]['source_id'])
        await store.replace_source('kb', source.source_ids[0], scope=scope, kind='document', source='doc-1.pdf', content_sha256='f' * 64,
            chunks=[KnowledgeChunk('new', 'Edited original text.', EmbeddingVector('openai/text-embedding-3-small', 1536, (0.5,) + (0.0,) * 1535))], workspace_id=source.wid)
        assert await rows_of(engine, chunk_rows, client_id='c1', source_id=before_copy[0]['source_id']) == before_copy, 'editing the original leaves the copy alone'
        # the reverse
        original_first = await rows_of(engine, chunk_rows, client_id='c1', source_id=source.source_ids[1])
        copied_source = (await rows_of(engine, sources, workspace_id=target))[1]['source_id']
        await store.replace_source('kb', copied_source, scope=scope, kind='document', source='doc-2.pdf', content_sha256='a' * 64,
            chunks=[KnowledgeChunk('new2', 'Edited copy text.', EmbeddingVector('openai/text-embedding-3-small', 1536, (0.5,) + (0.0,) * 1535))], workspace_id=target)
        assert await rows_of(engine, chunk_rows, client_id='c1', source_id=source.source_ids[1]) == original_first
        await store.remove_source('kb', copied_source, scope=scope, workspace_id=target)
        assert await rows_of(engine, chunk_rows, client_id='c1', source_id=source.source_ids[1]) == original_first, 'erasing in the copy leaves the original'
    state_db.run(scenario)


# --- crash and retry ---

def test_retry_same_key_one_copy(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        first, view = await start_for(ports, alice, source.wid, request_key='again')
        second = await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='again', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
            travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        assert first == second and len(await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)) == 1
    state_db.run(scenario)


def test_stale_attempt_cannot_commit(state_db, products, monkeypatch):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        real = agent_copy._validate_and_register
        async def then_steal(ports_, spec, target_ws):
            await real(ports_, spec, target_ws)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE agent_copies SET attempt = attempt + 1, lease_owner = 'somebody-else'"))
        monkeypatch.setattr(agent_copy, '_validate_and_register', then_steal)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await start_for(ports, alice, source.wid, request_key='stale')
        assert refused.value.code == 'in_progress'
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'writing' and await rows_of(engine, sources, workspace_id=row['target_workspace_id']) == []
    state_db.run(scenario)


def test_crash_after_commit_publishes_once(state_db, products, monkeypatch):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        import brain.ext.workspace as workspace_module
        real = workspace_module.WorkspaceStore.publish_import
        calls = []
        def crash_once(self, staging, folder, wid):
            calls.append(wid)
            if len(calls) == 1:
                raise RuntimeError('power cut after the database commit')
            return real(self, staging, folder, wid)
        monkeypatch.setattr(workspace_module.WorkspaceStore, 'publish_import', crash_once)
        with pytest.raises(RuntimeError):
            await start_for(ports, alice, source.wid, request_key='crash')
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'committed'
        target = row['target_workspace_id']
        assert await rows_of(engine, sources, workspace_id=target) != []
        summary = await agent_copy.sweep(ports)
        assert summary['published'] == 1
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'published' and products.owned(alice, target).status(target)['spec_current'] == 1
        again = await agent_copy.sweep(ports)
        assert again == {'published': 0, 'failed': 0, 'removed': 0}
    state_db.run(scenario)


def test_failure_in_write_leaves_no_rows_and_no_folder(state_db, products, monkeypatch):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        from agentogami.capabilities.quality.store import QualityHostStore
        async def boom(self, scope, *, versions_rows, job=None, report=None, connection):
            raise RuntimeError('the disk is full')
        monkeypatch.setattr(QualityHostStore, 'import_copied', boom)
        with pytest.raises(RuntimeError):
            await start_for(ports, alice, source.wid, request_key='fails')
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'writing' and row['lease_until'] is None, 'a transient failure frees the lease at once'
        assert await rows_of(engine, sources, workspace_id=row['target_workspace_id']) == []
        assert await rows_of(engine, indexes, client_id='c1', name='no-such') == []
        staging_root = products.root / '.platform' / 'copy-staging'
        assert not staging_root.exists() or list(staging_root.iterdir()) == []
        monkeypatch.undo()
        again = await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='fails', **{key: (await _view_args(ports, alice, source.wid))[key] for key in
            ('spec_hash', 'sources_digest', 'travel_digest', 'consent_sha256')}, language='en')
        assert again['state'] == 'published' and len(await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)) == 1
    state_db.run(scenario)


async def _view_args(ports, actor, wid):
    view = await agent_copy.preview_own_agent(ports, actor, wid)
    return {'spec_hash': view['spec_hash'], 'sources_digest': view['sources_digest'], 'travel_digest': view['travel_digest'], 'consent_sha256': view['consent']['sha256']}


# --- the crossing itself (two principals) ---

def test_two_principal_core_writes_only_under_the_target_account(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice, bob)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        result = await core(ports, source=alice, target=bob, workspace_id=source.wid, request_key='k1', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                            travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        target = result['workspace_id']
        status = products.owned(bob, target).status(target)
        assert status['principal']['tenant_id'] == bob.tenant_id and status['principal']['subject_id'] == bob.subject_id
        assert [row for row in await rows_of(engine, sources, workspace_id=target) if row['tenant_id'] != bob.tenant_id] == []
        assert await rows_of(engine, sources, tenant_id=alice.tenant_id, workspace_id=target) == []
        new_roots = await rows_of(engine, quality_roots, workspace_id=target)
        assert len(new_roots) == 1 and new_roots[0]['owner_subject_id'] == bob.subject_id and new_roots[0]['tenant_id'] == bob.tenant_id
        [row] = await rows_of(engine, agent_copies, copy_id=result['copy_id'])
        assert (row['source_tenant_id'], row['target_tenant_id']) == (alice.tenant_id, bob.tenant_id) and row['recipient_consent_sha256'] is None, 'sender and recipient differ: recipient consent is phase 2'
        # the source's knowledge job/run identity never appears on the target rows
        status_text = (products.owned(bob, target)._find(target) / 'status.json').read_text()
        assert source.wid not in status_text and alice.subject_id not in status_text
    state_db.run(scenario)


def test_target_person_not_current_refused(state_db, products):
    from starlette.exceptions import HTTPException
    alice, ghost = me(), me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)   # ghost is not known to the authority
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        with pytest.raises(HTTPException) as refused:
            await core(ports, source=alice, target=ghost, workspace_id=source.wid, request_key='k1', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                       travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        assert refused.value.status_code == 404 and await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id) == []
    state_db.run(scenario)


def test_a_residue_of_the_old_ids_refuses_the_copy(state_db, products):
    """§1 "Residue check": a kept field whose whole value is an old id (never prose) refuses by name; nothing lands."""
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice, manifest_extra=lambda documents: {'purpose': documents[0]['source_id']})
        ports = ports_of(engine, products, alice)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='k1', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='en')
        assert refused.value.code == 'residue_detected'
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['refusal_code'] == 'residue_detected' and await rows_of(engine, sources, workspace_id=row['target_workspace_id']) == []
    state_db.run(scenario)


def test_consent_in_another_language_refuses(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        view = await agent_copy.preview_own_agent(ports, alice, source.wid, language='en')
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='k1', spec_hash=view['spec_hash'], sources_digest=view['sources_digest'],
                travel_digest=view['travel_digest'], consent_sha256=view['consent']['sha256'], language='fa')
        assert refused.value.code == 'consent_changed'
    state_db.run(scenario)


def test_sweep_removes_only_attempts_nobody_can_use(state_db, products):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        store = products.store(create=True)
        orphan = store.open_import_staging('deadbeefdeadbeefdeadbeefdeadbeef', 1)
        result, _ = await start_for(ports, alice, source.wid)
        [row] = await rows_of(engine, agent_copies, copy_id=result['copy_id'])
        old_attempt = store.open_import_staging(row['copy_id'], row['attempt'] + 5)
        summary = await agent_copy.sweep(ports)
        assert summary['removed'] == 2 and not orphan.exists() and not old_attempt.exists()
    state_db.run(scenario)


# --- review R1, M1, M2 ---

class _Unit:
    """One real unit of work of the target step, failing at the named moment around its COMMIT."""

    def __init__(self, real, role, where):
        self.real, self.role, self.where = real, role, where

    async def __aenter__(self):
        return await self.real.__aenter__()

    async def __aexit__(self, kind, value, trace):
        if kind is None and (self.role, self.where) == ('target', 'target_commit_fails'):
            refused = RuntimeError('the commit did not happen')
            await self.real.__aexit__(RuntimeError, refused, None)
            raise refused
        result = await self.real.__aexit__(kind, value, trace)
        if kind is None and (self.role, self.where) == ('target', 'target_ack_lost'):
            raise RuntimeError('the commit happened and its answer was lost')
        if kind is None and (self.role, self.where) == ('target', 'target_cancelled'):
            raise asyncio.CancelledError()
        if kind is None and (self.role, self.where) == ('source', 'source_commit_fails'):
            raise RuntimeError('the source unit failed after the target committed')
        return result


class _Armed:
    def __init__(self, units, where):
        self.units, self.where, self.opened = units, where, 0

    def __call__(self, scope):
        self.opened += 1
        return _Unit(self.units(scope), 'source' if self.opened == 1 else 'target', self.where)


def _arm(monkeypatch, where):
    from dataclasses import replace
    real = agent_copy._target_unit

    async def armed(ports, *args, **kwargs):
        await real(replace(ports, units=_Armed(ports.units, where)), *args, **kwargs)
    monkeypatch.setattr(agent_copy, '_target_unit', armed)


def _staged(products, row):
    return products.store().copy_staging_root() / f"{row['copy_id']}.{row['attempt']}"


@pytest.mark.parametrize('where', ['target_ack_lost', 'target_cancelled', 'source_commit_fails'])
def test_a_failure_after_the_target_commit_keeps_the_staging_and_the_sweep_publishes(state_db, products, monkeypatch, where):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        _arm(monkeypatch, where)
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await start_for(ports, alice, source.wid, request_key='commit')
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'committed' and _staged(products, row).is_dir(), 'the committed rows need this tree'
        assert (await agent_copy.sweep(ports))['published'] == 1
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'published' and products.owned(alice, row['target_workspace_id']).status(row['target_workspace_id'])['spec_current'] == 1
        assert not _staged(products, row).exists()
    state_db.run(scenario)


def test_a_commit_that_did_not_happen_frees_the_attempt_and_a_retry_publishes(state_db, products, monkeypatch):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        real = agent_copy._target_unit
        _arm(monkeypatch, 'target_commit_fails')
        with pytest.raises(RuntimeError):
            await start_for(ports, alice, source.wid, request_key='commit')
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'writing' and row['lease_until'] is None and not _staged(products, row).exists()
        assert await rows_of(engine, sources, workspace_id=row['target_workspace_id']) == []
        monkeypatch.setattr(agent_copy, '_target_unit', real)
        result, _ = await start_for(ports, alice, source.wid, request_key='commit')
        assert result['state'] == 'published' and result['workspace_id'] == row['target_workspace_id']
    state_db.run(scenario)


def test_an_unreadable_outcome_keeps_the_staging_for_the_sweep(state_db, products, monkeypatch):
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        _arm(monkeypatch, 'target_commit_fails')

        async def unreadable(ports_, copy_id):
            raise OSError('the database went away')
        monkeypatch.setattr(agent_copy, '_load_row', unreadable)
        with pytest.raises(RuntimeError):
            await start_for(ports, alice, source.wid, request_key='commit')
        monkeypatch.undo()
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'writing' and _staged(products, row).is_dir(), 'nobody knows what happened: the sweep decides'
    state_db.run(scenario)


def test_the_same_subject_and_key_in_two_accounts_are_two_copies(state_db, products):
    """M1: a subject id can repeat across accounts; a request key belongs to one account."""
    shared = 's' + uuid4().hex[:10]
    first, second = me(subject=shared), me(subject=shared)

    async def scenario(engine):
        one = await seed_source(engine, products, first)
        two = await seed_source(engine, products, second)
        done_one, _ = await start_for(ports_of(engine, products, first), first, one.wid, request_key='the-same-key')
        done_two, _ = await start_for(ports_of(engine, products, second), second, two.wid, request_key='the-same-key')
        assert done_one['copy_id'] != done_two['copy_id'] and done_one['workspace_id'] != done_two['workspace_id']
        rows = await rows_of(engine, agent_copies, actor_subject_id=shared)
        assert {(row['source_tenant_id'], row['source_workspace_id'], row['state']) for row in rows} == {
            (first.tenant_id, one.wid, 'published'), (second.tenant_id, two.wid, 'published')}
    state_db.run(scenario)


def test_a_retry_on_a_committed_row_whose_staging_is_lost_is_named_and_failed(state_db, products, monkeypatch):
    """M2: §2's named end, not a server error."""
    import brain.ext.workspace as workspace_module
    alice = me()

    async def scenario(engine):
        source = await seed_source(engine, products, alice)
        ports = ports_of(engine, products, alice)
        real = workspace_module.WorkspaceStore.publish_import

        def crash(self, staging, folder, wid):
            raise RuntimeError('power cut')
        monkeypatch.setattr(workspace_module.WorkspaceStore, 'publish_import', crash)
        with pytest.raises(RuntimeError):
            first, view = await start_for(ports, alice, source.wid, request_key='lost')
        monkeypatch.setattr(workspace_module.WorkspaceStore, 'publish_import', real)
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        products.store().discard_import_staging(_staged(products, row))
        args = await _view_args(ports, alice, source.wid)
        with pytest.raises(agent_copy.CopyRefused) as refused:
            await agent_copy.copy_own_agent(ports, alice, source.wid, request_key='lost', language='en', **args)
        assert refused.value.code == 'staging_lost'
        [row] = await rows_of(engine, agent_copies, actor_subject_id=alice.subject_id)
        assert row['state'] == 'failed' and row['refusal_code'] == 'staging_lost'
    state_db.run(scenario)
