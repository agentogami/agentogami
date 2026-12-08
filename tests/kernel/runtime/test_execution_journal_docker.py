"""04.51 real pinned Docker recovery; mandatory docker guard, no pulls."""
import asyncio
from datetime import datetime, timezone
import subprocess
import threading
from types import SimpleNamespace

import httpx
import pytest

from agentogami.adapters.execution import DockerExecutionBackend, docker_argv, _process_env, _remove_container
from agentogami.contracts import ExecLimits
from test_execution_journal import admitted_execution, container_name, journal_for, launch_request, recover_journal

pytestmark = [pytest.mark.postgres, pytest.mark.docker]
DIGEST = "sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e"
IMAGE = "python@" + DIGEST


@pytest.mark.parametrize("running", [True, False], ids=["original-deadline", "exit-before-finish"])
def test_execution_journal_real_reattach_preserves_original_deadline(runtime_db, monkeypatch, tmp_path, running):
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    case, run_id, held = admitted_execution(runtime_db, monkeypatch, now=now)
    name = container_name()

    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held).model_copy(update={"image_digest": DIGEST,
            "argv": ("python", "-u", "-c", "import time; print('started', flush=True); time.sleep(60)" if running else "import sys; sys.stdout.buffer.write(b'finished before crash\\x00')")})
        limits = ExecLimits(cpus=1, memory_bytes=64*1024*1024, max_processes=24, wall_time_s=8, output_bytes=4096)
        ref = await journal.begin(case.rig.principal(), req, limits, name, network_mode="none")
        original = await journal.observe(req.op_id)
        argv = docker_argv(req, limits, image=IMAGE, manifest=tmp_path, name=name)
        argv.insert(2, "--detach")
        done = await asyncio.to_thread(subprocess.run, argv, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, env=_process_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert done.returncode == 0, done.stderr
        if not running:
            waited = await asyncio.to_thread(subprocess.run, ["docker", "wait", name],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, env=_process_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            assert waited.returncode == 0
        async with httpx.AsyncClient(transport=case.rig.census) as client:
            runtime = await case.rig.wired(engine, client, execution=case.binding, authority=case.authority)
            case.rig.clock.advance(61)
            await runtime.recover(run_id)
            async with journal.units(journal.scope) as uow:
                generation = (await uow.runs.get(run_id)).generation
            # Real wall clock now drives the original durable deadline, while
            # runtime's fake lease clock above only triggers worker recovery.
            recovering = journal_for(engine, case, held, generation=generation,
                clock=lambda: datetime.now(timezone.utc), recovery_fence=runtime._fence_recovered)
            async def forbidden(*args):
                raise AssertionError("reattach cannot launch or read artifacts")
            adapter = DockerExecutionBackend(approved_images={DIGEST: IMAGE}, authorize=forbidden,
                read_blob=forbidden, journal=recovering, staging_root=tmp_path, manifest_limit_bytes=4096)
            state, result = await adapter._recover(req.op_id)
            assert result is not None, "04.51 must reattach the existing container and durably collect its result"
            assert result.op_id == req.op_id and result.journal_ref == ref
            assert result.timed_out is running
            if not running:
                assert result.exit_code == 0 and result.stdout_excerpt == "finished before crash"
            assert (await recovering.observe(req.op_id)).deadline == original.deadline
            assert await adapter.result(req.op_id) == result
            assert datetime.now(timezone.utc) < original.deadline + timedelta(seconds=12)
    try:
        runtime_db.run(go)
    finally:
        _remove_container("docker", name)


@pytest.mark.parametrize("boundary", ["async-cancel", "deadline"])
def test_execution_journal_pre_attach_exit_stops_verified_container(runtime_db, monkeypatch, tmp_path, boundary):
    from agentogami.adapters import execution

    case, run_id, held = admitted_execution(runtime_db, monkeypatch, now=datetime.now(timezone.utc))
    name = container_name()
    owned = []

    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held).model_copy(update={"image_digest": DIGEST,
            "argv": ("python", "-u", "-c", "import time; print('owned', flush=True); time.sleep(60)")})
        limits = ExecLimits(cpus=1, memory_bytes=64*1024*1024, max_processes=24, wall_time_s=30, output_bytes=4096)
        await journal.begin(case.rig.principal(), req, limits, name, network_mode="none")
        original = await journal.observe(req.op_id)
        argv = docker_argv(req, limits, image=IMAGE, manifest=tmp_path, name=name)
        argv.insert(2, "--detach")
        done = await asyncio.to_thread(subprocess.run, argv, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, env=_process_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert done.returncode == 0, done.stderr
        container_id = done.stdout.decode().strip()
        assert len(container_id) == 64
        owned.append(container_id)
        recovering = await recover_journal(engine, case, run_id, held)
        assert datetime.now(timezone.utc) < original.deadline, "test must reach a live original deadline"

        async def forbidden(*args):
            raise AssertionError("recovery cannot launch or read artifacts")

        adapter = DockerExecutionBackend(approved_images={DIGEST: IMAGE}, authorize=forbidden,
            read_blob=forbidden, journal=recovering, staging_root=tmp_path, manifest_limit_bytes=4096)
        inspect_ready = asyncio.Event()
        release_inspect = threading.Event()
        calls = []
        loop = asyncio.get_running_loop()
        real_run = subprocess.run

        def transport(command, **kwargs):
            calls.append(command)
            completed = real_run(command, **kwargs)
            if command[1:5] == ["inspect", "--type", "container", name]:
                assert b'"running":true' in completed.stdout
                loop.call_soon_threadsafe(inspect_ready.set)
                assert release_inspect.wait(10), "test did not release verified inspection"
            return completed

        with monkeypatch.context() as patch:
            patch.setattr(execution.subprocess, "run", transport)
            if boundary == "deadline":
                # Only the adapter's clock advances: first deadline construction,
                # then the pre-attach check. The real container remains running.
                ticks = iter((100.0, 1000.0))
                patch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
                release_inspect.set()
            task = asyncio.create_task(adapter._recover(req.op_id))
            try:
                await asyncio.wait_for(inspect_ready.wait(), 10)
                if boundary == "async-cancel":
                    task.cancel()
                    # The cancellation handler retains the worker and sets stop
                    # before the verified inspection returns to its caller.
                    loop.call_soon(release_inspect.set)
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert await task == ("unknown", None)
            finally:
                release_inspect.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        state = await asyncio.to_thread(real_run, ["docker", "inspect", "--format",
            "{{.State.Running}} {{.State.ExitCode}}", container_id], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=10, env=_process_env())
        assert state.returncode == 0, state.stderr  # evidence must be retained
        assert state.stdout.strip() == b"false 137", "pre-attach exit abandoned the verified running container"
        assert [command[2] for command in calls if command[1] == "kill"] == [container_id]
        assert [command[2] for command in calls if command[1] == "wait"] == [container_id]
        assert not any(command[1] in {"logs", "run", "rm"} for command in calls)
        assert (await recovering.observe(req.op_id)).state == "begun"
        assert (await recovering.observe(req.op_id)).deadline == original.deadline
        assert await adapter.result(req.op_id) is None

    try:
        runtime_db.run(go)
    finally:
        for container_id in owned:
            _remove_container("docker", container_id)
