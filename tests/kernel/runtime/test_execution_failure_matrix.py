"""T04.55 / brain-growth4.2, design14#13: no unsandboxed fallback.

The supported Docker runner is real. Its adapter rows use04.53's explicit
non-durable TestJournal port; the missing-backend row drives the actual kernel
and durable denial audit. Neither those ports nor this test activate a profile.
"""
import hashlib
from pathlib import Path
import subprocess
import sys

import pytest

ADAPTER_TESTS = str(Path(__file__).resolve().parents[2]/"adapters")
if ADAPTER_TESTS not in sys.path:
    sys.path.insert(0, ADAPTER_TESTS)

from test_execution_docker import REAL_DIGEST, TestJournal, limits, request  # noqa: E402
from test_sandbox_runner import runner, sandbox_test_owned_container_cleanup  # noqa: E402,F401
from execution_backend_harness import ExecutionCase  # noqa: E402
from execute_harness import Call, StreamCensus, Turn  # noqa: E402

from agentogami.adapters.execution import ExecutionNotStarted  # noqa: E402
from agentogami.contracts import BlobRef, ExecFile, SpecRejected  # noqa: E402
from agentogami.testing.db import run_async  # noqa: E402


def _no_host_canary(root):
    path = root/"UNSANDBOXED-CODE-RAN"
    return path, "from pathlib import Path; Path("+repr(str(path))+").write_text('unsafe fallback')"


def _backend_down(root, monkeypatch):
    canary, code = _no_host_canary(root)
    # A missing executable is an actual OS failure, never a global daemon stop.
    missing = root/"missing-cli"
    missing.mkdir()
    adapter, journal, _ = runner(missing)
    adapter._docker = str(missing/"docker-does-not-exist.exe")
    req = request(image_digest=REAL_DIGEST, argv=(sys.executable, "-c", code))
    with pytest.raises(ExecutionNotStarted) as down_cli:  # a refusal before the launch intent (H2-03)
        run_async(adapter.run(req, limits()))
    assert type(down_cli.value.__cause__) is FileNotFoundError
    assert journal.events == [] and journal.finished == {}
    assert not list((missing/"staging").glob("agentogami-exec-*")) and not canary.exists()

    # Nonzero Docker-info is the controlled daemon-down transport failure.
    # Keep the real configuration check; never patch its verdict to succeed.
    down = root/"daemon-down"
    down.mkdir()
    adapter, journal, _ = runner(down)
    calls = []
    original = subprocess.run
    def unavailable(argv, *args, **kwargs):
        if argv[:2] == ["docker", "info"]:
            calls.append(tuple(argv))
            return subprocess.CompletedProcess(argv, 125, b"", b"test daemon unavailable")
        return original(argv, *args, **kwargs)
    with monkeypatch.context() as fault:
        fault.setattr(subprocess, "run", unavailable)
        with pytest.raises(ExecutionNotStarted, match="configuration is unavailable"):
            run_async(adapter.run(req, limits()))
    assert len(calls) == 1 and journal.events == [] and journal.finished == {}
    assert not list((down/"staging").glob("agentogami-exec-*")) and not canary.exists()


def _timeout(root):
    class StoppedBeforeReceipt(TestJournal):
        async def finish(self, principal, result):
            state = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}",
                self.container_name], capture_output=True, timeout=10)
            assert state.returncode == 0 and state.stdout.strip() == b"false"
            top = subprocess.run(["docker", "top", self.container_name], capture_output=True, timeout=10)
            assert top.returncode != 0, "escaped descendants survived timeout"
            await super().finish(principal, result)
    adapter, journal, _ = runner(root, journal=StoppedBeforeReceipt())
    command = ("import subprocess,sys,time; "
        "subprocess.Popen([sys.executable,'-u','-c',"
        "\"import os,time; os.setsid(); print('escaped-child-ready',flush=True); time.sleep(60)\"]); "
        "time.sleep(60)")
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST,
        argv=("python", "-u", "-c", command)), limits(wall_time_s=3.0)))
    assert result.timed_out and result.exit_code != 0
    assert "escaped-child-ready" in result.stdout_excerpt
    assert journal.finished[result.op_id] == result
    assert subprocess.run(["docker", "inspect", journal.container_name],
        capture_output=True, timeout=10).returncode != 0


