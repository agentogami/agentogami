"""Live round 3 (2026-11-18, uc06 on Haiku 5.5): a test world that pins none of the documents a built agent reads.

Unit level (the kernel-level refusals at stage, approval and admission are tests/hosts/test_world_unpinned_knowledge_pg.py):

1. what the build reads: `knowledge_scope.required_world_refs` over real sources (Postgres);
2. the refusal's words: which argument, the refs to copy, get_sample_world, and a bound for a long list;
3. the world's own refusal is its own class (`WorldKnowledgeNotPinned`), still a GuardViolation with the same message;
4. a case whose run failed with that class ends at once, undecided, with a line that names the test world's fault (not the model
   service, not the agent), and is never run again: a rerun in the same world meets the same refusal and spends money;
5. the report: the status line says why, in words the brain and the client can act on, and counts it apart from the other causes;
6. the ratchet: the class name the grading reads is the exception's own name.
No model call.
"""
import json
from types import SimpleNamespace

import pytest

from agentogami.hosts import knowledge_scope
from agentogami.hosts.knowledge_scope import WORLD_PINS_LISTED_MAX, unpinned_world_text
from tests.hosts.test_round13_review_grading import ANSWERS, _failed, _starter, _attempt_of

REFS = tuple({'index_name': 'client-knowledge', 'source_id': f'doc-{n:02d}', 'content_sha256': 'a' * 64, 'chunk_count': 5,
              'byte_count': 21758} for n in range(3))


# ---- 2. the words ------------------------------------------------------------------------------------------------------------

def test_the_refusal_names_the_argument_the_documents_and_the_way_to_copy_them():
    text = unpinned_world_text(REFS, head='quality fixture', then='Then stage it again.')
    assert text.startswith('quality fixture pins no documents (knowledge_refs is empty), but the built agent reads 3 documents')
    assert 'a fault of the test world, not of the agent' in text and 'get_sample_world' in text and text.endswith('Then stage it again.')
    copied = text.split('copy exactly these knowledge_refs: ')[1].rsplit('. Then', 1)[0]
    assert json.loads(copied) == [dict(ref) for ref in REFS], 'the refs in the text are exactly the ones to pin'
    assert 'reads 1 document and' in unpinned_world_text(REFS[:1], head='x', then='y')


def test_a_long_list_is_named_by_count_and_never_printed_whole():
    many = tuple({**REFS[0], 'source_id': f'doc-{n:03d}'} for n in range(WORLD_PINS_LISTED_MAX + 1))
    text = unpinned_world_text(many, head='evaluation: the test world', then='Then call eval_run again.')
    assert f'reads {len(many)} documents' in text and 'doc-000' not in text and 'get_sample_world returns all of them' in text
    assert len(text) < 1200, 'a refusal stays a sentence, not a dump'
    assert 'doc-00' in unpinned_world_text(many[:WORLD_PINS_LISTED_MAX], head='x', then='y'), 'up to the bound the refs are printed'


# ---- 1. what the build reads ---------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_documents_a_build_reads_are_its_own_ready_sources_in_this_workspace_and_nothing_else(pg_schema):
    """The refs the world must pin come from the build's own spec and this workspace's ready sources (`agent_knowledge_refs`), as
    `get_sample_world` mints them. A build with no retrieval, a customer agent with no list, another workspace's source and a source
    that is not ready read nothing, so nothing is demanded of the world."""
    from sqlalchemy import update
    from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, sources
    from agentogami.contracts import AgentSpec, TenantScope
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    from agentogami.kernel.state.migrate import upgrade
    from agentogami.testing.db import isolated_schema, run_async

    scope = TenantScope(client_id='client', tenant_id='tenant')
    principal = SimpleNamespace(client_id='client', tenant_id='tenant')

    def manifest(audience='internal', retrieval=True):
        spec = {'spec_version': 1, 'name': 'a', 'version': '1', 'profile': 'assist', 'audience': audience,
                'models': {'main': {'model': 'p:m', 'max_output_tokens': 10}}, 'instructions': 'x',
                'capabilities': {'retrieval': {'index': 'manuals'}} if retrieval else {}}
        return {'spec': AgentSpec.model_validate(spec).model_dump(mode='json')}

    async def scenario(engine):
        await upgrade(engine, contract=True)
        store = KnowledgeStore(engine)
        await store.create_index('manuals', scope=scope, model_id='offline', dimensions=768)
        vec = EmbeddingVector('offline', 768, (1.0,) + (0.0,) * 767)
        for source_id, workspace in (('mine', 'w1'), ('theirs', 'w2'), ('pending', 'w1')):
            await store.replace_source('manuals', source_id, scope=scope, kind='document', source=source_id + '.md',
                content_sha256='1' * 64, workspace_id=workspace, chunks=[KnowledgeChunk(source_id + '-1', 'text', vec)])
        async with engine.begin() as conn:
            await conn.execute(update(sources).where(sources.c.source_id == 'pending').values(status='pending'))
        async with engine.connect() as conn:
            found = await knowledge_scope.required_world_refs(conn, principal, 'w1', manifest())
            assert [ref['source_id'] for ref in found] == ['mine'] and found[0]['index_name'] == 'manuals'
            assert found[0]['chunk_count'] == 1 and found[0]['byte_count'] > 0
            assert await knowledge_scope.required_world_refs(conn, principal, 'w1', manifest(retrieval=False)) == ()
            assert await knowledge_scope.required_world_refs(conn, principal, 'w1', manifest('customer')) == ()
            assert await knowledge_scope.required_world_refs(conn, principal, 'w3', manifest()) == ()

    async def go():
        with isolated_schema(pg_schema.url) as schema:
            engine = schema.engine()
            try:
                await scenario(engine)
            finally:
                await engine.dispose()
    run_async(go())


