"""The conversation's files are in the code sandbox's `uploads/` before the code runs, so the model reads a file where it used to
type it out.

The measured problem: an agent that analyses a table of the conversation had no way to hand it to the code sandbox except by
writing every row into its tool call (one reply: 52 s and 2,132 output tokens; the same step with the file passed by reference:
3.5 s and 23 tokens). The sandbox's `uploads/` held only what a route put there, and no chat page calls that route, so the
sentence "the person's own uploads are in uploads/" was untrue. Now, before the first sandbox call of a run, the host puts the
files of THIS conversation there (the same set a designed tool's `File` argument names: uploads, pasted `[File: name]` blocks, the
person's own messages) through the sidecar's own `put`.

On the real sidecar (agentogami/testing/code_sandbox.py), the real kernel on Postgres, and a scripted model. The attacks:
another conversation's file, another person's file, and a file name that tries to leave `uploads/` never appear, and what is
staged for one run is staged once.
"""
import json
from pathlib import Path

import httpx
import pytest

from test_api import ALICE, BOB, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_code_sandbox_files import _files_client
from test_code_sandbox_host import _host, _results
from wiring_harness import key_secrets, settings_for
from agentogami.contracts import SpecRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.code_sandbox import local_sidecar

TABLE = 'region,sales\nnorth,10\nsouth,30\neast,20'
ASKED = 'Total the sales, please.\n\n' + TABLE + '\n\nThanks!'


async def _served(root, settings, model, scenario):
    with local_sidecar() as sidecar:
        async with httpx.AsyncClient(transport=model) as http, \
                bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                open_kernel(host, load_client(root, 'dev'), http_client=http, _code_sandbox=_host(sidecar.socket)) as kernel:
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as api:
                return await scenario(kernel, api, sidecar)


async def _say(kernel, api, who, session, key, text):
    """One turn of `who` in `session`: the message, then the run to its end."""
    started = await api.post(f'/api/sessions/{session}/runs', headers=who, json={'input': text, 'request_key': key})
    assert started.status_code == 202, started.text
    [lease] = await kernel.runtime._claim_for_worker(key, 1)
    await kernel.runtime.execute(lease)


def _on_disk(sidecar, name):
    """Every file called `name` in the sidecar's whole work folder, relative to it."""
    return sorted(str(path.relative_to(sidecar.work)) for path in Path(sidecar.work).rglob(name))


@pytest.mark.postgres
def test_a_pasted_table_is_in_uploads_and_the_code_reads_it_by_path_without_the_model_typing_it(api_db, tmp_path):
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('read_file', {'path': 'uploads/message.txt'}),
        ToolCall('terminal', {'command': "python3 -c \"import csv; print(sum(int(r['sales']) for r in "
                                         "csv.DictReader(open('uploads/message.txt'))))\""}),
        Text('The sales total 60.')])

    async def scenario(kernel, api, _sidecar):
        await _say(kernel, api, ALICE, 'chat-table', 'k1', ASKED)

    on_the_host(root, _served(root, settings, model, scenario))
    read, total = _results(model)
    # the table among words is the file; the words around it are not
    assert '1|region,sales' in read and '4|east,20' in read and 'Total the sales' not in read and 'Thanks' not in read
    assert '"exit_code": 0' in total.replace('":0', '": 0') and '60' in total
    # what the model wrote as each call's input names the path; no row of the table is typed by it
    typed = [block['input'] for message in json.loads(model.requests[-1].body)['messages'] if message['role'] == 'assistant'
             for block in message['content'] if isinstance(block, dict) and block.get('type') == 'tool_use']
    assert not any('north,10' in json.dumps(call) for call in typed), typed


@pytest.mark.postgres
def test_a_pasted_file_block_and_the_earlier_messages_are_in_uploads_under_their_names(api_db, tmp_path):
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        Text('Noted.'),
        ToolCall('search_files', {'pattern': '*', 'target': 'files', 'path': 'uploads'}),
        ToolCall('read_file', {'path': 'uploads/message-1.txt'}),
        ToolCall('read_file', {'path': 'uploads/august.csv'}),
        Text('Done.')])

    async def scenario(kernel, api, _sidecar):
        await _say(kernel, api, ALICE, 'chat-two', 'k1', ASKED)
        await _say(kernel, api, ALICE, 'chat-two', 'k2',
                   'Sort the first table, then add this one.\n\n[File: august.csv]\nregion,sales\nwest,5\n[End of file august.csv]')

    on_the_host(root, _served(root, settings, model, scenario))
    listing, earlier, block = _results(model)
    assert all(path in listing for path in ('uploads/august.csv', 'uploads/message.txt', 'uploads/message-1.txt')), listing
    assert '2|north,10' in earlier and 'south,30' in earlier, 'the table of the message before'
    assert '1|region,sales' in block and '2|west,5' in block


