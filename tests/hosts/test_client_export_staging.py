"""slice S1: export staging lives inside the owned workspace writer.

No plaintext project tree may exist outside the workspace tree, in an OS temporary
directory or as an artifact-store blob; retirement preparation must wait for a
running render; a leftover from process death stays owned and is cleared next time.
"""
import asyncio
import io
import tempfile
import threading
import zipfile

import pytest
from starlette.exceptions import HTTPException
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving
from test_client_export import committed
from wiring_harness import settings_for

from agentogami.contracts import AgentSpec, SpecRef
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts import client_export
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ClientExport, ExportRefused, render_project
from agentogami.hosts.new import create_client
from agentogami.hosts.product import principal_binding
from agentogami.kernel.compose.load import spec_hash

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


NONCE = '0123456789abcdef0123456789abcdef'
BODY = {'client': 'staged-export', 'audience': 'customer'}


def _spy_temp(monkeypatch):
    """Record every OS temporary directory request; behaviour is unchanged."""
    calls = []
    for name in ('TemporaryDirectory', 'mkdtemp'):
        original = getattr(tempfile, name)
        def spy(*args, _original=original, _name=name, **kwargs):
            calls.append(_name)
            return _original(*args, **kwargs)
        monkeypatch.setattr(tempfile, name, spy)
    return calls


def _staging(store, wid):
    return store._find(wid) / '.export-staging'


def _names(folder):
    return sorted(str(path.relative_to(folder)) for path in folder.rglob('*')) if folder.exists() else []


@pytest.mark.postgres
def test_d272_export_leaves_no_unattributed_plaintext(api_db, tmp_path_factory, monkeypatch):
    path = tmp_path_factory.mktemp('x1')
    root = api_client(path)
    settings = settings_for(api_db, path, root)
    puts, temporary = [], _spy_temp(monkeypatch)

    async def scenario():
        async with serving(settings, root) as api:
            _, store, wid, _ = await committed(api)
            original = api.host.artifacts.put

            async def put(*args, **kwargs):
                puts.append(args)
                return await original(*args, **kwargs)
            monkeypatch.setattr(api.host.artifacts, 'put', put)
            temporary.clear()  # setup may legitimately use temp folders
            before = _names(settings.artifacts_dir)
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert response.status_code == 200, response.text
            assert zipfile.ZipFile(io.BytesIO(response.content)).testzip() is None
            assert puts == []
            assert 'TemporaryDirectory' not in temporary and 'mkdtemp' not in temporary
            assert not _staging(store, wid).exists()
            assert _names(settings.artifacts_dir) == before, 'export created artifact-store names'

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('retirement_first', [False, True], ids=['either', 'retirement-first'])
def test_d272_preparation_waits_for_a_running_render(api_db, tmp_path_factory, monkeypatch, retirement_first):
    """The preparation waits for the render, and starts the moment it ends. Whether the export's last check of the workspace comes
    before it or after it is a race; `retirement-first` holds that check until the preparation is done."""
    path = tmp_path_factory.mktemp('x2')
    root = api_client(path)
    paused, release = threading.Event(), threading.Event()
    original = client_export.render_project

    def slow(*args, **kwargs):
        paused.set()
        assert release.wait(8)
        return original(*args, **kwargs)
    monkeypatch.setattr(client_export, 'render_project', slow)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            products, store, wid, principal = await committed(api)
            marker = store.root / '.platform' / 'workspace-ids' / wid / 'preparing.json'
            task = asyncio.create_task(ClientExport(api.kernel, products).export(
                principal, wid, **BODY, channels=('authenticated_api',)))
            assert await asyncio.to_thread(paused.wait, 20)
            seen, failure = {}, []

            def prepare():
                try:
                    store._prepare_retirement(wid, principal=principal_binding(principal), retirement_id=NONCE)
                    seen['staging_after'] = _staging(store, wid).exists()
                except BaseException as exc:  # reported to the test thread
                    failure.append(exc)
            preparer = threading.Thread(target=prepare, daemon=True)
            if retirement_first:
                recheck = ClientExport._current

                def late(*args, **kwargs):
                    preparer.join(20)
                    return recheck(*args, **kwargs)
                monkeypatch.setattr(ClientExport, '_current', late)
            preparer.start()
            await asyncio.sleep(0.4)
            assert preparer.is_alive(), 'preparation finished while a render held the owned writer'
            assert not marker.exists() and _staging(store, wid).is_dir()
            release.set()
            try:
                data = await task
            except (ExportRefused, HTTPException) as refused:
                # retirement may win the final recheck; never a success without a ZIP. A workspace that is being deleted is the
                # same 404 to the export as to every route (hosts/product.py `owned`)
                assert not isinstance(refused, HTTPException) or refused.status_code == 404
                data = None
            await asyncio.to_thread(preparer.join, 20)
            assert not preparer.is_alive() and not failure, failure
            assert data is None or not retirement_first
            if data is not None:
                assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
            assert seen == {'staging_after': False}
            assert not _staging(store, wid).exists()
            assert marker.exists()

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_d272_prepared_workspace_refuses_before_any_staging(api_db, tmp_path_factory, monkeypatch):
    path = tmp_path_factory.mktemp('x3')
    root = api_client(path)
    entered, temporary = [], _spy_temp(monkeypatch)
    original = getattr(WorkspaceStore, 'export_staging', None)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, principal = await committed(api)
            store._prepare_retirement(wid, principal=principal_binding(principal), retirement_id=NONCE)

            def spy(self, ws_id):
                entered.append(ws_id)
                return original(self, ws_id)
            monkeypatch.setattr(WorkspaceStore, 'export_staging', spy, raising=False)
            temporary.clear()
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            # S7: every route resolves its store through `owned()`, which answers 404 (as for a foreign workspace) while a
            # workspace is preparing; before S7 the writer's own refusal surfaced as 409. Either way: no staging.
            assert response.status_code == 404, response.text
            assert entered == [], 'staging was opened for a prepared workspace'
            assert 'TemporaryDirectory' not in temporary and 'mkdtemp' not in temporary
            assert not _staging(store, wid).exists()
            assert (store.root / '.platform' / 'workspace-ids' / wid / 'preparing.json').exists()

    on_the_host(root, scenario())