def _path_escape(root):
    canary, code = _no_host_canary(root)
    traversal = root/"manifest-traversal"
    traversal.mkdir()
    adapter, journal, _ = runner(traversal, data=b"untrusted bytes")
    file = ExecFile(path="../UNSANDBOXED-CODE-RAN", ref=BlobRef(name="a"*32,
        sha256=hashlib.sha256(b"untrusted bytes").hexdigest(), size=len(b"untrusted bytes")))
    with pytest.raises(ExecutionNotStarted, match="cannot be staged.*plain relative path"):
        run_async(adapter.run(request(image_digest=REAL_DIGEST, files=(file,),
            argv=(sys.executable, "-c", code)), limits()))
    assert journal.events == [] and journal.finished == {} and not canary.exists()
    assert not list((traversal/"staging").glob("agentogami-exec-*"))

    # Generated code can create a scratch symlink; offering its target as a
    # normal file would cross the sandbox/host boundary. The real supervisor
    # leaves it out and names it (P1-01): the command still has its result, and
    # nothing the link pointed at is offered.
    symlink = root/"scratch-symlink"
    symlink.mkdir()
    adapter, journal, artifacts = runner(symlink)
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, argv=("python", "-c",
        "import os; os.symlink('/etc/passwd','stolen.txt')")), limits()))
    assert result.exit_code == 0 and "stolen.txt (symlink)" in result.stderr_excerpt
    assert [event[0] for event in journal.events] == ["begun", "finished"]
    assert all(file.path.startswith(".execution/") for file in result.scratch_files) and not canary.exists()
    state = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}",
        journal.container_name], capture_output=True, timeout=10)
    assert state.returncode != 0 or state.stdout.strip() == b"false", "the capture left a process alive"


def _no_backend(db, root):
    canary, code = _no_host_canary(root)
    missing = ExecutionCase(db, None)
    missing.rig.census = StreamCensus([Turn(calls=(Call("run_script", {"name": code}),))])
    assert any(refusal.rule == "execute" for refusal in missing.check().refusals)
    with pytest.raises(SpecRejected):
        missing.start()
    assert missing.rig.census.requests == [] and missing.backend.calls == []
    assert missing.native_calls() == [] and not canary.exists()

    # Reuse03.22's actual host-loss seam: pass real validation/assembly, then
    # remove only its live binding. A generated-code-shaped argument must be
    # durably denied before prepare/approval/operation or native host execution.
    live = ExecutionCase(db, "isolated")
    live.rig.census = StreamCensus([Turn(calls=(Call("run_script", {"name": code}),)), Turn(text="Stopped.")])
    class LostBackend:
        def __init__(self, composer):
            self.composer = composer
        async def assemble(self, ref):
            built = await self.composer.assemble(ref)
            self.composer._entry(built.engine).kernel.execution = None
            return built
    run_id = live.start(assembler=LostBackend)
    denied = [event for event in live.events(run_id) if event["type"] == "tool.denied"]
    assert len(denied) == 1 and denied[0]["payload"]["tool"] == "run_script"
    assert live.operations(run_id) == live.approvals(run_id) == []
    assert live.backend.calls == live.native_calls() == [] and not canary.exists()
    assert not [event for event in live.events(run_id) if event["type"] == "operation.attempt"]


@pytest.mark.postgres
@pytest.mark.parametrize("failure", ["backend-down", pytest.param("timeout", marks=pytest.mark.docker),
    pytest.param("path-escape", marks=pytest.mark.docker), "no-backend"])
def test_execution_failure_matrix(runtime_db, tmp_path, monkeypatch, failure):
    if failure == "backend-down":
        _backend_down(tmp_path, monkeypatch)
    elif failure == "timeout":
        _timeout(tmp_path)
    elif failure == "path-escape":
        _path_escape(tmp_path)
    else:
        _no_backend(runtime_db, tmp_path)
