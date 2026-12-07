"""D263 filesystem lifecycle fence; synthetic, private temporary roots only.

The marker is outside the payload tree, in the permanent workspace-ID claim.
These tests do not implement or claim a complete workspace-erasure endpoint.
"""

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore


def test_d263_retiring_marker_excludes_cached_feedback_writer(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    workspace_id = store.create("owner", principal=("client", "tenant", "subject"))
    cached = WorkspaceStore(store.root)
    store.record_feedback(workspace_id, rating="up", comment="kept before retirement")
    before = store.feedback(workspace_id)
    marker = store.root / ".platform" / "workspace-ids" / workspace_id / "retiring.json"
    marker.write_text(json.dumps({"schema": 1, "workspace_id": workspace_id,
        "principal": {"client_id": "client", "tenant_id": "tenant", "subject_id": "subject"}}),
        encoding="utf-8")

    with pytest.raises(WorkspaceError, match="retiring"):
        cached.record_feedback(workspace_id, rating="down", comment="must never publish")

    assert store.feedback(workspace_id) == before


def test_d263_retirement_requires_exact_current_binding_and_keeps_payload(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    workspace_id = store.create("owner", principal=("client", "tenant", "subject"))
    store.write_resource(workspace_id, "resources/source.txt", "owned payload")
    principal = {"client_id": "client", "tenant_id": "tenant", "subject_id": "subject"}
    begin = getattr(store, "_begin_retirement", None)
    assert callable(begin), "workspace custodian has no durable retirement transition"
    marker = store.root / ".platform" / "workspace-ids" / workspace_id / "retiring.json"

    for coordinate in principal:
        with pytest.raises(WorkspaceError, match="owner"):
            begin(workspace_id, principal={**principal, coordinate: "foreign"})
        assert not marker.exists()
    begin(workspace_id, principal=principal)
    first = marker.read_bytes()
    begin(workspace_id, principal=principal)
    assert marker.read_bytes() == first
    assert json.loads(first) == {"schema": 1, "workspace_id": workspace_id, "principal": principal}
    assert store.read_file(workspace_id, "resources/source.txt") == "owned payload"
    assert store.status(workspace_id)["principal"] == principal
    with pytest.raises(WorkspaceError, match="retiring"):
        WorkspaceStore(store.root).write_resource(workspace_id, "resources/source.txt", "resurrection")


def test_d263_untrusted_reservation_refuses_without_payload_publication(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    workspace_id = store.create("owner", principal=("client", "tenant", "subject"))
    reservation = store.root / ".platform" / "workspace-ids" / workspace_id
    reservation.rmdir()  # this test owns the empty synthetic reservation
    reservation.write_text("not a directory", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="retirement"):
        store.write_resource(workspace_id, "resources/source.txt", "must never publish")
    assert not (store._find(workspace_id) / "resources" / "source.txt").exists()


def test_d263_symlinked_retirement_claim_cannot_redirect_marker(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    workspace_id = store.create("owner", principal=("client", "tenant", "subject"))
    reservation = store.root / ".platform" / "workspace-ids" / workspace_id
    reservation.rmdir()
    other = tmp_path / "unrelated"
    other.mkdir()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(other), str(reservation))
    else:
        reservation.symlink_to(other, target_is_directory=True)
    with pytest.raises(WorkspaceError, match="retirement"):
        store._begin_retirement(workspace_id, principal={
            "client_id": "client", "tenant_id": "tenant", "subject_id": "subject"})
    assert list(other.iterdir()) == []


def _ready(process):
    lines = queue.Queue()
    threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
    assert lines.get(timeout=10).strip() == "ready"


def _child(store, workspace_id, body):
    root = Path(__file__).resolve().parents[1]
    code = "\n".join([
        "import os, sys", "from pathlib import Path", "import agentogami",
        f"assert Path(agentogami.__file__).resolve().is_relative_to(Path({str(root)!r}))",
        "from brain.ext.workspace import WorkspaceStore, WorkspaceError",
        f"store = WorkspaceStore(Path({str(store.root)!r}))", f"wid = {workspace_id!r}", body])
    return subprocess.Popen([sys.executable, "-B", "-u", "-c", code], cwd=root,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_d263_retirement_wins_before_queued_process_publishes(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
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
    assert 'retiring' in str(exc)
    print('refused', flush=True)
else:
    raise AssertionError('queued process published after retirement')
"""
    process = None
    try:
        with store.writer(wid):
            process = _child(store, wid, body)
            _ready(process)  # real independent process opened the existing lock inode
            store._begin_retirement(wid, principal={
                "client_id": "client", "tenant_id": "tenant", "subject_id": "subject"})
            with pytest.raises(WorkspaceError, match="retiring"):
                store.write_resource(wid, "resources/reentrant.txt", "must never publish")
        output, errors = process.communicate(timeout=10)
        assert process.returncode == 0, errors
        assert output.strip() == "refused"
        assert not (store._find(wid) / "resources").exists()
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate(timeout=5)


def test_d263_existing_process_writer_finishes_before_retirement(tmp_path, monkeypatch):
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
    body = """
with store.writer(wid):
    print('ready', flush=True)
    assert sys.stdin.readline().strip() == 'publish'
    store.write_resource(wid, 'resources/earlier.txt', 'published before retirement')
"""
    process = _child(store, wid, body)
    attempted = threading.Event()
    original = os.open
    def opening(path, *args, **kwargs):
        fd = original(path, *args, **kwargs)
        if Path(path).name == ".writer.lock":
            attempted.set()
        return fd
    try:
        _ready(process)
        monkeypatch.setattr(os, "open", opening)
        with ThreadPoolExecutor(max_workers=1) as threads:
            pending = threads.submit(store._begin_retirement, wid, principal={
                "client_id": "client", "tenant_id": "tenant", "subject_id": "subject"})
            assert attempted.wait(timeout=5)
            marker = store.root / ".platform" / "workspace-ids" / wid / "retiring.json"
            assert not marker.exists()
            process.stdin.write("publish\n")
            process.stdin.flush()
            pending.result(timeout=5)
        output, errors = process.communicate(timeout=10)
        assert process.returncode == 0, errors
        assert marker.exists()
        assert store.read_file(wid, "resources/earlier.txt") == "published before retirement"
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)


@pytest.mark.parametrize("after_replace", [False, True])
def test_d263_interrupted_marker_publication_has_one_restart_outcome(tmp_path, monkeypatch, after_replace):
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
    store.write_resource(wid, "resources/source.txt", "retained content")
    principal = {"client_id": "client", "tenant_id": "tenant", "subject_id": "subject"}
    original = os.replace
    def interrupted(source, destination):
        if Path(destination).name == "retiring.json":
            if after_replace:
                original(source, destination)
            raise KeyboardInterrupt("synthetic interruption at marker replacement")
        return original(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupted)
        with pytest.raises(KeyboardInterrupt):
            store._begin_retirement(wid, principal=principal)
    restarted = WorkspaceStore(store.root)
    if after_replace:
        with pytest.raises(WorkspaceError, match="retiring"):
            restarted.write_resource(wid, "resources/late.txt", "must never publish")
    else:
        restarted.write_resource(wid, "resources/earlier.txt", "still active")
    restarted._begin_retirement(wid, principal=principal)
    assert restarted.read_file(wid, "resources/source.txt") == "retained content"
    with pytest.raises(WorkspaceError, match="retiring"):
        restarted.write_resource(wid, "resources/final.txt", "must never publish")


def test_d263_corrupt_marker_cannot_reopen_or_replace_retirement(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
    marker = store.root / ".platform" / "workspace-ids" / wid / "retiring.json"
    marker.write_bytes(b"{unfinished")
    with pytest.raises(WorkspaceError, match="retirement"):
        store._begin_retirement(wid, principal={
            "client_id": "client", "tenant_id": "tenant", "subject_id": "subject"})
    assert marker.read_bytes() == b"{unfinished"
    with pytest.raises(WorkspaceError, match="retiring"):
        store.write_resource(wid, "resources/late.txt", "must never publish")


def test_d263_id_claim_survives_payload_absence_without_blocking_other_workspace(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import brain.ext.workspace as module

    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
    other = store.create("other", principal=("other-client", "other-tenant", "other-subject"))
    store._begin_retirement(wid, principal={
        "client_id": "client", "tenant_id": "tenant", "subject_id": "subject"})
    source, destination = store._find(wid), tmp_path / "retained-payload-fixture"
    assert source.resolve().is_relative_to(tmp_path.resolve())
    assert destination.resolve().is_relative_to(tmp_path.resolve())
    source.rename(destination)  # simulate absent payload; preserve its bytes for this fixture
    original = module.uuid.uuid4
    first = [SimpleNamespace(hex=wid[3:] + "0" * 20)]
    def collision():
        return first.pop() if first else original()
    monkeypatch.setattr(module.uuid, "uuid4", collision)
    successor = WorkspaceStore(store.root).create("new-owner", principal=("new", "tenant", "subject"))
    assert successor != wid
    assert (store.root / ".platform" / "workspace-ids" / wid / "retiring.json").is_file()
    store.write_resource(other, "resources/okay.txt", "unrelated owner remains usable")
    assert store.read_file(other, "resources/okay.txt") == "unrelated owner remains usable"


def test_d263_marker_is_fsynced_before_atomic_publication(tmp_path, monkeypatch):
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
    fsynced = []
    original_sync, original_replace = os.fsync, os.replace
    def synced(fd):
        fsynced.append(fd)
        return original_sync(fd)
    def replaced(source, destination):
        if Path(destination).name == "retiring.json":
            assert fsynced, "retirement published before its bytes were fsynced"
        return original_replace(source, destination)
    monkeypatch.setattr(os, "fsync", synced)
    monkeypatch.setattr(os, "replace", replaced)
    store._begin_retirement(wid, principal={
        "client_id": "client", "tenant_id": "tenant", "subject_id": "subject"})


def test_d263_retirement_rechecks_owner_after_waiting_for_existing_writer(tmp_path, monkeypatch):
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
    waiting_store = WorkspaceStore(store.root)
    attempted = threading.Event()
    original = os.open
    def opening(path, *args, **kwargs):
        fd = original(path, *args, **kwargs)
        if Path(path).name == ".writer.lock":
            attempted.set()
        return fd
    with ThreadPoolExecutor(max_workers=1) as threads:
        with store.writer(wid):
            monkeypatch.setattr(os, "open", opening)
            pending = threads.submit(waiting_store._begin_retirement, wid, principal={
                "client_id": "client", "tenant_id": "tenant", "subject_id": "subject"})
            assert attempted.wait(timeout=5)
            status = store.status(wid)
            status["principal"]["subject_id"] = "replacement-owner"
            store._write_status(wid, status)  # exact synthetic authority loss under its real writer
        with pytest.raises(WorkspaceError, match="owner"):
            pending.result(timeout=5)
    marker = store.root / ".platform" / "workspace-ids" / wid / "retiring.json"
    assert not marker.exists()
    store.write_resource(wid, "resources/active.txt", "busy or foreign refusal must leave it usable")


@pytest.mark.parametrize("failure", ["none", "unsupported", "interrupt"])
def test_f263_legacy_claim_parent_sync_precedes_marker_and_retry(tmp_path, monkeypatch, failure):
    import brain.ext.workspace as module
    store = WorkspaceStore(tmp_path / "workspaces")
    wid = store.create("owner", principal=("client", "tenant", "subject"))
    store.write_resource(wid, "resources/source.txt", "retained payload")
    reservation = store.root / ".platform" / "workspace-ids" / wid
    reservation.rmdir()  # Only this empty synthetic claim; emulate a legacy workspace.
    parent, marker = reservation.parent, reservation / "retiring.json"
    principal = {"client_id":"client", "tenant_id":"tenant", "subject_id":"subject"}
    calls, refused = [], []
    original_sync, original_open, original_replace = module._fsync_directory, os.open, os.replace
    interrupt = [failure == "interrupt"]

    def opening(path, *args, **kwargs):
        if Path(path) == parent and failure == "unsupported":
            refused.append("parent directory open unsupported")
            raise OSError("synthetic unsupported directory fsync")
        return original_open(path, *args, **kwargs)

    def synced(path):
        if Path(path) == parent:
            assert reservation.is_dir(), "sync must follow actual permanent claim creation"
            assert not marker.exists(), "parent sync must precede marker publication"
            calls.append("claim-parent-enter")
            if interrupt[0]:
                interrupt[0] = False
                raise KeyboardInterrupt("synthetic interruption during parent sync")
            original_sync(path)  # Actual helper, including its documented best-effort fallback.
            calls.append("claim-parent-return")
        else:
            original_sync(path)
            if Path(path) == reservation:
                calls.append("marker-directory-return")

    def replacing(source, destination):
        if Path(destination) == marker:
            assert calls and calls[-1] == "claim-parent-return", "legacy claim parent was not synced before marker publication"
            calls.append("marker-replace")
        return original_replace(source, destination)

    monkeypatch.setattr(module, "_fsync_directory", synced)
    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "replace", replacing)
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt, match="parent sync"):
            store._begin_retirement(wid, principal=principal)
        assert reservation.is_dir() and not marker.exists()
        assert calls == ["claim-parent-enter"]
        # The interrupted backfill's permanent claim stays reserved; retry must
        # sync its parent again even though mkdir now finds an existing directory.
        with store.writer(wid):
            pass
    store._begin_retirement(wid, principal=principal)
    assert calls[-4:] == ["claim-parent-enter", "claim-parent-return", "marker-replace", "marker-directory-return"]
    assert bool(refused) is (failure == "unsupported")
    assert store.read_file(wid, "resources/source.txt") == "retained payload"
    with pytest.raises(WorkspaceError, match="retiring"):
        WorkspaceStore(store.root).write_resource(wid, "resources/late.txt", "must never publish")