# ---- 3. the world's own refusal -------------------------------------------------------------------------------------------------

def test_the_world_refuses_an_unpinned_index_with_its_own_class_and_the_same_words(monkeypatch):
    """Still a GuardViolation (a tool's guard failure ends the run as before) with the message it always had; the class name is what
    the run's failure records, so grading can tell this fault of the test world from any other GuardViolation."""
    import contextlib
    import asyncio
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.contracts import GuardViolation, SpecRef, TenantScope
    from agentogami.hosts import test_world

    async def authorize(connection, selected):
        raise AssertionError('no authorisation is read')
    scope = QualityScope(client_id='c', tenant_id='t', workspace_id='w1', subject_id='u1')
    world = test_world.TestWorldHost(QualityHostStore(None, authorize=authorize), scope=scope,
                                     target_ref=SpecRef(client_id='c', name='a', version='1', spec_hash='0' * 64))
    action = SimpleNamespace(prepared=SimpleNamespace(tool='list_knowledge'))
    monkeypatch.setattr(test_world, 'authorized_action', lambda: action)

    @contextlib.asynccontextmanager
    async def access(given, *, reading=False):
        yield (SimpleNamespace(resource_name='quality_x'), SimpleNamespace(knowledge_refs=[]), None)
    world.access = access

    async def ask():
        async with world.knowledge_access('manuals', TenantScope(client_id='c', tenant_id='t'), None, .1, 'legacy'):
            raise AssertionError('an unpinned index was served')
    with pytest.raises(test_world.WorldKnowledgeNotPinned, match='test world knowledge index not pinned') as refused:
        asyncio.run(ask())
    assert isinstance(refused.value, GuardViolation)


# ---- 4. the case ends at once, named, and is not run again ---------------------------------------------------------------------

def test_a_case_whose_agent_searched_an_unpinned_world_ends_at_once_named_and_is_never_run_again():
    from agentogami.hosts.quality_driver import next_slot
    from agentogami.hosts.quality_evidence import (RUN_INCOMPLETE, RUN_RETRY, WORLD_UNPINNED, WORLD_UNPINNED_HEAD,
                                                 WORLD_UNPINNED_LINE, grade_attempt, world_unpinned_cases)
    evidence = _failed(WORLD_UNPINNED)
    first = grade_attempt(_starter(ANSWERS, evidence, retry=0), evidence)
    assert (first.result, first.incomplete, first.evidence) == ('indeterminate', True, (WORLD_UNPINNED_LINE,))
    assert first.evidence[0].startswith(WORLD_UNPINNED_HEAD) and 'says nothing about your agent' in first.evidence[0]
    assert 'knowledge_refs' in first.evidence[0] and 'get_sample_world' in first.evidence[0]
    assert RUN_RETRY.split('(')[0] not in first.evidence[0] and RUN_INCOMPLETE.split('(')[0] not in first.evidence[0]
    schedule = (first.case_version_id,)
    attempt = _attempt_of(SimpleNamespace(grade=first))
    assert next_slot(schedule, (attempt,)) == ('complete',), 'no second paid run in the same world'
    assert world_unpinned_cases([{'evidence': [WORLD_UNPINNED_LINE]}, {'evidence': ['failed: wrong']}, {}]) == 1


def test_any_other_guard_failure_is_still_run_once_more_as_before():
    """The control: only the unpinned world is final at once; a GuardViolation of another kind keeps the rerun rule."""
    from agentogami.hosts.quality_evidence import RUN_RETRY, grade_attempt
    evidence = _failed('GuardViolation')
    first = grade_attempt(_starter(ANSWERS, evidence, retry=0), evidence)
    assert (first.result, first.evidence) == ('invalid', (RUN_RETRY.format('GuardViolation'),))


def test_the_class_name_grading_reads_is_the_exceptions_own():
    from agentogami.hosts.quality_evidence import WORLD_UNPINNED
    from agentogami.hosts.test_world import WorldKnowledgeNotPinned
    assert WorldKnowledgeNotPinned.__name__ == WORLD_UNPINNED


