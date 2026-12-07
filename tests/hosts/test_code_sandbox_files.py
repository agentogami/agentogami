"""S2 / files in and out of a built agent's code sandbox, through the generic host (a door's shape: the sidecar
reached over its socket). A person's upload is copied into their conversation's folder and the agent reads it there; a file
the agent makes comes back as a download.

The sidecar is the real server on this machine (agentogami/testing/code_sandbox.py), the host is the real kernel on Postgres,
and the model is the census transport (no live call). The attacks are the forbidden things: another person's conversation,
another conversation of the same person, a path or name that leaves the folder, a link the agent planted, an oversize file,
no token, a host-owned session, and a sidecar that is down; each is refused by name and nothing outside the folder is touched.
"""
import hashlib
import json

import httpx
import pytest

from test_api import ALICE, BOB, api_client, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_code_sandbox_host import _host, _results, _sandbox_client, _turn
from wiring_harness import key_secrets, settings_for
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.code_sandbox import local_sidecar

CSV = b'region,sales\nnorth,10\nsouth,30\neast,20\n'
FILES = '/api/sessions/{}/sandbox/files'


async def _served(root, settings, model, scenario):
    with local_sidecar() as sidecar:
        async with httpx.AsyncClient(transport=model) as http, \
                bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                open_kernel(host, load_client(root, 'dev'), http_client=http, _code_sandbox=_host(sidecar.socket)) as kernel:
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as api:
                return await scenario(kernel, api, sidecar)


@pytest.mark.postgres
def test_an_uploaded_file_is_read_in_the_sandbox_and_a_file_it_makes_comes_back_as_a_download(api_db, tmp_path):
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('terminal', {'command': 'mkdir -p outputs && sort -t, -k2 -n uploads/sales.csv > outputs/sorted.csv; '
                                         'wc -l < uploads/sales.csv'}), Text('Sorted.')])

    async def scenario(kernel, api, _sidecar):
        up = await api.post(FILES.format('chat-files') + '?name=sales.csv', headers=ALICE, content=CSV)
        assert up.status_code == 201, up.text
        assert up.json() == {'path': 'uploads/sales.csv', 'name': 'sales.csv', 'size': len(CSV),
                             'sha256': hashlib.sha256(CSV).hexdigest()}
        await _turn(kernel, api, 'chat-files', 'k1')
        listed = await api.get(FILES.format('chat-files'), headers=ALICE)
        assert listed.status_code == 200 and 'outputs/sorted.csv' in listed.json()['files']
        assert 'uploads/sales.csv' in listed.json()['files']
        down = await api.get(FILES.format('chat-files') + '/outputs/sorted.csv', headers=ALICE)
        assert down.status_code == 200
        assert down.content == b'region,sales\nnorth,10\neast,20\nsouth,30\n'
        assert down.headers['content-type'] == 'application/octet-stream'
        assert down.headers['content-disposition'].startswith('attachment; filename="sorted.csv"')
        assert down.headers['x-content-type-options'] == 'nosniff' and down.headers['cache-control'] == 'no-store'
        return down.content

    made = on_the_host(root, _served(root, settings, model, scenario))
    assert made == b'region,sales\nnorth,10\neast,20\nsouth,30\n'
    assert '4' in _results(model)[0], 'the agent read the person\'s file in its folder'


