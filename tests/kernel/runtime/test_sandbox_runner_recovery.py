"""04.53 collection failures retain original 04.51 operation and recovery."""
from datetime import datetime, timezone
import hashlib
import subprocess
import threading

import pytest

from agentogami.contracts import BlobRef, ExecFile, ExecLimits
from test_execution_journal import admitted_execution, journal_for, launch_request, recover_journal

pytestmark = [pytest.mark.postgres, pytest.mark.docker]
DIGEST = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'


@pytest.mark.parametrize('exit_before_drain', [False, True], ids=['normal', 'exit-before-reader-drain'])
def test_sandbox_recovery_promotes_original_packet_before_finish_and_removal(runtime_db, monkeypatch, tmp_path, exit_before_drain):
    from agentogami.adapters.sandbox_runner import DockerSandboxRunner
    case, run_id, held = admitted_execution(runtime_db, monkeypatch, now=datetime.now(timezone.utc))
    owned = []

    async def go(engine):
        journal = journal_for(engine, case, held)
        req = launch_request(case, held).model_copy(update={'image_digest': DIGEST,
            'argv': ('python', '-c', "print('original result'); open('offered.txt','w').write('scratch')"),
            'scratch_quota_bytes': 5 * 1024 * 1024})
        limits = ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=30.0, output_bytes=4096)
        async def authorize(request):
            return case.rig.principal()
        async def no_read(*args):
            raise AssertionError('recovery/empty manifest cannot read artifacts')
        async def failed_promotion(*args):
            raise PermissionError('test: current promotion authority unavailable')
        options = dict(approved_images={DIGEST: 'python@' + DIGEST}, authorize=authorize,
            read_blob=no_read, staging_root=tmp_path, manifest_limit_bytes=65536, sandbox_python='python')
        original = DockerSandboxRunner(**options, journal=journal, promote=failed_promotion)
        with pytest.raises(PermissionError, match='promotion authority unavailable'):
            await original.run(req, limits)
        observation = await journal.observe(req.op_id)
        owned.append(observation.container_name)
        assert observation.state == 'begun' and observation.result is None
        assert subprocess.run(['docker', 'inspect', observation.container_name], capture_output=True, timeout=10).returncode == 0
        recovered = await recover_journal(engine, case, run_id, held)
        promoted = []
        async def promote(principal, request, outputs, scratch):
            assert request == req and principal == case.rig.principal()
            assert scratch == {'offered.txt': b'scratch'}
            assert set(outputs.values()) == {b'original result\n', b''}
            promoted.append(True)
            return tuple(ExecFile(path=path, ref=BlobRef(name='d'*32,
                sha256=hashlib.sha256(data).hexdigest(), size=len(data))) for path, data in {**outputs, **scratch}.items())
        adapter = DockerSandboxRunner(**options, journal=recovered, promote=promote)
        resume_reader, reader_started = threading.Event(), threading.Event()
        stdout_reader, log_processes = [], []
        popen, join = subprocess.Popen, threading.Thread.join

        class PausedStdout:
            def __init__(self, pipe):
                self.pipe = pipe

            def read1(self, size):
                stdout_reader[:] = [threading.current_thread()]
                reader_started.set()
                assert resume_reader.wait(10), 'bounded recovery reader rendezvous expired'
                return self.pipe.read1(size)

            def close(self):
                self.pipe.close()

        class ExitedLogs:
            def __init__(self, proc):
                self.proc, self.stdout = proc, PausedStdout(proc.stdout)

            def __getattr__(self, name):
                return getattr(self.proc, name)

            def poll(self):
                assert reader_started.wait(5), 'stdout reader never reached its gate'
                # The real docker CLI has exited; its complete packet is still
                # in the OS pipe, not yet copied into the adapter's buffer.
                return self.proc.wait(timeout=5)

        def exited_transport(argv, *args, **kwargs):
            assert argv[1] not in {'run', 'start', 'exec'}, 'recovery must never launch or replay the command'
            proc = popen(argv, *args, **kwargs)
            if argv[1] == 'logs':
                log_processes.append(proc)
                return ExitedLogs(proc)
            return proc

        def release_on_join(reader, *args, **kwargs):
            if stdout_reader and reader is stdout_reader[0]:
                assert kwargs.get('timeout') == 10, 'reader drain must keep the existing bound'
                resume_reader.set()
            return join(reader, *args, **kwargs)

        if exit_before_drain:
            monkeypatch.setattr(subprocess, 'Popen', exited_transport)
            monkeypatch.setattr(threading.Thread, 'join', release_on_join)
        try:
            state, result = await adapter._recover(req.op_id)
        finally:
            resume_reader.set()
        if exit_before_drain:
            assert len(log_processes) == 1 and log_processes[0].returncode == 0
        assert promoted == [True], '04.53 recovery must decode and promote the original supervised packet'
        assert state == 'finished' and result.stdout_excerpt == 'original result\n'
        assert result.journal_ref == observation.journal_ref and result.op_id == req.op_id
        assert (await recovered.observe(req.op_id)).deadline == observation.deadline
        assert await recovered.result(req.op_id) == result
        from agentogami.hosts.task_artifacts import task_artifact_names
        retained = await task_artifact_names(recovered.units, case.rig.client_id)(['d'*32, 'e'*32])
        assert retained == {'d'*32}, 'journal-owned scratch offers must survive blob collection without retaining foreign names'
        assert subprocess.run(['docker', 'inspect', observation.container_name], capture_output=True, timeout=10).returncode != 0
    try:
        runtime_db.run(go)
    finally:
        for name in owned:
            subprocess.run(['docker', 'rm', '--force', name], capture_output=True, timeout=10)