@pytest.mark.postgres
def test_another_conversations_file_and_another_persons_never_reach_this_conversations_uploads(api_db, tmp_path):
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('terminal', {'command': 'ls uploads'}), Text('Bob noted.'),
        ToolCall('terminal', {'command': 'ls uploads'}), Text('Alice noted.'),
        ToolCall('search_files', {'pattern': '*', 'target': 'files', 'path': '.'}),
        ToolCall('read_file', {'path': 'uploads/other.csv'}),
        ToolCall('read_file', {'path': 'uploads/bobs.csv'}),
        ToolCall('read_file', {'path': '../../bobs-chat/uploads/bobs.csv'}),
        Text('Done.')])

    async def scenario(kernel, api, sidecar):
        await _say(kernel, api, BOB, 'bobs-chat', 'k1', 'Mine:\n[File: bobs.csv]\nsecret,1\n[End of file bobs.csv]')
        await _say(kernel, api, ALICE, 'her-other-chat', 'k2', 'Mine:\n[File: other.csv]\nsecret,2\n[End of file other.csv]')
        await _say(kernel, api, ALICE, 'her-chat', 'k3', 'Total this: ' + TABLE)
        # each file is in the folder of the conversation it belongs to, and in no other
        return _on_disk(sidecar, 'bobs.csv'), _on_disk(sidecar, 'other.csv')

    bobs_file, other_file = on_the_host(root, _served(root, settings, model, scenario))
    assert len(bobs_file) == 1 and len(other_file) == 1 and bobs_file[0].endswith('/uploads/bobs.csv')
    assert bobs_file[0] != other_file[0].replace('other.csv', 'bobs.csv')
    bobs_ls, other_ls, listing, other, bobs, climbing = _results(model)
    assert 'bobs.csv' in bobs_ls and 'other.csv' in other_ls
    assert 'uploads/message.txt' in listing
    assert 'bobs.csv' not in listing and 'other.csv' not in listing, 'the conversation holds only its own files'
    for refused in (other, bobs, climbing):
        assert 'not_found' in refused or 'outside_folder' in refused, refused
        assert 'secret' not in refused


@pytest.mark.parametrize('given', ['../../escape.txt', '/etc/cron.d/escape.txt', '..\\..\\escape.txt', 'a/../../escape.txt',
                                   '.../escape.txt'])
@pytest.mark.postgres
def test_a_file_name_that_tries_to_leave_uploads_is_staged_as_a_plain_name_inside_it(api_db, tmp_path, given):
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('search_files', {'pattern': 'escape*', 'target': 'files', 'path': '.'}), Text('Done.')])

    async def scenario(kernel, api, sidecar):
        await _say(kernel, api, ALICE, 'chat-names', 'k1', f'Look.\n[File: {given}]\nx,y\n1,2\n[End of file {given}]')
        return _on_disk(sidecar, 'escape.txt')

    found = on_the_host(root, _served(root, settings, model, scenario))
    assert found and all(path.endswith('/uploads/escape.txt') for path in found), found
    assert len(found) == 1, 'in the conversation folder only'
    [listing] = _results(model)
    assert 'uploads/escape.txt' in listing


@pytest.mark.parametrize('given', ['', ' ', '.', '..', '...', '.hidden', 'x' * 300])
def test_a_name_with_nothing_usable_is_still_staged_under_a_safe_name(given):
    from agentogami.hosts.sandbox_staging import staged_name
    from agentogami.hosts.sandbox_files import safe_name
    name = staged_name(given, 'pasted')
    assert safe_name(name) == name and not name.startswith('.') and len(name) <= 120


def test_the_names_a_file_is_staged_under_are_its_own_and_a_document_keeps_its_original_name_free():
    from agentogami.hosts.sandbox_staging import staged_name
    assert staged_name('weekly.csv', 'attachment') == 'weekly.csv'
    assert staged_name('notes.MD', 'attachment') == 'notes.MD'
    # a PDF or Word file is staged as its text; the name `report.pdf` stays free for the original bytes a person may upload
    assert staged_name('report.pdf', 'attachment') == 'report.pdf.txt'
    assert staged_name('letter.docx', 'attachment') == 'letter.docx.txt'
    assert staged_name('august.csv', 'pasted') == 'august.csv'
    assert staged_name('message', 'message') == 'message.txt'
    assert staged_name('message-3', 'message') == 'message-3.txt'
    assert staged_name('a/b\\c.csv', 'pasted') == 'c.csv'
    assert staged_name('x' * 130 + '.csv', 'pasted').endswith('.csv') and len(staged_name('x' * 130 + '.csv', 'pasted')) <= 120


