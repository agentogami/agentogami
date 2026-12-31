"""A live agent whose owner replaced a document it carries whole (`retrieval.pinned`), on the real host.

The real routes and export write the request, the real deployer serves it (Docker and HTTP are stand-ins), the package's knowledge is
loaded by the real `load_knowledge` into a store of its own, and what the agent has in front of it is read by the served retrieval port
with the config of the package that serves. Before the fix the package kept the old document's content hash, so after a replacement and
a Refresh the agent carried nothing and Go live still said the refresh had worked."""
import asyncio
import functools
import hashlib
import json
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import delete
from test_api import ALICE, BOB, api_db, no_network, on_the_host  # noqa: F401
from test_knowledge_production_wiring import INDEX, OTHER, PAGE, execute, ingest_script

from agentogami.capabilities.knowledge.ingest import chunk_document
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows, sources
from agentogami.contracts import Principal, PrincipalKind, RunIdentity, SpecRef, TenantScope
from agentogami.hosts.golive_deployer import Deployer, DeployerConfig
from agentogami.hosts.knowledge_load import KnowledgeLoadError, load_knowledge, render_failure, render_load
from agentogami.hosts.knowledge_wiring import LocalRetrieval
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SERVING_SUBJECT, SPEC_SUBJECT, record_spec_decision
from tests.hosts.test_client_export_designed_knowledge import commit_design, ingest_page, page_id, rig, vector
from tests.hosts.test_golive_deployer import Docker, Http, routes_file_of
from tests.hosts.test_knowledge_load import KEY

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures('studio_on_a_non_brain_client')]

SERVED = 'served'     # the tenant the package is loaded under, so the served store is not the workspace's own
OLD, NEW = 'Roses cost 5 euros.', 'Roses cost 7 euros.'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class LoadingDocker(Docker):
    """Docker's stand-in whose `knowledge load` step is the real load, of the project of the version Compose was asked for."""

    def __init__(self, database_url, client_id, blobs):
        super().__init__()
        self.database_url, self.client_id, self.blobs, self.break_loads, self.loads = database_url, client_id, blobs, 0, 0
        self.route_down = False

    def __call__(self, args, timeout=900):
        if self.step(args) != 'knowledge':
            return super().__call__(args, timeout)
        self.calls.append(list(args))
        self.loads += 1
        from pathlib import Path
        project = Path(args[args.index('-f') + 1]).parent / 'project'
        environ = {'AGENTOGAMI_DATABASE_URL': self.database_url, 'AGENTOGAMI_CLIENT_ID': self.client_id,
                   'AGENTOGAMI_CLIENT_ROOT': str(project), 'AGENTOGAMI_ARTIFACTS_DIR': str(self.blobs), KEY: 'synthetic-embedding-key'}
        begun = []

        async def embed(texts, dimensions):
            if self.route_down or (self.break_loads and begun):
                self.break_loads = max(0, self.break_loads - 1)
                raise KnowledgeLoadError('the embedding route did not answer', code='route')
            return [[1.0] + [0.0] * (dimensions - 1) for _ in texts]
        try:
            results = load_knowledge(env='dev', tenant=SERVED, environ=environ, embed=embed, begun=begun)
        except Exception as error:   # the command's own exit: one JSON line and a code that is not 0
            if not hasattr(error, 'message'):
                raise
            return 1, render_failure(error, begun)
        return 0, render_load(results, as_json=True)


