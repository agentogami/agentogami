"""04.50: trusted Docker plans and actual isolated execution, never host code."""
import importlib.util
import hashlib
import json
import os
import subprocess
import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from pathlib import Path

import pytest

from agentogami.testing.db import run_async
from agentogami.contracts import BlobRef, ExecFile, Principal
from agentogami.kernel.dispatch.cancellation import CallCancellation, call_cancellation

from agentogami.contracts import ExecLimits, ExecRequest


DIGEST = "sha256:" + "a"*64
IMAGE = "registry.example/execution@" + DIGEST


def request(**changes):
    return ExecRequest.model_validate({"op_id": "operation-a", "image_digest": DIGEST,
        "argv": ["python", "-c", "print('safe')"], "files": [],
        "scratch_quota_bytes": 5*1024*1024, "egress_hosts": [], **changes})


def limits(**changes):
    return ExecLimits.model_validate(dict(cpus=1.25, memory_bytes=64*1024*1024+3, max_processes=24,
        wall_time_s=10.0, output_bytes=4096) | changes)


def test_backend_isolation_digest_and_limits(tmp_path):
    assert importlib.util.find_spec("agentogami.adapters.execution") is not None, "04.50 needs a real Docker ExecutionBackend adapter"
    from agentogami.adapters.execution import docker_argv
    args = docker_argv(request(), limits(), image=IMAGE, manifest=tmp_path,
                       name="agentogami-exec-"+"a"*32, docker="docker")
    for flag, value in (("--network", "none"), ("--cap-drop", "ALL"), ("--user", "65534:65534"),
                        ("--security-opt", "no-new-privileges"), ("--cpus", "1.25"),
                        ("--memory", "67108867"), ("--memory-swap", "67108867"),
                        ("--pids-limit", "24"), ("--ipc", "none"), ("--pull", "never")):
        assert args[args.index(flag)+1] == value
    assert "--read-only" in args
    assert args[args.index("--tmpfs")+1] == "/scratch:rw,nosuid,nodev,size=5242880,mode=1777"
    assert args[args.index("--mount")+1] == f"type=bind,src={tmp_path.resolve()},dst=/workspace,readonly"
    assert args[args.index("--entrypoint")+1] == "python"
    assert args[-3:] == [IMAGE, "-c", "print('safe')"]
    assert not {"--privileged", "--cap-add", "--env", "-e", "-v"} & set(args)


REAL_DIGEST = "sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e"
REAL_IMAGE = "python@" + REAL_DIGEST
PRINCIPAL = Principal(client_id="test-client", tenant_id="test-tenant", subject_id="test-human",
                      kind="user", scopes=frozenset())


class TestJournal:
    """Explicit non-durable test port. This proves no 04.51 crash/idempotence claim."""
    __test__ = False

    def __init__(self):
        self.events = []
        self.finished = {}

    async def begin(self, principal, req, execution_limits, container_name, *, network_mode):
        assert principal == PRINCIPAL
        assert container_name.startswith("agentogami-exec-")
        assert network_mode == "none"
        self.events.append(("begun", req, execution_limits))
        self.container_name = container_name
        return "test-only-journal-" + req.op_id

    async def finish(self, principal, result):
        assert principal == PRINCIPAL
        self.events.append(("finished", result.op_id))
        self.finished[result.op_id] = result

    async def result(self, op_id):
        return self.finished.get(op_id)


def backend(tmp_path, *, data=b"manifest bytes", journal=None, authorize=None, **changes):
    import agentogami.adapters.execution as execution
    assert hasattr(execution, "DockerExecutionBackend"), "04.50 needs an actual isolated backend"
    journal = TestJournal() if journal is None else journal
    auth_calls = []
    async def authenticated(req):
        auth_calls.append(req)
        return PRINCIPAL
    async def scoped_read(principal, file):
        assert principal == PRINCIPAL
        return data
    options = dict(approved_images={REAL_DIGEST: REAL_IMAGE},
        authorize=authenticated if authorize is None else authorize, read_blob=scoped_read, journal=journal,
        staging_root=tmp_path, manifest_limit_bytes=65536) | changes
    adapter = execution.DockerExecutionBackend(**options)
    return adapter, journal, auth_calls