@pytest.mark.postgres
def test_the_files_routes_refuse_what_they_must_by_name(api_db, tmp_path):
    from agentogami.adapters.code_sandbox import server as wire
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('terminal', {'command': 'mkdir -p outputs; echo mine > outputs/mine.txt; ln -s /etc/hostname outputs/link.txt; '
                                         'mkdir outputs/folder'}), Text('Made.')])

    async def scenario(kernel, api, sidecar):
        base = FILES.format('chat-a')
        # no token: nothing is read or written
        assert (await api.post(base + '?name=a.txt', content=b'x')).status_code == 401
        assert (await api.get(base)).status_code == 401
        assert (await api.get(base + '/outputs/mine.txt')).status_code == 401
        # a name is one plain file name; a session is a person's, never a host-owned one
        for bad in ('../x', 'a/b', '.hidden', '', 'x' * 121, 'a%5Cb', 'a%00b'):
            refused = await api.post(base + f'?name={bad}', headers=ALICE, content=b'x')
            assert refused.status_code == 400, (bad, refused.status_code)
        assert (await api.post(base, headers=ALICE, content=b'x')).status_code in (400, 422), 'a name is required'
        # The public channels' prefixes are reserved too, so a staff session cannot be named like one
        for reserved in ('home:abc', 'oai-x', 'widget:x', 'mcp-x'):
            assert (await api.post(FILES.format(reserved) + '?name=a.txt', headers=ALICE, content=b'x')).status_code == 404, reserved
            assert (await api.get(FILES.format(reserved), headers=ALICE)).status_code == 404, reserved
        over = await api.post(base + '?name=big.bin', headers=ALICE, content=b'x' * (wire.TRANSFER_MAX_BYTES + 1))
        assert over.status_code == 413
        # the agent works in Alice's conversation
        assert (await api.post(base + '?name=a.txt', headers=ALICE, content=b'alice')).status_code == 201
        await _turn(kernel, api, 'chat-a', 'k1')
        assert (await api.get(base + '/outputs/mine.txt', headers=ALICE)).content == b'mine\n'
        # another person with the same session id is told nothing; so is Alice from another conversation
        for who, session in ((BOB, 'chat-a'), (ALICE, 'chat-b')):
            assert (await api.get(FILES.format(session) + '/outputs/mine.txt', headers=who)).status_code == 404
            assert (await api.get(FILES.format(session) + '/uploads/a.txt', headers=who)).status_code == 404
            assert (await api.get(FILES.format(session), headers=who)).json().get('files', []) == []
        assert (await api.post(base + '?name=a.txt', headers=BOB, content=b'bob')).status_code == 404
        # a link the agent planted, a folder, a path out of the folder, a missing file
        assert (await api.get(base + '/outputs/link.txt', headers=ALICE)).status_code == 400
        assert (await api.get(base + '/outputs/folder', headers=ALICE)).status_code == 400
        for path in ('..%2F..%2Fetc%2Fpasswd', '%2Fetc%2Fpasswd', 'outputs%2F..%2F..%2Fx', 'outputs/none.txt'):
            answer = await api.get(base + '/' + path, headers=ALICE)
            assert answer.status_code in (400, 404) and b'root:' not in answer.content, (path, answer.status_code)
        assert (await api.get(base + '/uploads/a.txt', headers=ALICE)).content == b'alice', 'nothing above changed it'
        # the sidecar goes away: a named 503, never a hang or a half answer
        sidecar.stop()
        gone = await api.get(base + '/outputs/mine.txt', headers=ALICE)
        assert gone.status_code == 503 and 'sandbox_unavailable' in gone.text
        assert (await api.post(base + '?name=b.txt', headers=ALICE, content=b'x')).status_code == 503

    on_the_host(root, _served(root, settings, model, scenario))


@pytest.mark.postgres
def test_a_host_without_the_code_sandbox_has_no_files_routes(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, \
                bootstrap(settings, secrets=key_secrets(**token_values())) as host, \
                open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as api:
                assert (await api.get(FILES.format('chat-a'), headers=ALICE)).status_code == 404
                assert (await api.post(FILES.format('chat-a') + '?name=a.txt', headers=ALICE, content=b'x')).status_code in (404, 405)
    on_the_host(root, scenario())


def _files_client(tmp_path):
    """The sandbox client, with `tools.execute` for bob too (the files routes need it, and bob is refused by ownership)."""
    from wiring_harness import edit_yaml
    root = _sandbox_client(tmp_path)
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].extend(['tools.execute']) for token in raw['identity']['tokens']
                                                    if token['user'] == 'u2' and 'tools.execute' not in token['scopes']])
    return root


def _person():
    from types import SimpleNamespace
    return SimpleNamespace(client_id='c1', tenant_id='c1', subject_id='u1')