def _source_project(tmp_path):
    source = tmp_path / 'source'
    create_client('source-agent', source)
    client = load_client(source, 'dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(tools={'modules': []}, instructions='The exact committed instructions.')
    spec = AgentSpec.model_validate(raw)
    ref = SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    return spec, client.deploy, ref


def test_d272_process_death_leaves_only_owned_staging_and_next_export_clears_it(tmp_path, monkeypatch):
    from test_workspace_retirement import _child, _ready
    spec, deploy, ref = _source_project(tmp_path)
    store = WorkspaceStore(tmp_path / 'workspaces')
    wid = store.create('owner', principal=('client', 'tenant', 'subject'))
    temp_home = tmp_path / 'os-temp'
    temp_home.mkdir()
    for variable in ('TMPDIR', 'TEMP', 'TMP'):
        monkeypatch.setenv(variable, str(temp_home))
    body = f"""
import agentogami.hosts.client_export as ce
from starlette.exceptions import HTTPException

from agentogami.contracts import AgentSpec, SpecRef
from agentogami.hosts.client import load_client
from agentogami.kernel.compose.load import spec_hash
client = load_client(Path({str(tmp_path / 'source')!r}), 'dev')
raw = client.spec.model_dump(mode='json')
raw.update(tools={{'modules': []}}, instructions='The exact committed instructions.')
spec = AgentSpec.model_validate(raw)
ref = SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
def stop(*args, **kwargs):
    print('ready', flush=True)
    sys.stdin.readline()
ce.check_client = stop
with store.export_staging(wid) as staging:
    ce.render_project(spec, client.deploy, (), client='crash-export', audience=spec.audience,
        channels=('authenticated_api',), spec_ref=ref, staging=staging)
"""
    process = _child(store, wid, body)
    try:
        _ready(process)
        process.kill()
        process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
    leftover = _staging(store, wid)
    assert (leftover / 'crash-export' / 'agent.yaml').is_file(), 'killed render left no owned staging'
    assert list(temp_home.iterdir()) == [], 'plaintext escaped into the OS temporary directory'
    with store.export_staging(wid) as staging:
        assert list(staging.iterdir()) == [], 'stale staging was not cleared'
        data = render_project(spec, deploy, (), client='crash-export', audience=spec.audience,
            channels=('authenticated_api',), spec_ref=ref, staging=staging)
    assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
    assert not leftover.exists()
    assert list(temp_home.iterdir()) == []


@pytest.mark.postgres
def test_d272_aliased_staging_name_refuses_and_leaves_target_untouched(api_db, tmp_path_factory):
    path = tmp_path_factory.mktemp('x5')
    try:
        (path / 'probe').symlink_to(path, target_is_directory=True)
        (path / 'probe').unlink()
    except OSError:
        pytest.skip('symlinks are unavailable here')
    root = api_client(path)
    outside = path / 'outside-target'
    outside.mkdir()
    (outside / 'sentinel.txt').write_text('operator bytes', encoding='utf-8')

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, _ = await committed(api)
            _staging(store, wid).symlink_to(outside, target_is_directory=True)
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert response.status_code == 409, response.text
            assert _names(outside) == ['sentinel.txt']
            assert (outside / 'sentinel.txt').read_text(encoding='utf-8') == 'operator bytes'
            assert _staging(store, wid).is_symlink()

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_d272_cancelled_export_waits_for_the_thread_and_removes_staging(api_db, tmp_path_factory, monkeypatch):
    path = tmp_path_factory.mktemp('x6')
    root = api_client(path)
    paused, release = threading.Event(), threading.Event()
    original = client_export.render_project

    def slow(*args, **kwargs):
        paused.set()
        assert release.wait(8)
        return original(*args, **kwargs)
    monkeypatch.setattr(client_export, 'render_project', slow)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            products, store, wid, principal = await committed(api)
            task = asyncio.create_task(ClientExport(api.kernel, products).export(
                principal, wid, **BODY, channels=('authenticated_api',)))
            assert await asyncio.to_thread(paused.wait, 20)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0.1)
            assert not task.done(), 'cancellation released the task while the render thread still ran'
            assert _staging(store, wid).is_dir()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not _staging(store, wid).exists()

    on_the_host(root, scenario())