# ---- 5. the report says why -----------------------------------------------------------------------------------------------------

def test_the_status_line_names_the_test_world_as_the_cause_apart_from_the_model_service_and_the_agent():
    from brain.phases import _evaluation_fact
    totals = {'passed': 5, 'failed': 0, 'undecided': 0, 'no_result': 12, 'invalid': 0, 'of': 17}
    base = {'evaluation_id': 'e1', 'phase': 'completed', 'totals': totals, 'platform_safety': 6}
    text = _evaluation_fact({**base, 'world_unpinned': 12})
    assert ("12 had no result because the test world pins no documents for the agent's knowledge, a fault of the test world and not "
            "of the agent or the model service") in text, text
    assert 'failed twice' not in text and 'in transport' not in text and "agent's side" not in text
    mixed = _evaluation_fact({**base, 'world_unpinned': 10, 'run_failed_incomplete': 2, 'run_failed_classes': {'Fatal': 2}})
    assert '10 had no result because the test world pins no documents' in mixed
    assert '2 had no result because its run failed twice with Fatal' in mixed, 'each cause is counted on its own'
    assert 'pins no documents' not in _evaluation_fact({**base, 'world_unpinned': 0})



def test_the_status_line_does_not_send_the_client_to_a_button_that_is_refused():
    """Important 2: with `world_unpinned` and a build that has documents to pin (`world_fixable` True) the closing sentence says a start
    is refused until the world pins them; without `world_unpinned` the Quality tab sentence is the one it always was."""
    from brain.phases import _evaluation_fact
    totals = {'passed': 5, 'failed': 0, 'undecided': 0, 'no_result': 2, 'invalid': 0, 'of': 7}
    base = {'evaluation_id': 'e1', 'phase': 'completed', 'totals': totals, 'platform_safety': 6}
    blocked = _evaluation_fact({**base, 'world_unpinned': 2, 'world_fixable': True})
    assert 'the client can run it again from the Test report in Talk' not in blocked
    assert blocked.endswith("a start before then is refused."), blocked
    plain = _evaluation_fact({**base, 'run_failed_incomplete': 2, 'run_failed_classes': {'Fatal': 2}})
    assert plain.endswith('the client can run it again from the Test report in Talk.')


def test_the_status_line_says_only_what_the_host_read_about_whether_the_build_has_documents():
    """Review of a9f22903 and of 5271f836 (I-1): admission refuses a start only when the build reads documents the world could pin
    (`quality_evaluation`: `required_world_refs`). `world_fixable` True: the line says so. False (no ready document): nothing is
    refused, the documents come first. None (not read), absent or a non-bool: no claim at all, as the Next move makes none (it would
    send a client with ready documents to wait for them, and never to the fix)."""
    from brain.phases import _evaluation_fact
    totals = {'passed': 5, 'failed': 0, 'undecided': 0, 'no_result': 2, 'invalid': 0, 'of': 7}
    base = {'evaluation_id': 'e1', 'phase': 'completed', 'totals': totals, 'platform_safety': 6, 'world_unpinned': 2}
    quality_tab = 'the client can run it again from the Test report in Talk'
    false = _evaluation_fact({**base, 'world_fixable': False})
    assert false.endswith("once the agent's documents are ready.") and 'refused' not in false and quality_tab not in false, false
    for unread in ({**base, 'world_fixable': None}, base, {**base, 'world_fixable': 'yes'}, {**base, 'world_fixable': 1}):
        text = _evaluation_fact(unread)
        assert text.endswith(' It cannot pass until a new self-test decides every case.'), text
        assert 'refused' not in text and 'documents are ready' not in text and quality_tab not in text, text
    true = _evaluation_fact({**base, 'world_fixable': True})
    assert true.endswith("a start before then is refused.") and 'documents are ready' not in true


def test_a_report_stored_before_the_class_existed_is_counted_when_the_host_reads_both_facts():
    """Important 2: "its run failed twice (GuardViolation)" for a world that pins no refs, of a build that reads documents, is the
    unpinned world's (the live workspace's report). Not when either fact is unread or false."""
    from agentogami.hosts.quality_evidence import attribute_old_world_failures
    twice = {'GuardViolation': 11, 'Fatal': 1}
    assert attribute_old_world_failures(twice, 0, 0, REFS) == (11, {'Fatal': 1})
    assert attribute_old_world_failures(twice, 2, 0, REFS) == (13, {'Fatal': 1})
    assert attribute_old_world_failures(twice, 0, 3, REFS) == (0, twice), 'the world pins documents: a GuardViolation is another fault'
    assert attribute_old_world_failures(twice, 0, 0, ()) == (0, twice), 'the build reads none: nothing a world could have pinned'
    assert attribute_old_world_failures(twice, 0, None, ()) == (0, twice), 'unread: no claim'
    assert attribute_old_world_failures({'Fatal': 1}, 0, 0, REFS) == (0, {'Fatal': 1})
