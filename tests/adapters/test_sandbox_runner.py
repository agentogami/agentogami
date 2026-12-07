"""04.53 real isolated runner, using the existing cached pinned image only."""
import hashlib
import asyncio
import subprocess
import time

import pytest

from agentogami.contracts import BlobRef, ExecFile, Scope
from agentogami.testing.db import run_async
from test_execution_docker import PRINCIPAL, REAL_DIGEST, REAL_IMAGE, TestJournal, limits, request


@pytest.fixture(autouse=True)
def sandbox_test_owned_container_cleanup(monkeypatch):
    names = []
    original = TestJournal.begin
    async def record(journal, *args, **kwargs):
        result = await original(journal, *args, **kwargs)
        names.append(journal.container_name)
        return result
    monkeypatch.setattr(TestJournal, 'begin', record)
    yield
    for name in names:
        subprocess.run(['docker', 'rm', '--force', name], capture_output=True, timeout=10)


def runner(tmp_path, data=b'', *, journal=None, promote=None, **options):
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.adapters.sandbox_runner import DockerSandboxRunner
    journal = TestJournal() if journal is None else journal
    async def referenced(names):
        return set(names)
    artifacts = FilesystemArtifactStore(tmp_path / 'blobs', client_id=PRINCIPAL.client_id, referenced=referenced)
    async def authorize(req):
        return PRINCIPAL
    async def read(principal, file):
        assert principal == PRINCIPAL
        return data
    async def save(principal, req, outputs, scratch):
        assert principal == PRINCIPAL
        # Real process must remain alive throughout collection/promotion.
        state = subprocess.run(['docker', 'inspect', '--format', '{{.State.Running}}',
            journal.container_name], capture_output=True, timeout=10)
        assert state.returncode == 0 and state.stdout.strip() == b'true'
        result = []
        for path, content in {**outputs, **scratch}.items():
            result.append(ExecFile(path=path, ref=await artifacts.put(
                Scope(client_id=principal.client_id, tenant_id=principal.tenant_id), content, 'application/octet-stream')))
        return tuple(result)
    staging = tmp_path / 'staging'
    staging.mkdir()
    adapter = DockerSandboxRunner(approved_images={REAL_DIGEST: REAL_IMAGE}, authorize=authorize,
        read_blob=read, journal=journal, staging_root=staging, manifest_limit_bytes=65536,
        promote=save if promote is None else promote, sandbox_python='python', **options)
    return adapter, journal, artifacts


@pytest.mark.docker
def test_sandbox_loss_rebuilds_from_files(tmp_path):
    data = b"durable revision one"
    file = ExecFile(path="input.txt", ref=BlobRef(name="a" * 32,
        sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
    adapter, journal, artifacts = runner(tmp_path, data=data)
    first = run_async(adapter.run(request(op_id="first", image_digest=REAL_DIGEST, files=(file,),
        argv=("python", "-c", "from pathlib import Path; print(Path('input.txt').read_text()); Path('answer.txt').write_text('offered, not authority')")), limits()))
    assert first.scratch_files, "04.53 must offer scratch files before destroying the disposable sandbox"
    [answer] = [file for file in first.scratch_files if file.path == 'answer.txt']
    assert run_async(artifacts.open(answer.ref)) == b'offered, not authority'
    destroyed = subprocess.run(["docker", "inspect", journal.container_name], capture_output=True, timeout=10)
    assert destroyed.returncode != 0, "the first actual sandbox must be destroyed between calls"
    second = run_async(adapter.run(request(op_id="second", image_digest=REAL_DIGEST, files=(file,),
        argv=("python", "-c", "from pathlib import Path; print(Path('input.txt').read_text()); assert not Path('answer.txt').exists()")), limits()))
    assert second.exit_code == 0 and second.stdout_excerpt == "durable revision one\n"
    assert first.journal_ref != second.journal_ref


@pytest.mark.docker
def test_sandbox_timeout_kills_process_tree(tmp_path):
    class ObservedJournal(TestJournal):
        async def finish(self, principal, result):
            state = subprocess.run(['docker', 'inspect', '--format', '{{.State.Running}}',
                self.container_name], capture_output=True, timeout=10)
            assert state.returncode == 0 and state.stdout.strip() == b'false'
            top = subprocess.run(['docker', 'top', self.container_name], capture_output=True, timeout=10)
            assert top.returncode != 0, 'no process, including detached grandchildren, may survive the call'
            await super().finish(principal, result)
    adapter, journal, artifacts = runner(tmp_path, journal=ObservedJournal())
    command = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-u','-c',\"import os,time; os.setsid(); print('child-ready',flush=True); time.sleep(60)\"]); time.sleep(60)"
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, argv=('python', '-u', '-c', command)),
        limits(wall_time_s=2.0)))
    assert result.timed_out and result.exit_code != 0
    assert 'child-ready' in result.stdout_excerpt
    assert result == journal.finished[result.op_id]
    assert subprocess.run(['docker', 'inspect', journal.container_name], capture_output=True, timeout=10).returncode != 0