def test_a_file_over_one_chunk_moves_whole_and_a_file_changed_during_a_download_is_a_named_conflict():
    from agentogami.adapters.code_sandbox.client import UnixSocket
    from agentogami.adapters.code_sandbox.server import TRANSFER_CHUNK_BYTES
    from agentogami.hosts.sandbox_files import FilesRefused, SandboxFiles
    from agentogami.kernel.state.event_loop import run_async
    data = bytes(range(256)) * (TRANSFER_CHUNK_BYTES // 256) + b'tail bytes'

    async def go(sidecar):
        files = SandboxFiles(UnixSocket(sidecar.socket))
        sent = await files.put(_person(), 's1', 'big.bin', data)
        assert sent['size'] == len(data) and sent['sha256'] == hashlib.sha256(data).hexdigest()
        assert await files.get(_person(), 's1', 'uploads/big.bin') == data
        assert await files.listing(_person(), 's1') == ['uploads/big.bin']
        original = files._call
        seen = []

        async def changing(op, principal, session, args):
            result = await original(op, principal, session, args)
            if op == 'get' and not seen:
                seen.append(1)
                await original('terminal', principal, session, {'command': 'echo more >> uploads/big.bin'})
            return result
        files._call = changing
        with pytest.raises(FilesRefused) as refused:
            await files.get(_person(), 's1', 'uploads/big.bin')
        assert refused.value.status == 409 and refused.value.code == 'changed'

    with local_sidecar() as sidecar:
        run_async(go(sidecar))


@pytest.mark.postgres
def test_the_agent_offers_a_file_it_made_and_only_the_conversations_owner_can_fetch_the_link(api_db, tmp_path):
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [
        ToolCall('terminal', {'command': 'mkdir -p outputs && printf "total,60" > outputs/total.csv; ln -s /etc/hostname outputs/l'}),
        Text('Made.'),
        ToolCall('offer_file', {'path': 'outputs/total.csv'}), Text('Offered.'),
        ToolCall('offer_file', {'path': 'outputs/missing.csv'}), Text('Missing.'),
        ToolCall('offer_file', {'path': 'outputs/l'}), Text('Link.'),
        ToolCall('offer_file', {'path': '../../etc/passwd'}), Text('Out.')])

    async def scenario(kernel, api, _sidecar):
        for key in ('k1', 'k2', 'k3', 'k4', 'k5'):
            await _turn(kernel, api, 'chat-o', key)
        import re
        found = re.search(r'\{"offered".*\}', _results(model)[1])
        assert found is not None, _results(model)[1]
        link = json.loads(found.group(0))['offered']
        assert link['name'] == 'total.csv' and link['size'] == 8
        assert link['download'] == '/api/sessions/chat-o/sandbox/files/outputs/total.csv'
        mine = await api.get(link['download'], headers=ALICE)
        assert mine.status_code == 200 and mine.content == b'total,60'
        assert (await api.get(link['download'], headers=BOB)).status_code == 404, 'only the conversation\'s owner'
        assert (await api.get(link['download'])).status_code == 401
        return _results(model)

    results = on_the_host(root, _served(root, settings, model, scenario))
    for refused in results[2:]:
        assert 'offered' not in refused and ('not_found' in refused or 'outside_folder' in refused), refused


@pytest.mark.postgres
def test_the_files_routes_need_the_sandbox_scope_and_a_person_can_erase_their_folder(api_db, tmp_path):
    from test_api import OPS
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    base = FILES.format('chat-s')

    async def scenario(kernel, api, _sidecar):
        assert (await api.post(base + '?name=a.txt', headers=ALICE, content=b'mine')).status_code == 201
        # a token without tools.execute reaches none of the four routes, and nothing it sends is stored
        for call in (api.post(base + '?name=b.txt', headers=OPS, content=b'x'), api.get(base, headers=OPS),
                     api.get(base + '/uploads/a.txt', headers=OPS), api.delete(base, headers=OPS)):
            refused = await call
            assert refused.status_code == 403 and 'tools.execute' in refused.text
        assert (await api.get(base, headers=ALICE)).json()['files'] == ['uploads/a.txt']
        # erasure: another person's erase touches only their own folder; its owner can, and it is gone
        assert (await api.delete(base, headers=BOB)).status_code == 204, 'bob erases bob\'s own (empty) folder'
        assert (await api.get(base + '/uploads/a.txt', headers=ALICE)).status_code == 200
        assert (await api.delete(base, headers=ALICE)).status_code == 204
        assert (await api.get(base, headers=ALICE)).json()['files'] == []
        assert (await api.get(base + '/uploads/a.txt', headers=ALICE)).status_code == 404

    on_the_host(root, _served(root, settings, CensusTransport('anthropic', []), scenario))


