"""04.50 host filesystem work stays off the event loop before container launch."""
import asyncio
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

import pytest

from agentogami.adapters.execution import ExecutionNotStarted
from agentogami.contracts import BlobRef, ExecFile
from agentogami.testing.db import run_async
from test_execution_docker import PRINCIPAL, REAL_DIGEST, REAL_IMAGE, backend, limits, request


class StagingComplete(PermissionError):
    pass


@pytest.fixture
def metadata_transport(monkeypatch):
    """Docker CLI metadata transport only; any attempted launch fails this test."""
    import json

    def metadata(argv, **kwargs):
        if argv[1:2] == ["info"]:
            result = dict(os="linux", memory=True, swap=True, cpu_quota=True, cpu_period=True, pids=True)
        elif argv[1:3] == ["image", "inspect"]:
            result = dict(os="linux", volumes=None, digests=[REAL_IMAGE])
        else:
            raise AssertionError("staging must finish before any other Docker command")
        return subprocess.CompletedProcess(argv, 0, json.dumps(result).encode(), b"")

    monkeypatch.setattr(subprocess, "run", metadata)


def staged_file():
    data = b"manifest bytes"
    return ExecFile(path="first/second/proof.txt", ref=BlobRef(name="d" * 32,
        sha256=hashlib.sha256(data).hexdigest(), size=len(data)))


def test_supervisor_preparation_precedes_final_execution_validation(tmp_path, monkeypatch, metadata_transport):
    """F1 contract ordering only; synthetic worker never starts a process."""
    from agentogami.adapters import execution
    order = []

    async def authorize(req):
        order.append('validate')
        return PRINCIPAL

    class Capture:
        def command(self, argv):
            order.append('prepare')
            return argv

        async def collect(self, worker, stop):
            return await worker

    def launch(*args, **kwargs):
        order.append('launch')
        raise StagingComplete('synthetic contract worker completed')

    adapter, journal, _ = backend(tmp_path, authorize=authorize)
    monkeypatch.setattr(adapter, '_capture', lambda *args: Capture())
    monkeypatch.setattr(execution, '_execute', launch)
    with pytest.raises(StagingComplete, match='synthetic contract'):
        run_async(adapter.run(request(image_digest=REAL_DIGEST), limits()))
    assert order[-3:] == ['prepare', 'validate', 'launch'], order
    assert [event[0] for event in journal.events] == ['begun']
    assert list(tmp_path.iterdir()) == []


def test_execution_staging_creation_and_recursive_cleanup_leave_event_loop(tmp_path, monkeypatch, metadata_transport):
    owner = threading.current_thread()
    observed = []
    original_create, original_mkdir, original_remove = tempfile.mkdtemp, Path.mkdir, shutil.rmtree

    def create(*args, **kwargs):
        observed.append(("temporary directory", threading.current_thread() is owner))
        return original_create(*args, **kwargs)

    def mkdir(path, *args, **kwargs):
        observed.append(("manifest directory", threading.current_thread() is owner))
        return original_mkdir(path, *args, **kwargs)

    def remove(path, *args, **kwargs):
        observed.append(("recursive cleanup", threading.current_thread() is owner))
        return original_remove(path, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", create)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(shutil, "rmtree", remove)
    calls = 0

    async def authorize(req):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise StagingComplete("test-only refusal before launch")
        return PRINCIPAL

    adapter, journal, _ = backend(tmp_path, authorize=authorize)
    with pytest.raises(ExecutionNotStarted) as refused:  # a refusal before the launch intent (H2-03)
        run_async(adapter.run(request(image_digest=REAL_DIGEST, files=[staged_file()]), limits()))
    assert type(refused.value.__cause__) is StagingComplete
    assert {name for name, _ in observed} == {"temporary directory", "manifest directory", "recursive cleanup"}
    assert not any(on_loop for _, on_loop in observed), f" staging filesystem work ran on event loop: {observed}"
    assert list(tmp_path.iterdir()) == [] and journal.events == []


@pytest.mark.parametrize("phase", ["create", "write", "cleanup"])
def test_execution_staging_cancellation_retains_each_filesystem_worker(tmp_path, monkeypatch, metadata_transport, phase):
    owner = threading.current_thread()
    release = threading.Event()
    original_create, original_write, original_remove = tempfile.mkdtemp, Path.write_bytes, shutil.rmtree
    completed = []

    async def scenario():
        loop = asyncio.get_running_loop()
        reached = asyncio.Event()

        def hold():
            assert threading.current_thread() is not owner, "filesystem cancellation gate ran on event loop"
            loop.call_soon_threadsafe(reached.set)
            assert release.wait(5), "test did not release owned filesystem worker"

        def create(*args, **kwargs):
            path = original_create(*args, **kwargs)
            if phase == "create":
                hold()
            return path

        def write(path, data):
            if phase == "write":
                hold()
            return original_write(path, data)

        def remove(path, *args, **kwargs):
            if phase == "cleanup":
                hold()
            result = original_remove(path, *args, **kwargs)
            completed.append("removed")
            return result

        monkeypatch.setattr(tempfile, "mkdtemp", create)
        monkeypatch.setattr(Path, "write_bytes", write)
        monkeypatch.setattr(shutil, "rmtree", remove)
        calls = 0

        async def authorize(req):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise StagingComplete("test-only refusal before launch")
            return PRINCIPAL

        adapter, journal, _ = backend(tmp_path, authorize=authorize)
        task = asyncio.create_task(adapter.run(request(image_digest=REAL_DIGEST, files=[staged_file()]), limits()))
        try:
            await asyncio.wait_for(reached.wait(), 5)
            for _ in range(2):
                task.cancel()
                turn = asyncio.Event()
                loop.call_soon(turn.set)
                await turn.wait()
                assert not task.done(), "cancellation abandoned the in-flight filesystem worker"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        finally:
            release.set()
            if not task.done():
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert journal.events == []

    run_async(scenario())
    assert completed == ["removed"] and list(tmp_path.iterdir()) == []


def test_execution_manifest_traversal_permissions_survive_restrictive_umask(tmp_path, monkeypatch, metadata_transport):
    chmods = []
    original = Path.chmod

    def chmod(path, mode, *args, **kwargs):
        chmods.append((path.name, mode))
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "chmod", chmod)
    calls = 0

    async def authorize(req):
        nonlocal calls
        calls += 1
        if calls > 1:
            [manifest] = tmp_path.glob("agentogami-exec-*/manifest")
            assert (manifest / "first/second/proof.txt").read_bytes() == b"manifest bytes"
            if os.name == "posix":
                for directory in (manifest, manifest / "first", manifest / "first/second"):
                    assert directory.stat().st_mode & 0o777 == 0o755
            raise StagingComplete("test-only refusal after permissions inspection")
        return PRINCIPAL

    adapter, journal, _ = backend(tmp_path, authorize=authorize)
    previous = os.umask(0o077)
    try:
        with pytest.raises(ExecutionNotStarted) as refused:  # a refusal before the launch intent (H2-03)
            run_async(adapter.run(request(image_digest=REAL_DIGEST, files=[staged_file()]), limits()))
    finally:
        os.umask(previous)
    assert type(refused.value.__cause__) is StagingComplete
    assert {("manifest", 0o755), ("first", 0o755), ("second", 0o755)} <= set(chmods), "manifest directories need explicit traversal modes after creation"
    assert journal.events == [] and list(tmp_path.iterdir()) == []