@pytest.mark.docker
def test_sandbox_megabyte_output_is_complete_and_only_excerpt_is_capped(tmp_path):
    adapter, journal, artifacts = runner(tmp_path)
    command = "import sys; sys.stdout.buffer.write(b'BEGIN'+b'x'*1000000+b'END'); sys.stderr.buffer.write(b'error-tail')"
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, argv=('python', '-c', command)), limits()))
    assert result.exit_code == 0 and result.truncated and not result.timed_out
    assert len(result.stdout_excerpt.encode()) + len(result.stderr_excerpt.encode()) <= 4096
    files = {file.path.rsplit('/', 1)[-1]: file for file in result.scratch_files}
    assert run_async(artifacts.open(files['stdout.txt'].ref)) == b'BEGIN' + b'x' * 1000000 + b'END', 'the complete output must survive the sandbox'
    assert run_async(artifacts.open(files['stderr.txt'].ref)) == b'error-tail'


@pytest.mark.docker
def test_sandbox_promotion_stays_on_original_redeemed_task(tmp_path):
    async def scenario():
        original = asyncio.current_task()
        async def promote(principal, req, outputs, scratch):
            assert asyncio.current_task() is original, 'promotion lost the original redeemed task authority'
            return tuple(ExecFile(path=path, ref=BlobRef(name='b' * 32,
                sha256=hashlib.sha256(data).hexdigest(), size=len(data))) for path, data in {**outputs, **scratch}.items())
        adapter, journal, _ = runner(tmp_path, promote=promote)
        return await adapter.run(request(image_digest=REAL_DIGEST), limits())
    result = run_async(scenario())
    assert result.exit_code == 0


@pytest.mark.docker
def test_sandbox_async_cancel_reaps_children_without_waiting_for_wall_deadline(tmp_path):
    adapter, journal, _ = runner(tmp_path)
    async def scenario():
        task = asyncio.create_task(adapter.run(request(image_digest=REAL_DIGEST, argv=('python', '-c',
            "import time; open('ready','w').write('yes'); time.sleep(60)")), limits(wall_time_s=20.0)))
        def wait_ready():
            end = time.monotonic() + 10
            while time.monotonic() < end:
                name = getattr(journal, 'container_name', None)
                if name:
                    probe = subprocess.run(['docker', 'exec', name, 'test', '-f', '/scratch/work/ready'], capture_output=True, timeout=10)
                    if probe.returncode == 0: return
                time.sleep(0.05)
            raise AssertionError('sandbox command never reached its ready marker')
        await asyncio.to_thread(wait_ready)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 10, 'cancellation waited for the original wall deadline'
        state = subprocess.run(['docker', 'inspect', '--format', '{{.State.Running}}', journal.container_name], capture_output=True, timeout=10)
        assert state.returncode == 0 and state.stdout.strip() == b'false'
        assert journal.finished == {}, 'cancelled execution must keep its unresolved durable intent'
    try:
        run_async(scenario())
    finally:
        if hasattr(journal, 'container_name'):
            subprocess.run(['docker', 'rm', '--force', journal.container_name], capture_output=True, timeout=10)


@pytest.mark.docker
def test_a_program_that_is_not_in_the_image_is_the_commands_exit_127_not_an_unknown_operation(tmp_path):
    """P1-01: the supervisor used to die on it, so the operation was recorded unknown and the run stopped."""
    adapter, journal, _ = runner(tmp_path)
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, argv=('definitely-not-installed', '--version')), limits()))
    assert result.exit_code == 127 and not result.timed_out
    assert 'definitely-not-installed' in result.stderr_excerpt
    assert journal.finished[result.op_id] == result