def test_two_files_of_one_name_are_staged_once_and_the_one_that_comes_first_wins():
    from agentogami.hosts.sandbox_staging import plan
    from agentogami.kernel.dispatch.conversation_files import ConversationFile
    # the files come newest first, and the newest of a name wins (a person who sends a corrected export means that one)
    assert plan([ConversationFile('a.csv', 'new', 'pasted'), ConversationFile('a.csv', 'old', 'pasted'),
                 ConversationFile('message', 'm', 'message')]) == [('a.csv', b'new'), ('message.txt', b'm')]
    # a file whose own name is `message.txt` wins over the message, as a file named `message` wins in a tool's reference
    assert plan([ConversationFile('message.txt', 'mine', 'pasted'), ConversationFile('message', 'm', 'message')]) == [
        ('message.txt', b'mine')]
    # two names that come to one plain name are one file as well: the folder part is not part of a name
    assert plan([ConversationFile('x/a.csv', '1', 'pasted'), ConversationFile('y/a.csv', '2', 'pasted')]) == [('a.csv', b'1')]


def test_calls_of_one_run_at_the_same_moment_stage_once_and_only_the_newest_runs_are_remembered(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from agentogami.adapters.code_sandbox import client
    from agentogami.hosts.sandbox_staging import Staged
    from agentogami.kernel.dispatch.conversation_files import ConversationFile
    from agentogami.testing.db import run_async
    puts = []

    async def slow(connector, op, key, args, **more):
        assert op == 'put' and key == 'k'
        puts.append(args['path'])
        await asyncio.sleep(0.02)
    monkeypatch.setattr(client, 'request', slow)

    class Files:
        async def all_files(self, deps, *, max_files, max_bytes):
            return [ConversationFile('a.csv', 'x', 'pasted'), ConversationFile('message', 'm', 'message')]

    def run(name):
        return SimpleNamespace(identity=SimpleNamespace(run_id=name))

    async def scenario():
        staged = Staged(remembered=2)
        await asyncio.gather(staged(Files(), run('r1'), None, 'k'), staged(Files(), run('r1'), None, 'k'))
        assert puts == ['uploads/a.csv', 'uploads/message.txt'], 'two calls at once, one staging'
        await staged(Files(), run('r1'), None, 'k')
        assert len(puts) == 2, 'a call after it finds the files there'
        await staged(Files(), run('r2'), None, 'k')
        await staged(Files(), run('r3'), None, 'k')       # r1 is no longer remembered
        assert len(puts) == 6
        await staged(Files(), run('r1'), None, 'k')
        assert len(puts) == 8, 'a forgotten run stages once more, which changes nothing'
    run_async(scenario())


@pytest.mark.postgres
def test_the_count_and_the_bytes_staged_are_limited_and_the_newest_files_are_the_ones_kept(api_db, tmp_path, monkeypatch):
    from agentogami.hosts import sandbox_staging
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    monkeypatch.setattr(sandbox_staging, 'STAGED_FILES', 3)
    monkeypatch.setattr(sandbox_staging, 'STAGED_BYTES', 40)
    model = CensusTransport('anthropic', [
        ToolCall('search_files', {'pattern': '*', 'target': 'files', 'path': 'uploads'}), Text('Done.')])
    blocks = ''.join(f'[File: f{n}.csv]\n{"x" * (60 if n == 4 else 10)}\n[End of file f{n}.csv]\n' for n in range(1, 6))

    async def scenario(kernel, api, _sidecar):
        await _say(kernel, api, ALICE, 'chat-limits', 'k1', blocks)

    on_the_host(root, _served(root, settings, model, scenario))
    [listing] = _results(model)
    # newest first: f5, f4 (60 bytes: over what is left, so left out), f3, f2; at most 3 files, and the message itself is the oldest
    kept = sorted(part for part in ('f1.csv', 'f2.csv', 'f3.csv', 'f4.csv', 'f5.csv', 'message.txt') if part in listing)
    assert kept == ['f2.csv', 'f3.csv', 'f5.csv'], listing


@pytest.mark.postgres
def test_the_files_are_staged_once_for_a_run_with_several_sandbox_calls_and_again_for_the_next_run(api_db, tmp_path, monkeypatch):
    from agentogami.adapters.code_sandbox import client
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('read_file', {'path': 'uploads/message.txt'}), ToolCall('terminal', {'command': 'ls uploads'}),
        ToolCall('search_files', {'pattern': '*', 'target': 'files', 'path': 'uploads'}), Text('First.'),
        ToolCall('read_file', {'path': 'uploads/message.txt'}), Text('Second.')])
    puts = []
    real = client.request

    async def counting(connector, op, conversation, args, **more):
        if op == 'put':
            puts.append(args['path'])
        return await real(connector, op, conversation, args, **more)
    monkeypatch.setattr(client, 'request', counting)

    async def scenario(kernel, api, _sidecar):
        await _say(kernel, api, ALICE, 'chat-once', 'k1', ASKED)
        first = list(puts)
        await _say(kernel, api, ALICE, 'chat-once', 'k2', 'And again.')
        return first, list(puts)

    first, both = on_the_host(root, _served(root, settings, model, scenario))
    assert first == ['uploads/message.txt'], 'three sandbox calls, one staging'
    assert both == ['uploads/message.txt', 'uploads/message.txt', 'uploads/message-1.txt'], 'the next run stages its own set'