@pytest.mark.docker
def test_backend_real_manifest_scratch_and_kernel_limits(tmp_path, monkeypatch):
    # Actual Docker/Selector-loop proof, using only the preloaded pinned asset.
    data = b"manifest bytes"
    file = ExecFile(path="first/second/input.txt", ref=BlobRef(name="a"*32,
        sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
    code = '''import json, os, pathlib, socket
def cgroup(*paths):
    for path in paths:
        p = pathlib.Path("/sys/fs/cgroup") / path
        if p.exists():
            return p.read_text().strip()
    raise AssertionError("missing cgroup limit")
def refused(path):
    try:
        pathlib.Path(path).write_bytes(b"x")
        return False
    except OSError:
        return True
p = pathlib.Path("/scratch/fill")
full = False
try:
    with p.open("wb", buffering=0) as f:
        for _ in range(2048):
            f.write(b"x"*4096)
except OSError as e:
    full = e.errno == 28
print(json.dumps(dict(uid=os.getuid(), content=pathlib.Path("/workspace/first/second/input.txt").read_text(),
    root_ro=refused("/etc/forbidden"), manifest_ro=refused("/workspace/first/second/input.txt"),
    scratch_full=full, scratch_bytes=p.stat().st_size,
    memory=cgroup("memory.max", "memory/memory.limit_in_bytes"),
    pids=cgroup("pids.max", "pids/pids.max"),
    cpu=(cgroup("cpu.max") if pathlib.Path("/sys/fs/cgroup/cpu.max").exists() else
        cgroup("cpu/cpu.cfs_quota_us") + " " + cgroup("cpu/cpu.cfs_period_us")),
    interfaces=sorted(os.listdir("/sys/class/net")),
    status=[x for x in pathlib.Path("/proc/self/status").read_text().splitlines() if x.startswith(("CapEff:", "NoNewPrivs:"))],
    ambient=os.environ.get("AGENTOGAMI_EXECUTION_TEST_SECRET"),
    socket=pathlib.Path("/var/run/docker.sock").exists(),
    sharedmem_writable=not refused("/dev/shm/escape"))))'''
    monkeypatch.setenv("AGENTOGAMI_EXECUTION_TEST_SECRET", "host-only-test-sentinel")
    adapter, journal, calls = backend(tmp_path)
    req = request(image_digest=REAL_DIGEST, files=[file], argv=["python", "-c", code])
    # Native POSIX runners must stage traversable root/nested directories even
    # when their service umask is restrictive. Windows verifies the same mount
    # contents and isolation, but cannot prove POSIX host permission semantics.
    previous = os.umask(0o077)
    try:
        result = run_async(adapter.run(req, limits(wall_time_s=20.0)))
    finally:
        os.umask(previous)
    assert result.exit_code == 0 and not result.timed_out and not result.truncated, result
    facts = json.loads(result.stdout_excerpt)
    assert facts["uid"] == 65534 and facts["content"] == "manifest bytes"
    assert facts["root_ro"] and facts["manifest_ro"] and facts["scratch_full"]
    assert 0 < facts["scratch_bytes"] <= 5242880
    assert facts["memory"] in {"67108864", "67108867", "67112960"}  # cgroup page rounding.
    assert facts["pids"] == "24" and facts["cpu"] == "125000 100000"
    assert facts["interfaces"] == ["lo"]
    assert facts["status"] == ["CapEff:\t0000000000000000", "NoNewPrivs:\t1"]
    assert facts["ambient"] is None and not facts["socket"] and not facts["sharedmem_writable"]
    assert len(calls) >= 2 and journal.events[0][0] == "begun" and journal.events[-1][0] == "finished"
    assert result.journal_ref == "test-only-journal-operation-a"
    assert run_async(adapter.result(req.op_id)) == result
    assert run_async(adapter.result("never-begun")) is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("quota", [0, 1, 4095, 1048577])
def test_backend_scratch_quota_refuses_rounding_up(tmp_path, quota):
    from agentogami.adapters.execution import docker_argv
    def plan():
        return docker_argv(request(scratch_quota_bytes=quota), limits(), image=IMAGE,
            manifest=tmp_path, name="agentogami-exec-"+"b"*32)
    if quota == 0:
        assert "--tmpfs" not in plan()  # Docker size=0 would mean unlimited storage.
    else:
        with pytest.raises(ValueError, match="whole MiB"):
            plan()


@pytest.mark.docker
def test_backend_retains_stopped_container_until_finish_acknowledges(tmp_path):
    class LostFinish(RuntimeError):
        pass
    class UnacknowledgedJournal(TestJournal):
        async def finish(self, principal, result):
            self.captured = result
            raise LostFinish("test-only lost journal acknowledgment")
    journal = UnacknowledgedJournal()
    adapter, _, _ = backend(tmp_path, journal=journal)
    try:
        with pytest.raises(LostFinish):
            run_async(adapter.run(request(image_digest=REAL_DIGEST,
                argv=["python", "-c", "print('retained exit evidence')"]), limits()))
        probe = subprocess.run(["docker", "inspect", "--format",
            "{{.State.Running}} {{.State.ExitCode}} {{.HostConfig.NetworkMode}}", journal.container_name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, text=True)
        assert probe.returncode == 0, "exit/log evidence vanished before journal finish acknowledged"
        assert probe.stdout.strip() == "false 0 none"
        log = subprocess.check_output(["docker", "logs", journal.container_name], timeout=10, text=True)
        assert log.strip() == "retained exit evidence"
    finally:
        subprocess.run(["docker", "rm", "--force", journal.container_name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)


@pytest.mark.parametrize("paths", [
    ("file", "file."), ("file", "file "), ("CON.txt",), ("folder/NUL",),
    ("../escape",), ("/absolute",), ("x/../escape",), ("x//y",),
    ("x\\y",), ("C:/escape",), ("x", "X"), ("x", "x/child"),
])
def test_backend_rejects_manifest_aliases_before_artifact_reads(tmp_path, paths):
    reads = []
    async def read(principal, file):
        reads.append(file)
        return b""
    files = [ExecFile(path=path, ref=BlobRef(name="b"*32,
        sha256=hashlib.sha256(b"").hexdigest(), size=0)) for path in paths]
    adapter, journal, _ = backend(tmp_path, read_blob=read)
    from agentogami.adapters.execution import ManifestRefused  # a refusal before the launch intent (H2-03), named
    with pytest.raises(ManifestRefused, match="cannot be staged|cannot both be staged"):
        run_async(adapter.run(request(image_digest=REAL_DIGEST, files=files), limits()))
    assert reads == [] and journal.events == [] and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("attack", ["memory", "flood", "deadline", "invalid-utf8"])
@pytest.mark.docker
def test_backend_real_bounds_memory_output_and_process_lifetime(tmp_path, attack):
    scripts = {
        "memory": "bytearray(256*1024*1024)",
        "flood": "import os\nwhile True: os.write(1,b'x'*65536)",
        "deadline": "import subprocess,time; subprocess.Popen(['python','-c','import time; time.sleep(100)']); print('child-started',flush=True); time.sleep(100)",
        "invalid-utf8": "import os; os.write(1,b'\\xff'*1024)",
    }
    adapter, journal, _ = backend(tmp_path)
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST,
        argv=["python", "-c", scripts[attack]]),
        limits(output_bytes=1024, wall_time_s=3.0 if attack == "deadline" else 10.0)))
    assert len(result.stdout_excerpt.encode()) + len(result.stderr_excerpt.encode()) <= 1024
    if attack == "memory":
        assert result.exit_code == 137 and not result.timed_out
    elif attack in {"flood", "invalid-utf8"}:
        assert result.truncated and not result.timed_out
    else:
        assert result.timed_out and "child-started" in result.stdout_excerpt
    assert journal.events[-1] == ("finished", "operation-a")
    probe = subprocess.run(["docker", "inspect", journal.container_name],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    # Docker 29 spells it "error: no such object"; older engines "Error: No such object".
    assert probe.returncode != 0 and b"no such object" in probe.stderr.lower()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.docker
def test_backend_revalidates_trusted_authority_after_journal_begin(tmp_path):
    revoked = False
    async def authorize(req):
        if revoked:
            raise PermissionError("test-only revoked execution authority")
        return PRINCIPAL
    class RevokingJournal(TestJournal):
        async def begin(self, *args, **kwargs):
            nonlocal revoked
            ref = await super().begin(*args, **kwargs)
            revoked = True
            return ref
    journal = RevokingJournal()
    adapter, _, _ = backend(tmp_path, journal=journal, authorize=authorize)
    with pytest.raises(PermissionError, match="revoked"):
        run_async(adapter.run(request(image_digest=REAL_DIGEST), limits()))
    assert [event[0] for event in journal.events] == ["begun"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("image", ["python:latest", "--privileged@"+DIGEST, "python@sha256:"+"b"*64])
def test_backend_rejects_invalid_operator_image_pins_at_construction(tmp_path, image):
    with pytest.raises(ValueError, match="pinned"):
        backend(tmp_path, approved_images={DIGEST: image})


@pytest.mark.docker
def test_backend_queued_cancellation_cannot_launch_a_container(tmp_path):
    async def scenario():
        gate = threading.Event()
        pool = ThreadPoolExecutor(max_workers=1)
        asyncio.get_running_loop().set_default_executor(pool)
        blocker = None
        began = asyncio.Event()
        class SignallingJournal(TestJournal):
            async def begin(self, *args, **kwargs):
                nonlocal blocker
                ref = await super().begin(*args, **kwargs)
                blocker = asyncio.get_running_loop().run_in_executor(None, gate.wait)
                began.set()
                return ref
        journal = SignallingJournal()
        adapter, _, _ = backend(tmp_path, journal=journal)
        signal = CallCancellation()
        try:
            with call_cancellation(signal):
                task = asyncio.create_task(adapter.run(request(image_digest=REAL_DIGEST), limits()))
                await began.wait()
                # The only worker is occupied: cancellation precedes Popen.
                signal.request()
                gate.set()
                await blocker
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert [event[0] for event in journal.events] == ["begun"]
        finally:
            gate.set()
    run_async(scenario())


@pytest.mark.docker
def test_backend_async_cancellation_stops_children_and_retains_exit_evidence(tmp_path):
    journal = TestJournal()
    adapter, _, _ = backend(tmp_path, journal=journal)
    def ready():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            name = getattr(journal, "container_name", None)
            if name:
                probe = subprocess.run(["docker", "logs", name], stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, timeout=3)
                if b"child-started" in probe.stdout:
                    return
            threading.Event().wait(0.02)
        raise AssertionError("test container never produced its readiness marker")
    async def scenario():
        code = "import subprocess,time; subprocess.Popen(['python','-c','import time; time.sleep(100)']); print('child-started',flush=True); time.sleep(100)"
        task = asyncio.create_task(adapter.run(request(image_digest=REAL_DIGEST,
            argv=["python", "-c", code]), limits(wall_time_s=20.0)))
        await asyncio.to_thread(ready)
        task.cancel()
        asyncio.get_running_loop().call_later(0.02, task.cancel)
        with pytest.raises(asyncio.CancelledError):
            await task
    try:
        run_async(scenario())
        assert [event[0] for event in journal.events] == ["begun"]
        state = subprocess.check_output(["docker", "inspect", "--format",
            "{{.State.Running}} {{.State.ExitCode}}", journal.container_name], text=True, timeout=10)
        assert state.strip() == "false 137"
        assert list(tmp_path.iterdir()) == []
    finally:
        if hasattr(journal, "container_name"):
            subprocess.run(["docker", "rm", "--force", journal.container_name],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)


@pytest.mark.docker
def test_backend_admission_delay_cannot_refresh_the_execution_deadline(tmp_path):
    class DelayedJournal(TestJournal):
        async def begin(self, *args, **kwargs):
            ref = await super().begin(*args, **kwargs)
            expired = asyncio.Event()
            asyncio.get_running_loop().call_later(0.1, expired.set)
            await expired.wait()
            return ref
    journal = DelayedJournal()
    adapter, _, _ = backend(tmp_path, journal=journal)
    with pytest.raises(TimeoutError):
        run_async(adapter.run(request(image_digest=REAL_DIGEST), limits(wall_time_s=0.01)))
    assert [event[0] for event in journal.events] == ["begun"]


@pytest.mark.parametrize("bad", ["memory", "swap", "cpu_quota", "cpu_period", "pids", "os", "volumes", "digest"])
def test_backend_configuration_cannot_silently_drop_isolation(bad):
    import agentogami.adapters.execution as execution
    assert hasattr(execution, "validate_docker_configuration"), "04.50 must check actual engine and image isolation support"
    engine = dict(os="linux", memory=True, swap=True, cpu_quota=True, cpu_period=True, pids=True)
    image = dict(os="linux", volumes=None, digests=[REAL_IMAGE])
    if bad in {"memory", "swap", "cpu_quota", "cpu_period", "pids"}:
        engine[bad] = False
    elif bad == "os":
        image["os"] = "windows"
    elif bad == "volumes":
        image["volumes"] = {"/unbounded": {}}
    else:
        image["digests"] = ["python@"+DIGEST]
    with pytest.raises(ValueError, match="isolation"):
        execution.validate_docker_configuration(engine, image, REAL_DIGEST)


@pytest.mark.parametrize("volumes, accepted", [(None, True), ({"/unbounded": {}}, False)])
def test_check_configuration_reads_image_volumes_through_index(monkeypatch, volumes, accepted):
    # Docker 29 renders `.Config.Volumes` as an error for an image without that key; `index` yields nil.
    import agentogami.adapters.execution as execution
    calls = []
    engine = dict(os="linux", memory=True, swap=True, cpu_quota=True, cpu_period=True, pids=True)
    def run(argv, **kwargs):
        calls.append(argv)
        body = {"info": engine, "image": dict(os="linux", volumes=volumes, digests=[REAL_IMAGE])}[argv[1]]
        return subprocess.CompletedProcess(argv, 0, json.dumps(body).encode(), b"")
    monkeypatch.setattr(execution.subprocess, "run", run)
    if accepted:
        execution._check_configuration("docker", REAL_IMAGE, REAL_DIGEST)
    else:
        with pytest.raises(ValueError, match="isolation"):
            execution._check_configuration("docker", REAL_IMAGE, REAL_DIGEST)
    image_format = calls[1][calls[1].index("--format") + 1]
    assert '"volumes":{{json (index .Config "Volumes")}}' in image_format
    assert ".Config.Volumes" not in image_format


@pytest.mark.docker
def test_check_configuration_reads_a_local_image_whose_config_has_no_volumes_key(monkeypatch):
    # Docker's containerd store omits Config.Volumes from a locally built image; that is still no volume.
    # The digest is not under test here (a local build has no RepoDigests), so only the metadata read is checked.
    import agentogami.adapters.execution as execution
    seen = []
    monkeypatch.setattr(execution, "validate_docker_configuration", lambda engine, image, digest: seen.append(image))
    tag = "agentogami-test-exec-novolumes:" + os.urandom(16).hex()
    built = subprocess.run(["docker", "build", "--quiet", "--tag", tag, "-"], input=b"FROM scratch\nLABEL a=b\n",
        capture_output=True, timeout=60)
    assert built.returncode == 0, built.stderr
    try:
        execution._check_configuration("docker", tag, REAL_DIGEST)
    finally:
        subprocess.run(["docker", "rmi", "--force", tag], capture_output=True, timeout=60)
    assert len(seen) == 1 and seen[0]["os"] == "linux" and seen[0]["volumes"] is None


@pytest.mark.parametrize("failure", ["missing-journal", "missing-authority", "unapproved-image", "egress", "oversize",
    pytest.param("corrupt", marks=pytest.mark.docker), pytest.param("lost-begin", marks=pytest.mark.docker)])
def test_backend_refuses_missing_or_untrusted_launch_inputs(tmp_path, failure):
    class LostBegin(RuntimeError):
        pass
    class UnacknowledgedJournal(TestJournal):
        async def begin(self, *args, **kwargs):
            await super().begin(*args, **kwargs)
            raise LostBegin("test-only lost begin acknowledgment")
    if failure == "missing-journal":
        with pytest.raises(ValueError, match="journal"):
            backend(tmp_path, journal=False)
        return
    if failure == "missing-authority":
        with pytest.raises(ValueError, match="authority"):
            backend(tmp_path, **{"authorize": False})
        return
    journal = UnacknowledgedJournal() if failure == "lost-begin" else TestJournal()
    req = request(image_digest=REAL_DIGEST)
    if failure == "unapproved-image":
        req = request()
    elif failure == "egress":
        req = request(image_digest=REAL_DIGEST, egress_hosts=["example.test"])
    elif failure in {"oversize", "corrupt"}:
        file = ExecFile(path="input", ref=BlobRef(name="c"*32, sha256=hashlib.sha256(b"trusted").hexdigest(),
            size=65537 if failure == "oversize" else 7))
        req = request(image_digest=REAL_DIGEST, files=[file])
    adapter, _, _ = backend(tmp_path, journal=journal)
    from agentogami.adapters.execution import ExecutionNotStarted  # before the launch intent (H2-03); a lost begin is not
    with pytest.raises(LostBegin if failure == "lost-begin" else ExecutionNotStarted) as refused:
        run_async(adapter.run(req, limits()))
    if failure == "oversize":   # Named for the model (the limit, the file), not a wrapped ValueError
        from agentogami.adapters.execution import ManifestRefused
        assert type(refused.value) is ManifestRefused and "65,536 bytes" in refused.value.model_reason
    elif failure != "lost-begin":
        assert type(refused.value.__cause__) is ValueError
    assert [event[0] for event in journal.events] == (["begun"] if failure == "lost-begin" else [])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.docker
def test_backend_manifest_writes_do_not_block_the_selector_loop(tmp_path, monkeypatch):
    owner = threading.current_thread()
    original = Path.write_bytes
    def checked_write(path, data):
        if path.name == "proof.txt":
            assert threading.current_thread() is not owner, "manifest disk writes must leave the event loop"
        return original(path, data)
    monkeypatch.setattr(Path, "write_bytes", checked_write)
    data = b"manifest bytes"
    file = ExecFile(path="proof.txt", ref=BlobRef(name="d"*32,
        sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
    adapter, _, _ = backend(tmp_path)
    result = run_async(adapter.run(request(image_digest=REAL_DIGEST, files=[file]), limits()))
    assert result.exit_code == 0
