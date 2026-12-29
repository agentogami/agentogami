"""A self-test whose test data was put together before a document of the agent was replaced.

The approved test data names each document by content hash. After a replacement no question of such a test could be asked: every one ended
as "not graded" after its wait, and the page said that the questions "were answered". Now the start says at once, before any run, which
document it is and what to do. The approved test data itself is never rewritten, and no other text is ever read into the test.

The real kernel, approvals, admission, test world and driver; the built agent is scripted. Which documents the build reads is a fixed
answer, as in tests/hosts/test_world_unpinned_knowledge_pg.py.
"""
import hashlib

import pytest
from sqlalchemy import func, select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_autopilot_window import _drive, _no_deployment_judge  # noqa: F401
from test_brain_mounting_union import _serve
from test_improve_after_build import _built
from test_promised_self_test import _publish
from test_rebuild_selftest import _jobs
from test_returned_version_self_test import _quality, _start, _tested
from test_self_test_after_a_rebuild import _agent
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows, sources
from agentogami.capabilities.quality.tables import evaluation_attempt_states, versions
from agentogami.contracts import SpecRef, TenantScope
from agentogami.hosts import knowledge_scope
from agentogami.hosts.spec_approval import SERVING_SUBJECT, record_spec_decision
from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
INDEX, NAME = 'client-knowledge', 'prices.txt'
OLD, NEW = 'Roses cost 5 euros.', 'Roses cost 7 euros.'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Shop:
    """One built agent that reads one document, its approved test data, and what its owner does with the document."""

    def __init__(self, api, kernel, products, wid, settings):
        self.api, self.kernel, self.products, self.wid = api, kernel, products, wid
        self.owner, self.scope = _who(settings.client_id), TenantScope(client_id=settings.client_id, tenant_id='t1')
        self.source, self.knowledge = 'doc-' + wid, KnowledgeStore(kernel.host.engine)

    async def write(self, text, *, wid=None, status='ready'):
        """The document as a replacement writes it: the same source id, the new content and its hash. Two chunks for the new text."""
        parts = [text] if text == OLD else [text, 'Lilies too.']
        await self.knowledge.replace_source(INDEX, self.source, scope=self.scope, kind='document', source=NAME, workspace_id=wid or self.wid,
            content_sha256=sha(text), status=status, chunks=[] if status != 'ready' else [KnowledgeChunk(f'{self.source}-{sha(text)[:6]}-{n}', part,
                EmbeddingVector('offline', 768, (1.,) + (0.,) * 767)) for n, part in enumerate(parts)])

    async def ref(self):
        async with self.kernel.host.engine.connect() as conn:
            now = (await conn.execute(select(sources.c.content_sha256).where(sources.c.source_id == self.source))).scalar_one()
            count, size = (await conn.execute(select(func.count(), knowledge_bytes_expression()).select_from(chunk_rows).where(
                chunk_rows.c.source_id == self.source))).one()
        return {'index_name': INDEX, 'source_id': self.source, 'content_sha256': now, 'chunk_count': int(count), 'byte_count': int(size)}

    def confirm(self, text, key='refresh', *, who=None):
        """What a Refresh leaves on the ledger: the owner's decision and, on its record, the content each document had at the click."""
        store = self.products.store()
        ref = SpecRef.model_validate(store.status(self.wid)['spec_ref'])
        record_spec_decision(store, self.wid, who or self.owner, ref, decision='confirm', request_id=key, subject=SERVING_SUBJECT)
        store.remember_result(self.wid, key, {**(store.recall_result(self.wid, key) or {}), 'golive': {'documents': {self.source: sha(text)}}})

    async def test_data(self):
        async with self.kernel.host.engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(select(versions).where(
                versions.c.workspace_id == self.wid, versions.c.kind == 'fixture'))).mappings()]

    async def run(self, key):
        """Press "Run the self-test again" and let it run. The report's rows."""
        await _tested(self.api, self.kernel, self.products, self.wid, key)
        return (await _quality(self.api, self.wid))['report']

    async def refused(self, key):
        """The sentence of a start that is refused before anything exists for it."""
        before = len(await _jobs(self.kernel, self.wid))
        found = await _start(self.api, self.wid, key)
        assert found.status_code == 409, found.text
        assert len(await _jobs(self.kernel, self.wid)) == before, 'a refused start made a test'
        return found.json()['detail']


def shop(brain_api_db, tmp_path, brain_client, monkeypatch, body):
    """Run `body(shop)` with an agent whose test data was put together with the document's old text."""
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE])
    reads = []

    async def required(connection, principal, workspace_id, manifest):
        return tuple(reads)
    monkeypatch.setattr(knowledge_scope, 'required_world_refs', required)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            made = Shop(api, kernel, products, wid, settings)
            await made.knowledge.create_index(INDEX, scope=made.scope, model_id='offline', dimensions=768)
            await made.write(OLD)
            reads.append(await made.ref())
            for call in source._replies:
                if getattr(call, 'name', '') in ('stage_quality_fixture', 'approve_quality_fixture'):
                    call.args['payload']['knowledge_refs'] = [dict(reads[0])]
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            await body(made)
    run_async(scenario())


def asked(report):
    """Every question was put to the agent: each has a result of its own and cost something. (No checker is set up here, so none passes.)"""
    totals = report['totals']
    return totals['of'] > 0 and totals['invalid'] == 0 and report['current']['cost']['settled'] > 0