@pytest.mark.postgres
def test_a_sandbox_that_cannot_be_reached_still_answers_by_name_and_the_next_call_stages_again(api_db, tmp_path, monkeypatch):
    from agentogami.adapters.code_sandbox import client
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('read_file', {'path': 'uploads/message.txt'}), ToolCall('read_file', {'path': 'uploads/message.txt'}),
        Text('Done.')])
    real, failing = client.request, [True]

    async def flaky(connector, op, conversation, args, **more):
        if op == 'put' and failing:
            failing.clear()
            raise client.SandboxUnavailable('down for a moment')
        return await real(connector, op, conversation, args, **more)
    monkeypatch.setattr(client, 'request', flaky)

    async def scenario(kernel, api, _sidecar):
        await _say(kernel, api, ALICE, 'chat-flaky', 'k1', ASKED)

    on_the_host(root, _served(root, settings, model, scenario))
    first, second = _results(model)
    assert 'not_found' in first, 'the file was not there for the first call, and the call said so by name'
    assert '1|region,sales' in second, 'the staging that failed is tried again by the next call of the run'


@pytest.mark.postgres
def test_an_attached_file_is_in_uploads_by_its_name_and_no_other_persons_or_conversations_attachment_is(api_db, tmp_path):
    from agentogami.hosts.product import ProductServices
    from test_api import CAROL
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('terminal', {'command': 'ls uploads'}), Text('Bob listed.'),
        ToolCall('search_files', {'pattern': '*', 'target': 'files', 'path': '.'}),
        ToolCall('read_file', {'path': 'uploads/weekly.csv'}),
        ToolCall('read_file', {'path': 'uploads/bobs.csv'}), ToolCall('read_file', {'path': 'uploads/tenant-two.csv'}),
        ToolCall('read_file', {'path': 'uploads/hers-elsewhere.csv'}), Text('Done.')])

    async def scenario():
        with local_sidecar() as sidecar:
            async with httpx.AsyncClient(transport=model) as http, \
                    bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                    open_kernel(host, load_client(root, 'dev'), http_client=http, products=ProductServices(tmp_path / 'workspaces'),
                                _code_sandbox=_host(sidecar.socket)) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as api:
                    async def attach(who, session, name, data):
                        response = await api.post(f'/api/sessions/{session}/attachments', headers=who,
                                                  files=[('files', (name, data, 'text/csv'))])
                        assert response.status_code == 201, response.text
                        return response.json()[0]['artifact_ref']

                    async def run(who, session, key, ref):
                        started = await api.post(f'/api/sessions/{session}/runs', headers=who,
                                                 json={'input': 'go', 'request_key': key, 'attachment_refs': [ref]})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                    bobs = await attach(BOB, 'bobs-chat', 'bobs.csv', b'secret,1\n')
                    await attach(CAROL, 'her-chat', 'tenant-two.csv', b'secret,2\n')        # the same session id, another tenant
                    await attach(ALICE, 'elsewhere', 'hers-elsewhere.csv', b'secret,3\n')    # her own other conversation
                    mine = await attach(ALICE, 'her-chat', 'weekly.csv', b'week,revenue\n1,10\n2,20\n')
                    await run(BOB, 'bobs-chat', 'k1', bobs)
                    await run(ALICE, 'her-chat', 'k2', mine)
    on_the_host(root, scenario())
    _bob, listing, weekly, *refused = _results(model)
    assert 'uploads/weekly.csv' in listing and 'bobs.csv' not in listing and 'tenant-two' not in listing
    assert 'hers-elsewhere' not in listing
    assert '1|week,revenue' in weekly and '3|2,20' in weekly
    assert len(refused) == 3 and all('not_found' in text and 'secret' not in text for text in refused), refused