class Agent:
    """One workspace with a committed agent that carries PAGE whole, and the deployer that serves it."""

    def __init__(self, api, kernel, products, actor, wid, path, database_url):
        self.api, self.kernel, self.products, self.wid, self.path = api, kernel, products, wid, path
        self.owner, self.store = actor, products.owned(actor, wid)
        self.url = f'/api/workspaces/{wid}/designer/live'
        self.scope = TenantScope(client_id=actor.client_id, tenant_id='t1')
        self.docker = LoadingDocker(database_url, actor.client_id, path / 'blobs')
        ui = path / 'ui'
        ui.mkdir()
        (ui / 'index.html').write_text('<html></html>')
        holder = []
        providers = {name: {'base_url': 'http://gateway:9000/x'} for name in kernel.client.deploy.providers}
        self.log = []
        self.deployer = Deployer(DeployerConfig.model_validate(dict(spool=path / 'spool', home=path / 'home', image='agentogami:test',
            env='dev', ui_dist=ui, ports=(18470, 18479), project_prefix='aklive', provider_label='offline-smoke', providers=providers)),
            docker=self.docker, http=Http(holder), port_free=lambda port: True, log=self.log.append, routes_file=routes_file_of(path),
            memory_available=lambda: None)
        holder.append(self.deployer)
        self.deployer.heartbeat()

    async def write(self, text, *, page=PAGE, wid=None):
        """The workspace's source, written as a replacement writes it: the same source id, the new content and its hash."""
        wid = wid or self.wid
        source = page_id(wid, page)
        await KnowledgeStore(self.kernel.host.engine).replace_source(INDEX, source, scope=self.scope, kind='page', source=page,
            workspace_id=wid, content_sha256=sha(text),
            chunks=[KnowledgeChunk(f'{source}-{sha(text)[:8]}-{n}', body, vector()) for n, body in enumerate(chunk_document('Prices', text), 1)])

    async def view(self):
        found = await self.api.get(self.url, headers=ALICE)
        assert found.status_code == 200, found.text
        return found.json()

    async def start(self, key, headers=ALICE, **body):
        return await self.api.post(f'{self.url}/start', json={'request_id': key, **body}, headers=headers)

    async def deploy(self):
        """The next read writes the request; the deployer runs it; the view after it."""
        await self.view()
        await asyncio.to_thread(self.deployer.tick)
        return await self.view()

    async def go_live(self):
        ref = SpecRef.model_validate(self.store.status(self.wid)['spec_ref'])
        record_spec_decision(self.store, self.wid, self.owner, ref, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
        return await self.deploy()

    async def build(self, text, key):
        """The next version, whose build card names `text` as the document it carries. Its SpecRef; nothing is approved here."""
        [pin, *rest] = self.retrieval['pinned']
        await commit_design(self.kernel, self.products, self.run_id, self.wid, self.ids,
                            {**self.retrieval, 'pinned': [{**pin, 'sha256': sha(text)}, *rest]}, key=key)
        return SpecRef.model_validate(self.store.status(self.wid)['spec_ref'])

    def decide(self, ref, key, *, actor=None, decision='confirm', subject=SPEC_SUBJECT):
        """The ledger's record of a person's decision. For the build card: what `_project_card` writes after the owner's own approval."""
        record_spec_decision(self.store, self.wid, actor or self.owner, ref, decision=decision, request_id=key, subject=subject)

    async def give_back(self, to, key):
        found = await self.api.post(f'/api/workspaces/{self.wid}/spec/rollback', headers=ALICE, json={'to': to, 'request_id': key})
        assert found.status_code == 200, found.text

    def version(self):
        """The project folder of the version that serves."""
        [record] = (self.path / 'home').glob('ws_*/agent.json')
        return record.parent / 'versions' / json.loads(record.read_text())['serving_request_id'] / 'project'

    async def carried(self, monkeypatch, project=None):
        """What a visitor's conversation has in front of the agent: the served port, with the serving package's own config."""
        from agentogami.hosts import knowledge_scope
        project = project or self.version()
        config = json.loads((project / 'agent.yaml').read_text())['capabilities']['retrieval']

        async def outside_any_workspace(connection, scope, run_id):
            return True, None        # a delivered agent's runs have no workspace
        with monkeypatch.context() as patch:
            patch.setattr(knowledge_scope, 'run_workspace', outside_any_workspace)
            visitor = Principal(client_id=self.owner.client_id, tenant_id=SERVED, subject_id='v1', kind=PrincipalKind.USER,
                                scopes=frozenset())
            identity = RunIdentity(principal=visitor, acting_as=None, session_id='s', run_id='r', root_run_id='r', parent_run_id=None,
                                   segment_id='s', generation=1, policy_revision=1)
            port = self.served_port(project)
            placed = await port.pinned(identity, index=config['index'], sources=tuple(config['sources']),
                                       pins=tuple((pin['source'], pin['sha256']) for pin in config['pinned']))
        return placed and placed.text

    def served_port(self, project):
        try:
            return LocalRetrieval(self.kernel.host.engine, package=project)
        except TypeError:            # before the served host was told where its own package is
            return LocalRetrieval(self.kernel.host.engine)


def carrying(api_db, tmp_path, monkeypatch, body, *, pages=(PAGE,), search=False):
    """Run `body(agent)` with an agent that carries `pages` whole, on the real host."""
    monkeypatch.setenv('AGENTOGAMI_GOLIVE_DIR', str(tmp_path / 'spool'))
    root, actor, products, serve = rig(api_db, tmp_path)
    wid = products.create(actor)

    async def scenario():
        selected = {}
        async with serve(ingest_script(selected)) as (api, kernel, products):
            run_id, chosen = await ingest_page(api, kernel, wid, 'ingest', pages)
            selected.update(chosen)
            await execute(kernel)
            agent = Agent(api, kernel, products, actor, wid, tmp_path, kernel.host.settings.database_url)
            for page in pages:
                await agent.write(OLD if page == PAGE else f'{page} says hello.', page=page)
            ids = [page_id(wid, page) for page in pages]
            retrieval = {'pinned': [{'source': page_id(wid, page), 'sha256': sha(OLD if page == PAGE else f'{page} says hello.')}
                                    for page in pages], **({'search': False} if not search else {})}
            await commit_design(kernel, products, run_id, wid, ids, retrieval)
            agent.run_id, agent.ids, agent.retrieval = run_id, ids, retrieval
            await body(agent)
    on_the_host(root, scenario())


def test_after_a_replaced_document_and_a_refresh_the_live_agent_carries_the_new_text(api_db, tmp_path, monkeypatch):
    async def body(agent):
        live = await agent.go_live()
        assert live['status'] == 'live', (live, agent.log)
        assert OLD in await agent.carried(monkeypatch)
        await agent.write(NEW)
        assert (await agent.start('r1', refresh=True)).status_code == 200
        done = await agent.deploy()
        assert (done['status'], done['reason']) == ('live', None), (done, agent.log)
        block = await agent.carried(monkeypatch)
        assert block is not None and NEW in block and OLD not in block
    carrying(api_db, tmp_path, monkeypatch, body)


def sent(tmp_path):
    return sorted((tmp_path / 'spool' / 'requests').glob('gl-*.json'))


def test_a_replaced_document_nobody_confirmed_never_reaches_the_agent_and_one_click_that_names_it_goes_on(api_db, tmp_path, monkeypatch):
    """The content may change by any writer of the store (a replacement, a page read again for the Brain). Without the owner's click the
    live agent keeps the text it was approved with, whatever else is started; the click that names the file carries on what was asked."""
    async def body(agent):
        source = page_id(agent.wid)
        assert (await agent.go_live())['changed_documents'] == []
        await agent.write(NEW)
        named = {'source': source, 'name': PAGE, 'sha256': sha(NEW)}
        assert (await agent.deploy())['changed_documents'] == [named], 'said before any click'
        assert OLD in await agent.carried(monkeypatch), 'a changed document alone changes nothing'
        # another start: it names no document (an older page, the API), another hash, or a source the agent does not carry
        for key, documents in (('w1', {}), ('w2', {source: sha('another text')}), ('w3', {page_id(agent.wid, OTHER): sha(NEW)})):
            asked = {'origins': ['https://flowers.example'], 'starters': ['What do roses cost?']} if key == 'w1' else {}
            assert (await agent.start(key, documents=documents, **asked)).status_code == 200
            kept = await agent.view()
            assert (kept['status'], kept['refusal_cause'], kept['refusal_documents']) == ('live', 'document_changed', [PAGE]), kept
            assert kept['reason'].startswith('A document that is always in front of the agent was replaced.')
            assert kept['changed_documents'] == [named] and sent(tmp_path) == [], 'nothing was sent to the deployer'
        assert (await agent.start('x', headers=BOB, documents={source: sha(NEW)})).status_code == 404
        assert (await agent.view())['refusal_cause'] == 'document_changed', "a stranger's click confirms nothing"
        assert OLD in await agent.carried(monkeypatch)
        assert (await agent.start('go', documents={source: sha(NEW)})).status_code == 200
        done = await agent.deploy()
        assert (done['status'], done['reason'], done['changed_documents']) == ('live', None, []), done
        assert done['allowed_origins'] == ['https://flowers.example'] and done['starters'] == ['What do roses cost?'], 'what was asked goes on'
        assert NEW in await agent.carried(monkeypatch)
        # confirmed once: a later start asks nothing
        assert (await agent.start('later')).status_code == 200
        assert (await agent.deploy())['status'] == 'live' and NEW in await agent.carried(monkeypatch)
        # the same click sent again after the file changed again confirms nothing new
        await agent.write('Roses cost 9 euros.')
        assert (await agent.start('go', documents={source: sha('Roses cost 9 euros.')})).status_code == 200
        assert [item['sha256'] for item in (await agent.view())['changed_documents']] == [sha('Roses cost 9 euros.')]
    carrying(api_db, tmp_path, monkeypatch, body)


def test_a_refresh_with_nothing_replaced_sends_the_same_agent(api_db, tmp_path, monkeypatch):
    async def body(agent):
        await agent.go_live()
        before = (agent.version() / 'agent.yaml').read_bytes()
        await agent.start('r1', refresh=True)
        assert (await agent.deploy())['status'] == 'live'
        assert (agent.version() / 'agent.yaml').read_bytes() == before and OLD in await agent.carried(monkeypatch)
    carrying(api_db, tmp_path, monkeypatch, body)


def test_a_refresh_whose_load_fails_keeps_the_old_document_in_front_of_the_agent(api_db, tmp_path, monkeypatch):
    async def body(agent):
        await agent.go_live()
        first = agent.version()
        await agent.write(NEW)
        await agent.write('Lilies cost 3 euros.', page=OTHER)
        agent.docker.route_down = True
        await agent.start('r1', refresh=True)
        failed = await agent.deploy()
        assert (failed['status'], failed['refresh']) == ('failed', 'reverted') and agent.version() == first
        assert OLD in await agent.carried(monkeypatch)
        # the load wrote one document and then failed, and loading the old ones again fails as well: the store holds the new text
        agent.docker.route_down, agent.docker.break_loads = False, 2
        await agent.start('r2', refresh=True)
        mixed = await agent.deploy()
        assert (mixed['status'], mixed['refresh']) == ('failed', 'mixed') and agent.version() == first, (mixed, agent.log)
        block = await agent.carried(monkeypatch)
        assert OLD in block and NEW not in block
        # a document that is no longer in the store is not brought back from the package
        async with agent.kernel.host.engine.begin() as connection:
            await connection.execute(delete(chunk_rows).where(chunk_rows.c.tenant_id == SERVED, chunk_rows.c.source_id == page_id(agent.wid)))
            await connection.execute(delete(sources).where(sources.c.tenant_id == SERVED, sources.c.source_id == page_id(agent.wid)))
        assert OLD not in (await agent.carried(monkeypatch) or '')
    carrying(api_db, tmp_path, monkeypatch, body, pages=(PAGE, OTHER))


@pytest.mark.parametrize('search', [False, True])
def test_a_document_that_became_too_long(api_db, tmp_path, monkeypatch, search):
    """Without search the agent would answer without it: refused by name, and the version that answered keeps its text. An agent that also
    searches finds it there, as the block says."""
    long = '\n'.join(f'Rose number {n} costs {n} euros and is grown in greenhouse {n}.' for n in range(900))

    async def body(agent):
        await agent.go_live()
        first = agent.version()
        await agent.write(long)
        await agent.start('r1', refresh=True)
        view = await agent.deploy()
        if search:
            assert view['status'] == 'live' and view['reason'] is None and '<searched documents="1">' in await agent.carried(monkeypatch)
            return
        assert (view['status'], view['refusal_cause'], view['refusal_documents']) == ('live', 'document_too_long', [PAGE]), view
        assert view['can_refresh'] and agent.version() == first and OLD in await agent.carried(monkeypatch)
        await agent.write(NEW)      # made shorter: the next Refresh works
        await agent.start('r2', refresh=True)
        assert (await agent.deploy())['reason'] is None and NEW in await agent.carried(monkeypatch)
    carrying(api_db, tmp_path, monkeypatch, body, search=search)


def test_an_agent_that_lost_its_document_before_this_fix_is_repaired_by_the_first_refresh(api_db, tmp_path, monkeypatch, caplog):
    """The state an earlier release left: the served package names the old content and carries the new, so does its store, and no start
    recorded what was confirmed."""
    from agentogami.hosts import golive_documents, knowledge_load
    from agentogami.hosts.golive import GoLive

    async def none_known(*_):
        return ()

    async def body(agent):
        await agent.go_live()
        await agent.write(NEW)
        with monkeypatch.context() as earlier:
            earlier.setattr(GoLive, '_carried', none_known)
            earlier.setattr(knowledge_load, 'carried_left_out', lambda *_: ())
            for key in ('r1', 'r2'):        # both kept versions are in that state
                await agent.start(key, refresh=True)
                assert (await agent.deploy())['status'] == 'live'
        config = json.loads((agent.version() / 'agent.yaml').read_text())['capabilities']['retrieval']
        assert config['pinned'][0]['sha256'] == sha(OLD) and golive_documents.confirmed_documents(agent.store, agent.wid, agent.owner) == frozenset()
        with caplog.at_level(logging.WARNING, logger='agentogami.capabilities.knowledge.structured_read'):
            assert await agent.carried(monkeypatch) is None
        [line] = [record.getMessage() for record in caplog.records if 'left out' in record.getMessage()]
        assert page_id(agent.wid) in line and INDEX in line and 'Roses' not in line and PAGE not in line
        agent.deployer.tick()       # a deployer that runs again has nothing to do, and the agent is as it was
        assert await agent.carried(monkeypatch) is None
        assert (await agent.view())['changed_documents'][0]['name'] == PAGE
        await agent.start('r3', refresh=True)
        assert (await agent.deploy())['status'] == 'live' and NEW in await agent.carried(monkeypatch)
    carrying(api_db, tmp_path, monkeypatch, body)


def test_the_deployer_never_puts_an_agent_live_without_a_document_it_carries(api_db, tmp_path, monkeypatch):
    """The second check, for a package an older app made: the version that answered is not touched, and the page does not say it worked."""
    from agentogami.hosts.golive import GoLive

    async def none_known(*_):
        return ()

    async def body(agent):
        await agent.go_live()
        first, loads = agent.version(), agent.docker.loads
        await agent.write(NEW)
        with monkeypatch.context() as older:
            older.setattr(GoLive, '_carried', none_known)
            await agent.start('r1', refresh=True)
            view = await agent.deploy()
        assert (view['status'], view['refresh']) == ('failed', 'reverted')
        assert view['reason'].startswith('The agent could not take the new text of a document')
        assert agent.version() == first and agent.docker.loads == loads and OLD in await agent.carried(monkeypatch)
        assert any(page_id(agent.wid) in line for line in agent.log), 'the operator reads which'
    carrying(api_db, tmp_path, monkeypatch, body)


def test_only_a_start_of_the_owner_in_this_workspace_confirms_a_document(tmp_path):
    from agentogami.hosts.golive_documents import confirmed_documents
    from agentogami.hosts.product import ProductServices
    from tests.hosts.test_golive_deployer import SPEC
    from tests.hosts.test_quality_named_risk import principal
    products, alice = ProductServices(tmp_path / 'workspaces'), principal()
    wid, other = products.create(alice), products.create(alice)
    store = products.owned(alice, wid)

    def record(workspace, key, note, *, subject=SERVING_SUBJECT, decision='confirm'):
        record_spec_decision(store, workspace, alice, SPEC, decision=decision, request_id=key, subject=subject)
        store.remember_result(workspace, key, {**store.recall_result(workspace, key), 'golive': note})
    record(other, 'a', {'documents': {'s1': 'a' * 64}})
    record(wid, 'b', {'documents': {'s1': 'b' * 64}}, subject='confirmed_spec')
    record(wid, 'c', {'documents': {'s1': 'c' * 64}}, decision='reject')
    store.remember_result(wid, 'd', {'golive': {'documents': {'s1': 'd' * 64}}})      # a result without the owner's event
    assert confirmed_documents(store, wid, alice) == frozenset()
    record(wid, 'e', {'documents': {'s1': 'e' * 64}})
    assert confirmed_documents(store, wid, alice) == {('s1', 'e' * 64)}


def test_content_the_click_did_not_see_is_not_named_by_the_package():
    from agentogami.hosts.client_export_knowledge import KnowledgeExport
    from agentogami.hosts.golive_documents import DocumentRefused, with_confirmed

    class Spec(SimpleNamespace):
        def model_copy(self, *, update):
            return Spec(**{**vars(self), **update})
    spec = Spec(capabilities={'retrieval': {'index': INDEX, 'sources': ['s1'], 'pinned': [{'source': 's1', 'sha256': sha(OLD)}]}})

    def package(text):
        return {INDEX: KnowledgeExport(INDEX, 'm', 1536, ({'source_id': 's1', 'kind': 'document', 'source': 'Prices.txt',
                'content_sha256': sha(text)},), ({'chunk_id': 'c', 'source_id': 's1', 'position': 1, 'total': 1, 'text': text},))}
    moved = with_confirmed(spec, package(NEW), {('s1', sha(NEW))})
    assert moved.capabilities['retrieval']['pinned'] == [{'source': 's1', 'sha256': sha(NEW)}]
    assert spec.capabilities['retrieval']['pinned'] == [{'source': 's1', 'sha256': sha(OLD)}], 'the committed build is untouched'
    for confirmed in ({('s1', sha(NEW))}, {('s2', sha('newer'))}, frozenset()):
        with pytest.raises(DocumentRefused) as refused:
            with_confirmed(spec, package('newer'), confirmed)
        assert (refused.value.cause, refused.value.names) == ('document_changed', ('Prices.txt',))


def test_no_tool_can_say_that_a_document_replaces_another():
    """`replaces` is a field of the owner's upload route only: the Brain's reading tools name a selection the owner made."""
    from agentogami.capabilities.knowledge.adapter import make_knowledge_tools
    [binding] = make_knowledge_tools(SimpleNamespace(), SimpleNamespace()).toolsets
    fields = {spec.name: set(spec.input_model.model_fields) for spec in binding.specs}
    assert fields['ingest_document'] == {'index', 'artifact_id', 'selection'} and fields['ingest_pages'] == {'index', 'urls', 'selection'}
    assert not any({'replaces', 'correction', 'documents'} & names for names in fields.values())


def test_the_workspaces_preview_the_self_test_and_its_judge_read_what_the_owner_confirmed(api_db, tmp_path, monkeypatch):
    """After a Refresh with a replaced document the committed build still names the old content. The preview and the judge's reader place
    the confirmed text as the live agent does; before the click they place nothing, as before."""
    from agentogami.hosts.golive_documents import approved_pins, pins_of
    from agentogami.hosts.quality_judge import judge_pinned_documents
    from agentogami.hosts import knowledge_scope

    async def body(agent):
        await agent.go_live()
        await agent.write(NEW)
        source = page_id(agent.wid)
        spec = SimpleNamespace(capabilities={'retrieval': {'index': INDEX, 'pinned': [{'source': source, 'sha256': sha(OLD)}]}})
        refs = [{'index_name': INDEX, 'source_id': source, 'content_sha256': sha(NEW)}]

        async def seen(principal=agent.owner):
            async def here(connection, scope, run_id):
                return True, agent.wid
            pins = await approved_pins(agent.products, principal, agent.wid, pins_of(spec).items())
            judge = await judge_pinned_documents(agent.kernel.host.engine, scope=agent.scope, workspace_id=agent.wid, spec=spec, refs=refs,
                                                 approved=pins)
            identity = RunIdentity(principal=principal, acting_as=None, session_id='s', run_id='r', root_run_id='r', parent_run_id=None,
                                   segment_id='s', generation=1, policy_revision=1)
            with monkeypatch.context() as patch:
                patch.setattr(knowledge_scope, 'run_workspace', here)
                port = LocalRetrieval(agent.kernel.host.engine, approved=functools.partial(approved_pins, agent.products))
                preview = await port.pinned(identity, index=INDEX, sources=(source,), pins=tuple(pins_of(spec).items()))
            return preview and preview.text, judge
        assert await seen() == (None, None)
        await agent.start('r1', refresh=True)
        await agent.deploy()
        preview, judge = await seen()
        assert preview == judge and NEW in judge and OLD not in judge
        stranger = agent.owner.model_copy(update={'subject_id': 'u2'})
        assert await seen(stranger) == (None, None)
    carrying(api_db, tmp_path, monkeypatch, body)


def test_a_document_replaced_before_the_first_go_live_is_used_when_that_click_names_it(api_db, tmp_path, monkeypatch):
    """The file was replaced after the build: the Go live card names it, and its click both confirms it and goes live. A click that named
    another content (the file changed again) stops before anything is sent, and the start after it goes on."""
    from agentogami.hosts.golive import golive_for

    async def body(agent):
        golive = golive_for(agent.kernel, agent.products, None)
        ref = SpecRef.model_validate(agent.store.status(agent.wid)['spec_ref'])
        source = page_id(agent.wid)
        await agent.write(NEW)
        view = await agent.view()
        assert (view['status'], [item['name'] for item in view['changed_documents']]) == ('not_live', [PAGE])
        record_spec_decision(agent.store, agent.wid, agent.owner, ref, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
        await golive.confirm_with_golive(agent.owner, agent.wid, {source: sha(OLD)}, 'd1')      # what an old page saw
        stopped = await agent.deploy()
        assert (stopped['status'], stopped['refusal_cause'], stopped['can_start']) == ('failed', 'document_changed', True)
        await golive.confirm_with_golive(agent.owner, agent.wid, {source: sha(NEW)}, 'no-such-click')     # only on a recorded click
        assert (await agent.view())['changed_documents'] != []
        await golive.confirm_with_golive(agent.owner, agent.wid, {source: sha(NEW)}, 'd1')
        assert (await agent.view())['changed_documents'] == []
        await agent.start('s1')
        assert (await agent.deploy())['status'] == 'live' and NEW in await agent.carried(monkeypatch)
    carrying(api_db, tmp_path, monkeypatch, body)


@pytest.mark.parametrize('approved', [True, False])
def test_a_return_after_a_build_that_carries_the_new_file(api_db, tmp_path, monkeypatch, approved):
    """The owner replaced the file, approved the build card of the next version, which names the new content, and put it live. Returning to
    the version before asks nothing: that content is what they approved. Without a card of theirs (a build under a session grant) the
    return stops, and its one button goes on."""
    async def body(agent):
        assert (await agent.go_live())['status'] == 'live'
        await agent.write(NEW)
        second = await agent.build(NEW, 'second-build')
        if approved:
            agent.decide(second, 'build-approval:second')
        agent.decide(second, 'd2', subject=DELIVER_SUBJECT)
        live = await agent.deploy()
        assert (live['status'], live['reason'], live['changed_documents']) == ('live', None, []), (live, agent.log)
        assert NEW in await agent.carried(monkeypatch)
        await agent.give_back(1, 'return-1')
        view = await agent.deploy()
        if not approved:
            assert (view['refusal_cause'], view['refusal_documents']) == ('document_changed', [PAGE]), view
            assert NEW in await agent.carried(monkeypatch), 'the version that answered goes on'
            await agent.start('go', documents={page_id(agent.wid): sha(NEW)})
            view = await agent.deploy()
        assert (view['status'], view['reason'], view['changed_documents']) == ('live', None, []), (view, agent.log)
        assert view['version']['number'] == 1, 'the version returned to serves'
        config = json.loads((agent.version() / 'agent.yaml').read_text())['capabilities']['retrieval']
        assert config['pinned'][0]['sha256'] == sha(NEW)
        assert NEW in await agent.carried(monkeypatch)
        # what nobody approved still stops it
        await agent.write('Roses cost 9 euros.')
        await agent.start('later')
        assert (await agent.view())['refusal_cause'] == 'document_changed'
    carrying(api_db, tmp_path, monkeypatch, body)


def test_only_a_build_card_the_owner_approved_in_this_workspace_confirms_its_documents(api_db, tmp_path, monkeypatch):
    """The attacks: a design never built, a build nobody approved, a build another person decided, one the owner rejected, a forged
    record, another workspace's build, a record of another subject, and a build record that was changed."""
    from agentogami.hosts.golive_documents import approved_pins, confirmed_documents

    async def body(agent):
        source, wid = page_id(agent.wid), agent.wid

        def known(actor=agent.owner, workspace=wid):
            return confirmed_documents(agent.store, workspace, actor)
        first = SpecRef.model_validate(agent.store.status(wid)['spec_ref'])
        assert known() == frozenset(), 'a build without an approved card'
        # a reference that names no build of this workspace, approved: a design the model wrote and nobody built
        agent.decide(first.model_copy(update={'version': 'f' * 64, 'spec_hash': 'e' * 64}), 'never-built')
        agent.decide(first, 'by-another', actor=agent.owner.model_copy(update={'subject_id': 'u2'}))
        agent.decide(first, 'went-live', subject=DELIVER_SUBJECT)
        agent.store.remember_result(wid, 'forged', {'_pending': False, 'subject': SPEC_SUBJECT, 'decision': 'confirm',
                                                    '_spec': {'spec_ref': first.model_dump(mode='json')}})
        assert known() == frozenset()
        other = agent.products.create(agent.owner)
        record_spec_decision(agent.store, other, agent.owner, first, decision='confirm', request_id='x')
        assert known() == known(workspace=other) == frozenset(), 'another workspace holds the approval, or the build, but not both'
        agent.decide(first, 'build-approval:first')
        assert known() == {(source, sha(OLD))}
        assert known(agent.owner.model_copy(update={'subject_id': 'u2'})) == frozenset()
        second = await agent.build(NEW, 'second-build')
        assert known() == {(source, sha(OLD))}, 'the second build waits for its own card'
        agent.decide(second, 'build-approval:second')
        assert known() == {(source, sha(OLD)), (source, sha(NEW))}
        assert await approved_pins(agent.products, agent.owner, wid, [(source, sha(OLD))]) == ((source, sha(OLD)), (source, sha(NEW)))
        agent.decide(second, 'taken-back', decision='reject')
        assert known() == {(source, sha(OLD))}
        agent.decide(second, 'again')
        for path in (agent.store._find(wid) / 'design' / 'spec-provenance').glob('k-*.json'):
            path.chmod(0o600)
            path.write_text(path.read_text().replace(sha(NEW), 'a' * 64))
        assert known() == frozenset(), 'a build record that cannot be proven confirms nothing'
    carrying(api_db, tmp_path, monkeypatch, body)