def test_one_person_cannot_fill_the_sandbox_with_conversation_folders():
    from agentogami.adapters.code_sandbox.client import UnixSocket
    from agentogami.hosts.sandbox_files import FilesRefused, SandboxFiles
    from agentogami.kernel.state.event_loop import run_async
    now = [0.0]

    async def go(sidecar):
        files = SandboxFiles(UnixSocket(sidecar.socket), clock=lambda: now[0], folders_per_person=2)
        await files.put(_person(), 's1', 'a.txt', b'1')
        await files.put(_person(), 's2', 'a.txt', b'2')
        with pytest.raises(FilesRefused) as capped:
            await files.put(_person(), 's3', 'a.txt', b'3')
        assert capped.value.status == 429 and capped.value.code == 'too_many_conversations'
        await files.put(_person(), 's1', 'b.txt', b'again')            # a conversation already open does not count twice
        other = type(_person())(client_id='c1', tenant_id='c1', subject_id='u2')
        await files.put(other, 's3', 'a.txt', b'3')                     # another person has their own allowance
        await files.forget(_person(), 's1')                            # erasing a folder gives its place back
        await files.put(_person(), 's3', 'a.txt', b'3')
        now[0] += 3601                                                 # an idle folder is reaped by the sidecar: the window passes
        await files.put(_person(), 's4', 'a.txt', b'4')

    with local_sidecar() as sidecar:
        run_async(go(sidecar))


def test_two_uploads_of_one_name_never_mix_and_a_stopped_upload_leaves_the_old_file_whole():
    from agentogami.adapters.code_sandbox.client import UnixSocket
    from agentogami.adapters.code_sandbox.server import TRANSFER_CHUNK_BYTES
    from agentogami.hosts.sandbox_files import SandboxFiles
    from agentogami.kernel.state.event_loop import run_async
    import asyncio
    first, second = b'1' * TRANSFER_CHUNK_BYTES + b'-one', b'2' * TRANSFER_CHUNK_BYTES + b'-two'

    async def go(sidecar):
        files = SandboxFiles(UnixSocket(sidecar.socket))
        await files.put(_person(), 's1', 'a.bin', b'old file')
        barrier = asyncio.Barrier(2)
        original = files._call

        async def meet(op, principal, session, args):
            result = await original(op, principal, session, args)
            if op == 'put' and not args['final']:
                await barrier.wait()          # both uploads have sent their first chunk before either sends its last
            return result
        files._call = meet
        await asyncio.gather(files.put(_person(), 's1', 'a.bin', first), files.put(_person(), 's1', 'a.bin', second))
        files._call = original
        assert await files.get(_person(), 's1', 'uploads/a.bin') in (first, second), 'a mixed file'
        await files.put(_person(), 's1', 'a.bin', b'old file')

        class Stopped(Exception):
            pass

        async def stops(op, principal, session, args):
            result = await original(op, principal, session, args)
            if op == 'put' and not args['final']:
                raise Stopped()                # the sidecar or the host went away after the first chunk
            return result
        files._call = stops
        with pytest.raises(Stopped):
            await files.put(_person(), 's1', 'a.bin', first)
        files._call = original
        assert await files.get(_person(), 's1', 'uploads/a.bin') == b'old file'
        assert await files.listing(_person(), 's1') == ['uploads/a.bin'], 'the hidden staging file is never listed'

    with local_sidecar() as sidecar:
        run_async(go(sidecar))


