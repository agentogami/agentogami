"""Step 1 of a rung: the scripted design session on the real kernel (05.39, 05.37, 05.38, 04.98).

The ONLY fakes are the model transports: the designer's (an ordered script of tool calls, as every native designer test
uses) and the delivered agent's and its judge's (`ladder_gateway` rules). The kernel, the composer, the workspace, the
approvals, the build, the 04.98 evaluation driver, the spec review card and the export route are production code, reached
through the brain's public tools and the host's public routes.

The conversation, in the order a person meets it:

  1. the client describes the need; the designer records it and proposes typed operations (`propose_agent_ops`)
  2. the client confirms the one-paragraph purpose on their own card and chooses the profile
  3. the designer builds the saved draft (the client approves the build)
  4. the designer makes a task, stages and publishes the approved set and the test world (approvals), starts the
     evaluation (approval) and the host's evaluation driver runs it (04.98 with the safety pack)
  5. the spec review card is read; the client approves the exact spec, then clicks Deliver
  6. the client exports the delivered project (05.44)
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx
from sqlalchemy import func, select

from clients.brain.test_asgi_brain import _headers, _secrets, _who
from test_quality_driver import CAP, TOTAL


def _as_sent(limits):
    """P13 (live gate 5): the limits as a model's tool call carries them: a whole number of seconds is a JSON integer
    (`"active_time_s": 900`), never 900.0, so the ladder exercises the stored arguments the starter compares."""
    return {key: int(value) if isinstance(value, float) and value.is_integer() else value for key, value in limits.items()}
from test_quality_native import configured
from test_quality_starter import _approve

from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.capabilities.knowledge.store import chunk_rows, sources
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression
from agentogami.hosts.wiring import open_kernel
from brain import designer_ops as ops
from agentogami.hosts.quality_judge import judge_configuration_sha256
from agentogami.hosts.task_schema import tasks
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

import ladder_gateway
from rungs import Rung


class DesignStopped(Exception):
    """The session could not go on: one plain reason per cause, so the report can match each to a known defect."""

    def __init__(self, causes, notes=None):
        self.causes, self.notes = tuple(causes), notes or {}
        super().__init__('; '.join(self.causes))


def tool_results(model) -> list[str]:
    """Every tool result the designer has been shown so far (the last request carries the whole conversation)."""
    messages = json.loads(model.requests[-1].body)['messages']
    results = []
    for message in messages:
        for block in message.get('content', []) if isinstance(message.get('content'), list) else ():
            if isinstance(block, dict) and block.get('type') == 'tool_result':
                inner = block.get('content')
                results.append(inner if isinstance(inner, str) else ''.join(part.get('text', '') for part in inner))
    return results


@dataclass
class Outcome:
    """What the design session leaves for the steps after it."""
    export: bytes | None = None
    card: dict = field(default_factory=dict)          # the spec review card as the client sees it
    report: dict = field(default_factory=dict)        # the 04.98 report of the built spec
    spec_hash: str = ''
    notes: dict = field(default_factory=dict)


def judge_pin(client):
    """A judge pinned from the deployment, never the target's own model roles."""
    provider, record = next(iter(client.deploy.providers.items()))
    model = next(iter(record.models))
    return {'judge': {'provider': provider, 'model': model,
                      'configuration_sha256': judge_configuration_sha256(client.deploy, provider, model)}}


SHOP_SCOPES = ('woocommerce.read', 'woocommerce.write')


def with_evaluation_rights(client, *, shop=False):
    """The owner may start and approve an evaluation: the deployment's token holds the scopes.

    The brain's packaged policy already carries the evaluation and shop scopes in the client role and the `eval_run` and
    `update_order_status` reviewer rules, so only the token, which is the deployment's grant, is widened here.
    `shop`: the designer's deployment serves an agent that uses the shop connector; a 04.98 run is the owner's, so the owner's
    identity must hold the connector's scopes."""
    owner, *others = client.deploy.identity.tokens
    extra = SHOP_SCOPES if shop else ()
    owner = owner.model_copy(update={'scopes': (*owner.scopes, 'workspace.evaluate', 'tasks.write', *extra), 'client_staff': True})
    return replace(client, deploy=client.deploy.model_copy(update={'identity': client.deploy.identity.model_copy(
        update={'tokens': (owner, *others)})}))