def test_d272_failed_cleanup_refuses_and_leaves_the_leftover_inside_the_owned_tree(tmp_path, monkeypatch):
    from brain.ext import workspace
    store = WorkspaceStore(tmp_path / 'workspaces')
    wid = store.create('owner', principal=('client', 'tenant', 'subject'))
    original = workspace.shutil.rmtree

    def failing(path, *args, **kwargs):
        raise PermissionError('simulated cleanup failure')
    with pytest.raises(workspace.WorkspaceError, match='could not be removed'):
        with store.export_staging(wid) as staging:
            (staging / 'plaintext.txt').write_text('project bytes', encoding='utf-8')
            monkeypatch.setattr(workspace.shutil, 'rmtree', failing)
    monkeypatch.setattr(workspace.shutil, 'rmtree', original)
    leftover = _staging(store, wid)
    assert (leftover / 'plaintext.txt').is_file() and leftover.parent == store._find(wid)
    with store.export_staging(wid) as staging:  # the next export clears it
        assert list(staging.iterdir()) == []


@pytest.mark.postgres
def test_d272_staging_name_is_engine_internal_and_export_still_works(api_db, tmp_path_factory):
    from brain.ext.workspace import AuthorityError
    path = tmp_path_factory.mktemp('x8')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, _ = await committed(api)
            for rel in ('.export-staging', '.export-staging/x', '.export-staging/keep.md'):
                for authority in ('brain', 'tools'):
                    with pytest.raises(AuthorityError):
                        store.write_file(wid, rel, 'forged', authority)
                response = await api.client.put(f'/api/workspaces/{wid}/files/{rel}', headers=ALICE,
                    json={'content': 'forged'})
                assert response.status_code in (403, 409), (rel, response.status_code, response.text)
            assert not _staging(store, wid).exists()
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE, json=BODY)
            assert response.status_code == 200, response.text

    on_the_host(root, scenario())