@pytest.mark.postgres
@pytest.mark.usefixtures('studio_on_a_non_brain_client')
def test_a_file_attached_to_a_built_agents_try_out_is_in_uploads_and_no_other_conversations_file_is(api_db, tmp_path):
    """Studio's try-out of a BUILT agent starts through `/api/workspaces/{id}/agent/runs`, in the session `agent:<id>`, not through
    `/api/sessions/{id}/runs`. The file the workspace's own person attached there must reach the built agent's sandbox the same way."""
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.product import ProductServices
    from test_api import Api, CAROL
    from test_brain_designer_rollback import workspace
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    products = ProductServices(root / 'workspaces')    # the folder `workspace` builds in
    model = CensusTransport('anthropic', [
        ToolCall('search_files', {'pattern': '*', 'target': 'files', 'path': '.'}),
        ToolCall('read_file', {'path': 'uploads/sales.csv'}),
        ToolCall('read_file', {'path': 'uploads/bobs.csv'}), ToolCall('read_file', {'path': 'uploads/tenant-two.csv'}),
        ToolCall('read_file', {'path': 'uploads/hers-elsewhere.csv'}), ToolCall('read_file', {'path': 'uploads/hers-other-agent.csv'}),
        Text('Done.')])

    async def scenario():
        with local_sidecar() as sidecar:
            async with httpx.AsyncClient(transport=model) as http, \
                    bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                    open_kernel(host, load_client(root, 'dev'), http_client=http, products=products,
                                _code_sandbox=_host(sidecar.socket)) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as client:
                    api = Api(client, kernel, host)
                    wid, store, _buildspec, typed = await workspace(api, root)
                    # the person chose an internal agent; a design with the code sandbox is built as `operator`
                    status = store.status(wid)
                    store.set_build_audience(wid, expected_revision=store.build_audience(wid)['revision'], audience='internal',
                                             principal=status['principal'])
                    await typed('Analyse the file the person attached.', 'built-with-sandbox',
                                extra={'capabilities': {'code_sandbox': {}}})
                    built = await kernel.composer._snapshot(SpecRef.model_validate(store.status(wid)['spec_ref']))
                    assert built.profile.value == 'operator' and 'code_sandbox' in built.capabilities, built.profile
                    alice = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER,
                                      scopes=frozenset())
                    other_wid = products.create(alice)         # her other built agent's try-out: another session

                    async def attach(who, session, name, data):
                        response = await client.post(f'/api/sessions/{session}/attachments', headers=who,
                                                     files=[('files', (name, data, 'text/csv'))])
                        assert response.status_code == 201, response.text
                        return response.json()[0]['artifact_ref']
                    await attach(BOB, 'bobs-chat', 'bobs.csv', b'secret,1\n')
                    # another person cannot attach to this agent's try-out at all: the route refuses a workspace that is not theirs
                    for stranger in (BOB, CAROL):
                        refused_attach = await client.post(f'/api/sessions/agent:{wid}/attachments', headers=stranger,
                                                           files=[('files', ('tenant-two.csv', b'secret,2\n', 'text/csv'))])
                        assert refused_attach.status_code == 404, refused_attach.text
                    await attach(ALICE, 'elsewhere', 'hers-elsewhere.csv', b'secret,3\n')     # her own other conversation
                    await attach(ALICE, f'agent:{other_wid}', 'hers-other-agent.csv', b'secret,4\n')
                    mine = await attach(ALICE, f'agent:{wid}', 'sales.csv', b'region,sales\nnorth,10\nsouth,30\n')
                    started = await client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                                                json={'input': 'Total the sales.', 'request_key': 'try-out',
                                                      'attachment_refs': [mine]})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('try-out', 1)
                    await kernel.runtime.execute(lease)
                    done = await client.get(f"/api/workspaces/{wid}/agent/runs/{lease.run_id}", headers=ALICE)
                    assert done.status_code == 200 and done.json()['status'] == 'completed', done.text
    on_the_host(root, scenario())
    listing, sales, *refused = _results(model)
    assert 'uploads/sales.csv' in listing, listing
    assert '1|region,sales' in sales and '2|north,10' in sales and '3|south,30' in sales, sales
    for other in ('bobs.csv', 'tenant-two', 'hers-elsewhere', 'hers-other-agent'):
        assert other not in listing, (other, listing)
    assert len(refused) == 4 and all('not_found' in text and 'secret' not in text for text in refused), refused