REPLACED = ('The self-test was not started, because this was replaced after the test was put together: prices.txt. The questions of the test were '
            'made for the earlier file. Ask the Brain to build the agent again, with a test for the documents it has now.')


def test_a_test_put_together_before_a_replacement_does_not_start_and_says_which_file(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The unchanged document runs as before. Replaced, the start is refused by name, before anything exists for the test; also when the owner
    confirmed the new file for the live agent, because the expected answers were written from the earlier one."""
    async def body(shop):
        first = await shop.run('before')
        assert asked(first), first
        approved = await shop.test_data()
        await shop.write(NEW)
        assert await shop.refused('replaced') == REPLACED
        shop.confirm(NEW)
        assert await shop.refused('replaced-and-refreshed') == REPLACED
        assert await shop.test_data() == approved, 'the approved test data was rewritten'
        await shop.write(OLD)
        assert asked(await shop.run('old-text-again')), 'the text of the test is back'
    shop(brain_api_db, tmp_path, brain_client, monkeypatch, body)


def test_a_document_that_is_gone_of_another_workspace_or_without_text_is_said_in_plain_words(brain_api_db, brain_client, tmp_path, monkeypatch):
    from sqlalchemy import delete

    async def body(shop):
        again = ' Ask the Brain to build the agent again, with a test for the documents it has now.'
        gone = ('The self-test was not started, because the agent no longer has a document the test was put together with: a document without a '
                'name.' + again)
        await shop.write('', status='no-text')
        assert await shop.refused('no-text') == (
            'The self-test was not started, because there is no readable text at the moment in: prices.txt. Replace the file with one that has '
            'text.' + again)
        async with shop.kernel.host.engine.begin() as conn:
            await conn.execute(delete(sources).where(sources.c.source_id == shop.source))
        assert await shop.refused('gone') == gone
        await shop.write(NEW, wid='another-workspace')
        assert await shop.refused('foreign') == gone, 'nothing is said of a document of another workspace, not even its name'
    shop(brain_api_db, tmp_path, brain_client, monkeypatch, body)


def test_a_scan_that_is_still_being_read_says_to_try_again_in_a_moment(brain_api_db, brain_client, tmp_path, monkeypatch):
    """A replacement by a scan is stored without text at once and read afterwards. Only while that reading goes on is waiting the advice."""
    async def body(shop):
        async def job(text, reason=None):
            await shop.knowledge.set_ocr_job(INDEX, shop.source, scope=shop.scope, workspace_id=shop.wid, content_sha256=sha(text), reason=reason,
                document={'name': NAME, 'blob': {}}, pages=[{'page': 1, 'lang': 'eng', 'quality': 0.1, 'words': 2}])
        await shop.write(NEW, status='no-text')
        await job(NEW)
        assert await shop.refused('reading') == 'The self-test was not started, because this is still being read: prices.txt. Try again in a moment.'
        for key, text, reason in (('reading-is-off', NEW, 'ocr-off'), ('job-of-an-earlier-file', OLD, None)):
            await job(text, reason)
            assert 'there is no readable text at the moment in: prices.txt.' in await shop.refused(key), key
    shop(brain_api_db, tmp_path, brain_client, monkeypatch, body)


async def _tries(shop):
    async with shop.kernel.host.engine.connect() as conn:
        return set((await conn.execute(select(evaluation_attempt_states.c.retry))).scalars().all())


def test_a_document_replaced_after_the_start_ends_the_test_with_the_reason(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The start found the document as approved; a replacement came before the questions. None was asked, none is tried
    twice, and nothing says that they were answered."""
    async def body(shop):
        started = await _start(shop.api, shop.wid, 'race')
        assert started.status_code == 202, started.text
        await shop.write(NEW)
        [job] = await _jobs(shop.kernel, shop.wid)
        await _drive(shop.kernel, shop.products, job)
        report = (await _quality(shop.api, shop.wid))['report']
        assert report['totals']['invalid'] == report['totals']['of'] == len(report['untested']) > 0, report
        assert report['current']['cost']['settled'] == 0
        assert 'was replaced or removed after the test started' in str(report) and 'interrupted' not in str(report), report
        review = (await shop.api.get(f'/api/workspaces/{shop.wid}/designer/review', headers=_headers())).json()['test']
        assert (review['state'], review['ungraded']) == ('not_run', 'could_not_run'), review
        assert await _tries(shop) == {0}, 'a question that can never be asked was tried again'
    shop(brain_api_db, tmp_path, brain_client, monkeypatch, body)


def test_test_data_that_can_not_be_prepared_is_could_not_run_after_the_one_rerun(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Any other cause: tried once more as before, and then said as a question that was not asked."""
    from agentogami.hosts import test_world_knowledge

    async def broken(*args, **kwargs):
        raise ValueError('no space left for the copy')

    async def body(shop):
        monkeypatch.setattr(test_world_knowledge, 'copy_knowledge', broken)
        report = await shop.run('broken')
        assert report['totals']['invalid'] == report['totals']['of'] == len(report['untested']) > 0, report
        assert 'could not be prepared' in str(report) and 'interrupted' not in str(report), report
        assert await _tries(shop) == {0, 1}
    shop(brain_api_db, tmp_path, brain_client, monkeypatch, body)