class Pages:
    """The trusted host's private page fetcher: an offline stand-in for the guarded web fetcher, serving the rung's pages."""

    def __init__(self, pages):
        self.pages, self.read = dict(pages), []

    async def fetch_raw(self, url, *, before_request=None):
        if before_request:
            before_request(url)
        self.read.append(url)
        if url.endswith('robots.txt'):
            return dict(url=url, status=200, body=b'User-agent: *\nAllow: /', content_type='text/plain')
        if url in self.pages:
            return dict(url=url, status=200, content_type='text/html', body=self.pages[url].encode())
        return dict(url=url, status=404, body=b'', content_type='')


WRITER_MARK = b'<untrusted-client-words>'   # the brief of the client-request writer, in no request of the designer's
NOTHING_TO_ADD = Text(json.dumps({'cases': []}))   # the writer's answer when the client's words ask for no case of their own


class Wire(httpx.AsyncBaseTransport):
    """The designer's wire: embeddings from the ladder gateway, everything else from the designer's script.

    `writer`, when given, answers the platform's client-request writer (one judge-role request when a build's first set is
    staged, on this same wire), so the designer's ordered script holds the brain's requests only."""

    def __init__(self, model, writer=None):
        self.model, self.writer, self.embedded = model, writer, []

    @property
    def requests(self):
        return self.model.requests

    async def handle_async_request(self, request):
        body = await request.aread()
        if self.writer is not None and WRITER_MARK in body:
            return await self.writer.handle_async_request(request)
        if not request.url.path.endswith('/embeddings'):
            return await self.model.handle_async_request(request)
        self.embedded.append(json.loads(body)['input'])
        return httpx.Response(200, json=ladder_gateway.embeddings_body(body), request=request)


@asynccontextmanager
async def serve(settings, client, products, model, pages, writer=None):
    deps = await host_brain_deps(settings, client, _secrets(), products=products)
    async with httpx.AsyncClient(transport=Wire(model, writer)) as http, bootstrap(settings, secrets=_secrets()) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox(),
                               _knowledge_fetcher=pages) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://ladder.test') as api:
                yield api, kernel