@pytest.mark.docker
def test_files_the_sandbox_cannot_offer_are_named_and_the_run_still_has_a_result(tmp_path):
    """P1-01: a venv-style symlink, a hard link or a FIFO in the scratch folder cost only those files."""
    code = ("import os\nopen('keep.txt', 'w').write('kept')\nos.symlink('/etc/passwd', 'stolen.txt')\n"
            "open('t.txt', 'w').write('x'); os.link('t.txt', 'hard.txt')\nos.mkfifo('pipe')\n")
    adapter, journal, artifacts = runner(tmp_path)
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, argv=('python', '-c', code)), limits()))
    assert result.exit_code == 0 and journal.finished[result.op_id] == result
    assert sorted(file.path for file in result.scratch_files if not file.path.startswith('.execution/')) == ['keep.txt']
    for name, why in (('stolen.txt', 'symlink'), ('hard.txt', 'hard link'), ('pipe', 'not a regular file')):
        assert f'{name} ({why})' in result.stderr_excerpt
    assert subprocess.run(['docker', 'inspect', journal.container_name], capture_output=True, timeout=10).returncode != 0


@pytest.mark.docker
def test_an_out_of_memory_kill_says_out_of_memory(tmp_path):
    """P1-04: only the command's process is killed, so Docker's OOMKilled stays false and the exit code was a bare -9."""
    adapter, journal, _ = runner(tmp_path)
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST,
        argv=('python', '-c', 'bytearray(256 * 1024 * 1024)')), limits()))
    assert result.exit_code == -9 and not result.timed_out
    assert 'out of memory' in result.stderr_excerpt and '64 MiB' in result.stderr_excerpt, result.stderr_excerpt


@pytest.mark.docker
def test_stdout_and_stderr_reach_promotion_through_the_hosts_mask(tmp_path):
    """P1-02: the runner masks the spill before promotion; the receipt check then compares the masked bytes."""
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    seen = {}

    async def promote(principal, req, outputs, scratch):
        seen.update({path.rsplit('/', 1)[-1]: data for path, data in outputs.items()})
        return tuple(ExecFile(path=path, ref=BlobRef(name='b' * 32, sha256=hashlib.sha256(data).hexdigest(),
            size=len(data))) for path, data in {**outputs, **scratch}.items())

    adapter, journal, _ = runner(tmp_path, promote=promote, mask_output=SandboxOutputs.mask)
    code = "import sys; print('api_key = None'); print('fine'); sys.stderr.write('{\"api_key\": null}\\n')"
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, argv=('python', '-c', code)), limits()))
    assert result.exit_code == 0 and journal.finished[result.op_id] == result
    assert seen == {'stdout.txt': b'[line withheld: it looked like a credential]\nfine\n',
                    'stderr.txt': b'[line withheld: it looked like a credential]\n'}


@pytest.mark.docker
def test_output_that_masking_makes_larger_is_cut_to_the_spill_ceiling_and_flagged(tmp_path):
    """The reviewer's case: bytes that are not UTF-8 grow when replaced; promote refuses over 5,000,000 in all."""
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    seen = {}

    async def promote(principal, req, outputs, scratch):
        seen.update({path.rsplit('/', 1)[-1]: data for path, data in outputs.items()})
        assert sum(map(len, outputs.values())) <= 5_000_000
        return tuple(ExecFile(path=path, ref=BlobRef(name='b' * 32, sha256=hashlib.sha256(data).hexdigest(),
            size=len(data))) for path, data in outputs.items())

    adapter, journal, _ = runner(tmp_path, promote=promote, mask_output=SandboxOutputs.mask)
    code = "import sys; sys.stdout.buffer.write(b'\\xff' * 1_800_000)"
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, argv=('python', '-c', code)), limits()))
    assert result.exit_code == 0 and result.truncated and journal.finished[result.op_id] == result
    assert len(seen['stdout.txt']) == 4_999_998 and seen['stdout.txt'].decode('utf-8')
