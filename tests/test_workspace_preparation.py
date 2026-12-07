"""D263/D272: reversible local preparation is closed until resolved recovery."""
import json
from pathlib import Path

import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore


OWNER = {'client_id': 'client', 'tenant_id': 'tenant', 'subject_id': 'owner'}
NONCE = 'a' * 32


def test_d272_preparation_excludes_process_already_waiting_for_writer(tmp_path):
    # Reuse the existing retirement suite's real process/pipe rendezvous.
    from test_workspace_retirement import _child, _ready
    store = WorkspaceStore(tmp_path / 'workspaces')
    wid = store.create('owner', principal=tuple(OWNER.values()))
    body = """
original = os.open
def opening(path, *args, **kwargs):
    fd = original(path, *args, **kwargs)
    if Path(path).name == '.writer.lock':
        print('ready', flush=True)
    return fd
os.open = opening
try:
    store.write_resource(wid, 'resources/late.txt', 'must never publish')
except WorkspaceError as exc:
    assert 'prepar' in str(exc)
    print('refused', flush=True)
else:
    raise AssertionError('queued process published after preparation')
"""
    process = None
    try:
        with store.writer(wid):
            process = _child(store, wid, body)
            _ready(process)
            store._prepare_retirement(wid, principal=OWNER, retirement_id=NONCE)
        output, errors = process.communicate(timeout=10)
        assert process.returncode == 0, errors
        assert output.strip() == 'refused'
        assert not (store._find(wid) / 'resources/late.txt').exists()
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate(timeout=10)


@pytest.mark.parametrize('transition', ['prepare', 'promote', 'clear'])
def test_d272_retry_resynchronizes_marker_namespace_after_lost_sync(tmp_path, monkeypatch, transition):
    import brain.ext.workspace as module
    store = WorkspaceStore(tmp_path / 'workspaces')
    wid = store.create('owner', principal=tuple(OWNER.values()))
    if transition != 'prepare':
        store._prepare_retirement(wid, principal=OWNER, retirement_id=NONCE)
    marker = store.root / '.platform/workspace-ids' / wid / 'preparing.json'
    real_sync = module._fsync_directory
    failed = False

    def interrupted(path):
        nonlocal failed
        if Path(path) == marker.parent and not failed:
            failed = True
            raise OSError('synthetic lost namespace sync')
        real_sync(path)

    call = {'prepare': store._prepare_retirement, 'promote': store._promote_retirement_preparation,
            'clear': store._clear_retirement_preparation}[transition]
    monkeypatch.setattr(module, '_fsync_directory', interrupted)
    with pytest.raises(OSError, match='synthetic'):
        call(wid, principal=OWNER, retirement_id=NONCE)
    synced = []
    def observed(path):
        synced.append(Path(path))
        real_sync(path)
    monkeypatch.setattr(module, '_fsync_directory', observed)
    real_unlink = Path.unlink
    def unlinking(path, *args, **kwargs):
        if transition == 'promote' and path == marker:
            assert marker.parent in synced, 'promotion removed preparation before synchronizing permanent fence'
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', unlinking)
    call(wid, principal=OWNER, retirement_id=NONCE)
    assert marker.parent in synced, 'retry acknowledged a marker transition without resolving failed directory sync'
    if transition != 'clear':
        with pytest.raises(WorkspaceError, match='prepar|retiring'):
            store.write_resource(wid, 'resources/late.txt', 'must stay fenced')


def test_d272_preparation_fences_cached_and_reentrant_writers_without_erasing(tmp_path):
    store = WorkspaceStore(tmp_path / 'workspaces')
    wid = store.create('owner', principal=tuple(OWNER.values()))
    cached = WorkspaceStore(store.root)
    store.write_resource(wid, 'resources/original.txt', 'owned payload')
    folder = store._find(wid)
    prepare = getattr(store, '_prepare_retirement', None)
    assert callable(prepare), 'workspace has no reversible retirement preparation'
    with store.writer(wid):
        prepare(wid, principal=OWNER, retirement_id=NONCE)
        with pytest.raises(WorkspaceError, match='prepar'):
            store.write_resource(wid, 'resources/nested.txt', 'late nested payload')
    marker = store.root / '.platform' / 'workspace-ids' / wid / 'preparing.json'
    original = marker.read_bytes()
    assert json.loads(original) == {
        'schema': 1, 'workspace_id': wid, 'principal': OWNER, 'retirement_id': NONCE}
    prepare(wid, principal=OWNER, retirement_id=NONCE)
    assert marker.read_bytes() == original
    assert not marker.with_name('retiring.json').exists()
    assert (folder / 'resources/original.txt').read_text() == 'owned payload'
    assert (folder / '.writer.lock').exists()
    with pytest.raises(WorkspaceError, match='prepar'):
        cached.write_resource(wid, 'resources/late.txt', 'late cached payload')
    assert not (folder / 'resources/late.txt').exists()


def test_d272_recovery_clears_only_exact_preparation_and_never_permanent_retirement(tmp_path):
    store = WorkspaceStore(tmp_path / 'workspaces')
    wid = store.create('owner', principal=tuple(OWNER.values()))
    store._prepare_retirement(wid, principal=OWNER, retirement_id=NONCE)
    clear = getattr(store, '_clear_retirement_preparation', None)
    assert callable(clear), 'workspace has no exact resolved-preparation recovery'
    marker = store.root / '.platform/workspace-ids' / wid / 'preparing.json'
    original = marker.read_bytes()
    with pytest.raises(WorkspaceError, match='identity'):
        clear(wid, principal=OWNER, retirement_id='b' * 32)
    with pytest.raises(WorkspaceError, match='owner'):
        clear(wid, principal={**OWNER, 'subject_id': 'foreign'}, retirement_id=NONCE)
    assert marker.read_bytes() == original
    clear(wid, principal=OWNER, retirement_id=NONCE)
    clear(wid, principal=OWNER, retirement_id=NONCE)
    assert not marker.exists()
    store.write_resource(wid, 'resources/active.txt', 'recovered active workspace')
    store._prepare_retirement(wid, principal=OWNER, retirement_id=NONCE)
    store._begin_retirement(wid, principal=OWNER)
    permanent = marker.with_name('retiring.json').read_bytes()
    with pytest.raises(WorkspaceError, match='retiring'):
        clear(wid, principal=OWNER, retirement_id=NONCE)
    assert marker.read_bytes() == original
    assert marker.with_name('retiring.json').read_bytes() == permanent


def test_d272_promotion_requires_exact_nonce_and_never_reopens_payload_writers(tmp_path):
    store = WorkspaceStore(tmp_path / 'workspaces')
    wid = store.create('owner', principal=tuple(OWNER.values()))
    promote = getattr(store, '_promote_retirement_preparation', None)
    assert callable(promote), 'workspace has no exact committed-preparation promotion'
    store._prepare_retirement(wid, principal=OWNER, retirement_id=NONCE)
    marker = store.root / '.platform/workspace-ids' / wid / 'preparing.json'
    with pytest.raises(WorkspaceError, match='identity'):
        promote(wid, principal=OWNER, retirement_id='b' * 32)
    assert marker.exists() and not marker.with_name('retiring.json').exists()
    promote(wid, principal=OWNER, retirement_id=NONCE)
    assert not marker.exists() and marker.with_name('retiring.json').is_file()
    promote(wid, principal=OWNER, retirement_id=NONCE)
    with pytest.raises(WorkspaceError, match='retiring'):
        WorkspaceStore(store.root).write_resource(wid, 'resources/late.txt', 'late payload')