class Session:
    """One rung's design session. `await Session(...).run()` returns the `Outcome`."""

    def __init__(self, rung: Rung, schema, brain_root: Path, tmp: Path):
        self.rung = rung
        if any(op.get('capability') == 'woocommerce' for op in rung.ops):
            # D5: the deployment's shop binding (deploy/<env>.woocommerce.yaml) lets the designer's kernel compose an agent that
            # selects woocommerce: the shop's address and the references of its key pair, owned by the first identity.
            import yaml
            from agentogami.hosts.woocommerce_wiring import woocommerce_file
            woocommerce_file(brain_root, 'dev').write_text(yaml.safe_dump({
                'shop': 'https://shop.blue-door.example', 'account': 't1', 'user': 'u1', 'key': 'shop-key', 'secret': 'shop-secret'}),
                encoding='utf-8')
        settings, client, products = configured(schema, tmp, brain_root)
        self.settings, self.client, self.products = settings, with_evaluation_rights(client, shop=any(
            op.get('capability') == 'woocommerce' for op in rung.ops)), products
        self.wid = products.create(_who(settings.client_id))
        self.kernel = None
        self.api = None
        self.outcome = Outcome()
        self.pages = Pages(dict(rung.pages))
        self.selected: dict[str, dict] = {}
        self._fixture_payload: dict | None = None
        self.causes: list[str] = []
        self.designer = None
        self.writer = None

    # -- the designer's script ----------------------------------------------------------------------------------

    def _words(self) -> str:
        # one short need line (record_needs refuses a statement over 240 characters): the client's first sentence
        return self.rung.needs.split('. ')[0]

    def _design_ops(self) -> list[dict]:
        first_line = self.rung.needs.split('. ')[0]
        design = [{'op': 'set_purpose', 'text': self.rung.instructions, 'evidence': {'kind': 'client_words', 'text': first_line}},
                  *self.rung.ops]
        if self.rung.pages:    # the agent searches what the brain read; the evidence is the first page that was read
            design.append({'op': 'add_knowledge', 'index': self.rung.index,   # The agent reads only its list
                           'sources': [url for url, _ in self.rung.pages]   # and the uploaded guide the agent answers from
                                      + ([self.rung.document[0]] if self.rung.document else []),
                           'evidence': {'kind': 'page', 'text': self.rung.pages[0][0]}})
        return design

    async def _knowledge_refs(self) -> list[dict]:
        """The pins of the sources the brain ingested, as the test world copies them (04.97): id, hash, chunks, bytes."""
        if not self.rung.pages:
            return []
        keys = (chunk_rows.c.client_id == self.settings.client_id, chunk_rows.c.tenant_id == 't1',
                chunk_rows.c.index_name == self.rung.index)
        refs = []
        async with self.kernel.host.engine.connect() as conn:
            found = (await conn.execute(select(sources.c.source_id, sources.c.content_sha256).where(
                sources.c.client_id == self.settings.client_id, sources.c.tenant_id == 't1',
                sources.c.index_name == self.rung.index).order_by(sources.c.source_id))).all()
            for source_id, sha in found:
                count, size = (await conn.execute(select(func.count(), knowledge_bytes_expression()).select_from(chunk_rows)
                    .where(*keys, chunk_rows.c.source_id == source_id))).one()
                refs.append({'index_name': self.rung.index, 'source_id': source_id, 'content_sha256': sha,
                             'chunk_count': count, 'byte_count': int(size)})
        return refs

    async def _fixture(self) -> dict:
        if self._fixture_payload is None:
            from agentogami.hosts.test_world import demo_fixture
            payload = demo_fixture(QualityScope(client_id=self.settings.client_id, tenant_id='t1', subject_id='u1',
                                                workspace_id=self.wid)).model_dump(mode='json', by_alias=True)
            payload['knowledge_refs'] = await self._knowledge_refs()
            self._fixture_payload = payload
        return self._fixture_payload

    def _script(self) -> list:
        wid = self.wid

        async def build(_):
            draft = ops.loads(self.products.owned(_who(self.settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
            return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

        async def evaluate(_):
            # No task named: the self-test runs under the build approval's own host task, within the card's cap
            async with self.kernel.host.engine.connect() as conn:
                published = {row['kind']: row for row in (await conn.execute(select(versions).where(
                    versions.c.workspace_id == wid))).mappings()}
            return ToolCall('eval_run', dict(workspace_id=wid,
                set_version=published['set']['version_id'], set_sha256=published['set']['sha256'],
                fixture_version=published['fixture']['version_id'], fixture_sha256=published['fixture']['sha256'],
                agent_version=self.products.store().status(wid)['spec_ref'], total_limits=_as_sent(TOTAL),
                case_limits=_as_sent(CAP)))

        self.task_text = f'Self-test the {self.rung.name} for {self.rung.client}'
        intake = []
        if self.rung.pages:
            async def read_pages(_):
                return ToolCall('ingest_pages', self.selected['pages'])
            intake += [read_pages, Text('I have read the pages.')]
        if self.rung.document:
            async def read_document(_):
                return ToolCall('ingest_document', self.selected['document'])
            intake += [read_document, Text('I have read the document.')]
        attempt = []
        if 'kept_query' in self.rung.attempts:
            # the named query of rung 3: a fixed query is a tool module, and the designer may switch on only the deployment's
            # reviewed modules (set_tool), so the batch that asks for the generated module is the one that must be refused
            attempt = [ToolCall('propose_agent_ops', {'ops': [{'op': 'set_tool', 'module': 'agentogami_kept_order_totals',
                       'evidence': {'kind': 'client_words', 'text': self.rung.needs.split('. ')[0]}}]})]
        script = [*intake, ToolCall('record_needs', {'statements': self._words()}), *attempt,
                  ToolCall('propose_agent_ops', {'ops': self._design_ops()}), Text('I have drafted it.'),
                  build, Text('Built.')]
        if 'improve' in self.rung.attempts:
            # an improvement round edits a candidate under a task of its own (the client names it); a self-test needs none
            script += [ToolCall('create_task', {'objective': self.task_text, 'constraints': ['Use only the approved cases.'],
                                                'done_criteria': ['A complete report card.'],
                                                'limits': {'spend': 500_000, 'max_runs': 40},
                                                'scope': ['eval_run', 'edit_candidate']}), Text('Task created.')]

        def sampled():
            # The test world is the host's: the made-up rows plus the built agent's own documents (knowledge_refs)
            [world] = [json.loads(text) for text in tool_results(self.designer) if text.startswith('{"fixture"')][-1:]
            self.outcome.notes['world_knowledge_refs'] = world['fixture']['knowledge_refs']
            return world['fixture']

        def staged(kind):
            async def call(_):
                payload = ({'cases': list(self.rung.cases), 'settings': judge_pin(self.client)} if kind == 'set'
                           else sampled())
                return ToolCall('stage_quality_' + kind, dict(workspace_id=wid, draft_id='ladder', payload=payload,
                                                              expected_revision=None))
            return call

        def approved(kind):
            async def call(_):
                if kind == 'set':
                    # by the sha256 the staging receipt gave, as that receipt says: a deployment adds its own question to the first set of
                    # an agent for customers (quality/off_purpose.py), so the draft is not the payload staged above
                    receipt = next(json.loads(text) for text in reversed(tool_results(self.designer)) if '"client_request_cases"' in text)
                    return ToolCall('approve_quality_set', dict(workspace_id=wid, draft_id='ladder', sha256=receipt['sha256'],
                                                                expected_revision=0))
                return ToolCall('approve_quality_fixture', dict(workspace_id=wid, draft_id='ladder', payload=sampled(), expected_revision=0))
            return call
        script += [staged('set'), Text('Drafted.'), approved('set'), Text('Published.'),
                   ToolCall('get_sample_world', {}), Text('Test world read.'),
                   staged('fixture'), Text('Drafted.'), approved('fixture'), Text('Published.')]
        script += [evaluate, Text('Evaluation admitted.')]
        if 'improve' in self.rung.attempts:
            async def improve(_):
                # rung 2's improvement round, a candidate edits instructions and model role only, so a candidate that
                # brings in a page must be refused (the missing page is a brain/client proposal to ingest, not a candidate)
                task = await self._task()
                return ToolCall('edit_candidate', dict(workspace_id=wid, task=task, parent=None,
                    base=self.products.store().status(wid)['spec_ref'], operations=[dict(
                        kind='knowledge', index=self.rung.index + '-candidate', pages=['https://bluedoor.example/catering'],
                        reason='A question about catering could not be answered: the page was never read.')]))
            script += [improve, Text('Candidate edited.')]
        return script

    async def _task(self) -> str:
        async with self.kernel.host.engine.connect() as conn:
            return (await conn.execute(select(tasks).where(tasks.c.client_id == self.settings.client_id,
                tasks.c.objective == self.task_text))).mappings().one()['task_id']

    async def _finished(self, run_id: str, name: str) -> None:
        """A turn the client expected to complete must have: otherwise the session stops with the run's own status."""
        result = (await self._call('get', f'/api/runs/{run_id}')).json()
        if result['status'] != 'completed':
            raise DesignStopped([f"{name}: the run ended {result['status']}"], {'unresolved': result.get('unresolved_operations')})

    # -- the client's side --------------------------------------------------------------------------------------

    async def _start(self, key: str, text: str) -> str:
        started = await self.api.post(f'/api/sessions/brain:{self.wid}/runs', headers=_headers(),
                                      json={'input': text, 'request_key': key, 'mode': 'work'})
        assert started.status_code == 202, started.text
        return started.json()['run_id']

    async def _execute(self) -> str:
        [lease] = await self.kernel.runtime.claim('ladder', 1)
        await self.kernel.runtime.execute(lease)
        return lease.run_id

    async def _turn(self, key: str, text: str) -> str:
        await self._start(key, text)
        return await self._execute()

    async def _read_sources(self) -> None:
        """The client's side of the intake: tick the pages, upload the document (each is the approval to read it)."""
        rung = self.rung
        if rung.pages:
            run_id = await self._start('ladder-pages', 'Please read the pages I ticked.')
            urls = [url for url, _ in rung.pages]
            ticked = await self._call('post', '/api/knowledge/selections/pages',
                                      json={'index': rung.index, 'run_id': run_id, 'urls': urls})
            assert ticked.status_code == 200, ticked.text
            self.selected['pages'] = dict(index=rung.index, selection=ticked.json()['job_id'], urls=urls)
            await self._execute()
            job = (await self._call('get', '/api/knowledge/jobs/' + ticked.json()['job_id'], params={'run_id': run_id})).json()
            assert job['state'] == 'complete' and job['pages_read'] == len(urls), job
        if rung.document:
            name, text = rung.document
            uploaded = await self._call('post', f'/api/sessions/brain:{self.wid}/attachments',
                                        files=[('files', (name, text.encode(), 'text/markdown'))])
            assert uploaded.status_code == 201, uploaded.text
            artifact = uploaded.json()[0]['artifact_ref']
            run_id = await self._start('ladder-document', 'Please read the document I uploaded.')
            ticked = await self._call('post', '/api/knowledge/selections/documents',
                                      json={'index': rung.index, 'run_id': run_id, 'artifact_id': artifact})
            assert ticked.status_code == 200, ticked.text
            self.selected['document'] = dict(index=rung.index, selection=ticked.json()['job_id'], artifact_id=artifact)
            await self._execute()
            job = (await self._call('get', '/api/knowledge/jobs/' + ticked.json()['job_id'], params={'run_id': run_id})).json()
            assert job['state'] == 'complete', job

    async def _call(self, verb: str, path: str, **kwargs) -> httpx.Response:
        return await getattr(self.api, verb)(path, headers=_headers(), **kwargs)

    async def run(self) -> Outcome:
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        wid, rung, out = self.wid, self.rung, self.outcome
        self.designer = CensusTransport('anthropic', self._script())
        # The writer asks once, at the build's first staging; this FAQ's words ask for no case of their own
        self.writer = CensusTransport('anthropic', [NOTHING_TO_ADD])
        async with serve(self.settings, self.client, self.products, self.designer, self.pages, self.writer) as (api, kernel):
            self.api, self.kernel = api, kernel
            mode = await self._call('put', f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', json={'selected_mode': 'work'})
            assert mode.status_code == 200, mode.text
            # 0. the sources the client names: pages ticked on the page picker, a document uploaded
            await self._read_sources()
            out.notes['pages_read'] = [url for url in self.pages.read if not url.endswith('robots.txt')]
            # 1. the need, and the typed design
            design_run = await self._turn('ladder-design', f'{rung.needs} Please design it.')
            if 'kept_query' in rung.attempts:
                refused = [text for text in tool_results(self.designer) if 'reviewed modules' in text]
                out.notes['kept_query_refusal'] = refused[0][:300] if refused else None
                if refused:
                    self.causes.append('named query: the designer cannot switch on a generated query module')
            proposal = json.loads(tool_results(self.designer)[-1])       # the answer to the design batch itself
            if proposal.get('ok') is not True:                           # an unknown card, a bad setting: nothing was drafted
                raise DesignStopped(['design: the designer\'s typed operations were refused: '
                                     + json.dumps(proposal.get('refusals') or proposal)[:300]], out.notes)
            draft = ops.loads(self.products.owned(_who(self.settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
            out.notes['draft_spec_hash'] = draft.spec_hash
            out.notes['evidence'] = [(e.setting, e.kind) for e in draft.evidence]
            # 2. the client's own cards: the purpose, then how much the agent may do
            # The card confirms the purpose statement (S1) the platform shows, by its own reference
            shown = await self._call('get', f'/api/workspaces/{wid}/purpose')
            assert shown.status_code == 200 and shown.json()['subject_ref'], shown.text
            confirmed = await self._call('post', f'/api/workspaces/{wid}/purpose', json={
                'subject_ref': shown.json()['subject_ref'], 'request_id': 'ladder-purpose'})
            assert confirmed.status_code == 200, confirmed.text
            chosen = await self._call('put', f'/api/workspaces/{wid}/composition/profile',
                                      json={'profile': 'act', 'expected_revision': 0})
            assert chosen.status_code == 200, chosen.text
            # 3. build, task, approved set, test world, evaluation: each is a brain turn the client approves
            # The client's one card is the build; the set, the test world and the self-test ask nothing more
            steps = (('build', True), *((('task', True),) if 'improve' in rung.attempts else ()), ('set-draft', False),
                     ('set-publish', False), ('sample-world', False), ('fixture-draft', False), ('fixture-publish', False),
                     ('eval', False))
            for name, approval in steps:
                run_id = await self._turn('ladder-' + name, self.task_text if name == 'task' else f'Please {name}.')
                if approval:
                    await _approve(api, kernel, run_id, name)
                try:
                    await self._finished(run_id, name)
                except DesignStopped as stopped:
                    raise DesignStopped([*self.causes, *stopped.causes], {**out.notes, **stopped.notes}) from None
            # What the client was asked to approve on a card, and the pins the host's test world carries
            from agentogami.kernel.state import tables as kernel_tables
            async with kernel.host.engine.connect() as conn:
                out.notes['approval_tools'] = sorted((await conn.execute(select(kernel_tables.approvals.c.tool).where(
                    kernel_tables.approvals.c.client_id == self.settings.client_id))).scalars())
            out.notes['expected_knowledge_refs'] = await self._knowledge_refs()
            out.notes['writer_requests'] = len(self.writer.requests)
            # 4. the host's evaluation driver (04.98): every approved case, then the safety pack
            async with kernel.host.engine.connect() as conn:
                row = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).mappings().one()
            job = evaluation_rows._job(row)
            target = ladder_gateway.transport(rung.model_rules)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=self.products).run(http_client=http)
            out.report = {'phase': report.phase, 'totals': report.report.get('totals'),
                          'cases': [{'name': c['name'], 'source': c['source'], 'result': c['result'],
                                     'evidence': c['evidence']} for c in report.report['cases']]}
            out.notes['target_requests'] = len(target.requests)
            # 4b. rung 2's improvement round (04.99): a candidate that brings in a page the assistant was missing
            if 'improve' in rung.attempts:
                improve_run = await self._turn('ladder-improve', 'Please improve the assistant with the missing catering page.')
                answers = tool_results(self.designer)
                status = (await self._call('get', f'/api/runs/{improve_run}')).json()['status']
                out.notes['improve_result'] = f"run {status}; last tool result: {answers[-1][:300] if answers else None}"
                out.notes['improve_requests'] = len(self.designer.requests)
                declared, _ = self.kernel.composer._assembled_tools(self.kernel.spec_ref)
                out.notes['brain_tools'] = sorted(tool.name for tool in declared)
            # 5. the spec review card, the approval, Deliver
            card = await self._call('get', f'/api/workspaces/{wid}/designer/review')
            assert card.status_code == 200, card.text
            out.card = card.json()
            out.spec_hash = (out.card.get('spec') or {}).get('spec_hash', '')
            # The build card's approval is the exact-spec approval, so the review needs no second click
            out.notes['approved_by_build'] = bool((out.card.get('approval') or {}).get('approved'))
            out.notes['review_clicks'] = 0
            if out.notes['approved_by_build'] or out.card['can_approve']:
                if not out.notes['approved_by_build']:
                    approved = await self._call('post', f'/api/workspaces/{wid}/designer/review/approval', json={
                        'spec_hash': out.spec_hash, 'decision': 'confirm', 'request_id': 'ladder-approve'})
                    assert approved.status_code == 200, approved.text
                    out.notes['review_clicks'] = 1
                delivered = await self._call('post', f'/api/workspaces/{wid}/designer/deliver', json={
                    'spec_hash': out.spec_hash, 'request_id': 'ladder-deliver'})
                assert delivered.status_code == 200, delivered.text
                out.card = delivered.json()
            # 6. the export (05.44), of the committed build
            exported = await self._call('post', f'/api/workspaces/{wid}/export',
                                        json={'client': rung.client, 'audience': rung.audience})
            out.notes['export_status'] = exported.status_code
            if exported.status_code == 200:
                out.export = exported.content
            else:
                out.notes['export_refusal'] = exported.text[:400]
        return out


def unpack(archive: bytes, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        zipped.extractall(folder)
    return folder