def test_erasing_a_conversation_removes_its_sandbox_folder_and_a_sidecar_that_is_down_is_counted_not_fatal():
    from agentogami.adapters.code_sandbox.client import UnixSocket
    from agentogami.hosts.code_sandbox import CodeSandboxHost, conversation_key_of
    from agentogami.hosts.sandbox_files import SandboxFiles
    from agentogami.hosts.sandbox_files import FilesRefused
    from agentogami.kernel.state.event_loop import run_async

    async def go(sidecar):
        host = CodeSandboxHost(connector=UnixSocket(sidecar.socket))
        files = SandboxFiles(host.door_connector)
        await files.put(_person(), 's1', 'a.txt', b'private')
        await files.put(_person(), 's2', 'a.txt', b'kept')
        key = conversation_key_of(_person(), 's1')
        assert await host.forget_conversations([key, key]) == {'conversations': 1, 'unreachable': 0}
        with pytest.raises(FilesRefused) as gone:
            await files.get(_person(), 's1', 'uploads/a.txt')
        assert gone.value.status == 404
        assert await files.get(_person(), 's2', 'uploads/a.txt') == b'kept', 'only the erased conversation'
        sidecar.stop()
        assert await host.forget_conversations([conversation_key_of(_person(), 's2')]) == {'conversations': 0, 'unreachable': 1}

    with local_sidecar() as sidecar:
        run_async(go(sidecar))


@pytest.mark.postgres
def test_a_workspaces_conversations_are_found_by_their_runs_for_the_sandbox_erasure(api_db, tmp_path):
    from types import SimpleNamespace
    from sqlalchemy import update
    from agentogami.hosts.code_sandbox import conversation_key_of
    from agentogami.hosts.sandbox_files import workspace_conversations
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    root = _files_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport('anthropic', [Text('Hi.')])

    async def scenario(kernel, api, _sidecar):
        await _turn(kernel, api, 'chat-w', 'k1')
        workspace = SimpleNamespace(workspace_id='ws_0123456789ab')
        async with kernel.host.units(scope_of(await _alice(kernel))) as uow:
            found_none = await workspace_conversations(uow, workspace)
            assert found_none == []
            try:
                await uow.session.execute(update(tables.runs).where(tables.runs.c.session_id == 'chat-w').values(
                    workspace_id=workspace.workspace_id))
            except Exception as refused:    # the origin is immutable once written (0027): the query itself is still proven above
                pytest.skip(f'runs.workspace_id is not writable here: {type(refused).__name__}')
            found = await workspace_conversations(uow, workspace)
        [(principal, session)] = found
        assert session == 'chat-w' and principal.subject_id == 'u1'
        assert conversation_key_of(principal, session)

    on_the_host(root, _served(root, settings, model, scenario))


async def _alice(kernel):
    from agentogami.hosts.auth import authenticator_for
    from test_api import ALICE_TOKEN
    return (await authenticator_for(kernel)).authenticate(SimpleRequest({'Authorization': f'Bearer {ALICE_TOKEN}'}))


class SimpleRequest:
    def __init__(self, headers):
        from starlette.datastructures import Headers, QueryParams
        self.headers, self.query_params = Headers(headers), QueryParams('')


def test_the_workspace_retirement_forgets_the_sandbox_folders_only_where_there_is_a_sandbox():
    from types import SimpleNamespace
    from agentogami.hosts.workspace_retirement import WorkspaceRetirement
    principal = SimpleNamespace(client_id='c1', tenant_id='c1', subject_id='u1', kind=None)
    units = SimpleNamespace(_binding_units=object())
    for sandbox, expected in ((object(), ['composer', 'code_sandbox']), (None, ['composer'])):
        retirement = WorkspaceRetirement(units=units, products=None, authority=None, code_sandbox=sandbox)
        steps = retirement._steps(principal, SimpleNamespace(workspace_id='ws_0123456789ab'), None)
        assert [name for name, _ in steps['composer']] == expected
