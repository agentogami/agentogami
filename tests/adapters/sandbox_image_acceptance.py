"""04.57/D151,D153: explicitly provisioned image runtime acceptance.

Invoke this file explicitly with AGENTOGAMI_TEST_SANDBOX_IMAGE=repository@sha256:...
and pytest -p no:cacheprovider. Missing/invalid/unprovisioned pins fail, never skip
or pull. Stage/release CI must provision its reviewed image and invoke this file
before enabling that image; the current general Docker job provisions only the
older Python base. This acceptance module does not activate a packaged default.
"""
import hashlib
import json
import os
import re
import subprocess

import pytest

from agentogami.adapters.sandbox_runner import DockerSandboxRunner
from agentogami.contracts import BlobRef, ExecFile
from agentogami.testing.db import run_async
from test_execution_docker import PRINCIPAL, TestJournal, limits, request

pytestmark = pytest.mark.docker


@pytest.fixture
def image_runner(tmp_path, monkeypatch):
    image = os.environ.get("AGENTOGAMI_TEST_SANDBOX_IMAGE", "")
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}", image), (
        "Provision and explicitly name the reviewed image with its immutable manifest pin")
    digest = image.rsplit("@", 1)[1]
    monkeypatch.setenv("AGENTOGAMI_0457_TEST_SENTINEL", "host-only-test-data")
    journal = TestJournal()
    promoted = {}
    data = b"approved manifest input"
    file = ExecFile(path="input.txt", ref=BlobRef(name="a" * 32,
        sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
    staging = tmp_path / "staging"
    staging.mkdir()

    async def authorize(req):
        return PRINCIPAL

    async def read(principal, reference):
        assert principal == PRINCIPAL and reference == file
        return data

    async def promote(principal, req, outputs, scratch):
        assert principal == PRINCIPAL
        promoted.update(outputs)
        promoted.update(scratch)
        # Explicit test-only output port; refs match retained bytes, no durability claim.
        return tuple(ExecFile(path=path, ref=BlobRef(name=hashlib.sha256(content).hexdigest()[:32],
            sha256=hashlib.sha256(content).hexdigest(), size=len(content)))
            for path, content in {**outputs, **scratch}.items())

    adapter = DockerSandboxRunner(approved_images={digest: image}, authorize=authorize,
        read_blob=read, journal=journal, staging_root=staging, manifest_limit_bytes=65536,
        promote=promote, sandbox_python="python")

    def execute(code):
        result = run_async(adapter.run(request(image_digest=digest, files=(file,),
            argv=("python", "-I", "-c", code), scratch_quota_bytes=8 * 1024 * 1024),
            limits(memory_bytes=512 * 1024 * 1024, wall_time_s=30.0, output_bytes=8192)))
        assert result.exit_code == 0 and not result.timed_out and not result.truncated, result
        assert journal.events[0][0] == "begun" and journal.events[-1][0] == "finished"
        assert run_async(adapter.result(result.op_id)) == result
        assert not list(staging.iterdir()), "Owned staging survived execution teardown"
        return json.loads(result.stdout_excerpt)

    try:
        yield execute, promoted
    finally:
        name = getattr(journal, "container_name", None)
        if name:
            # Only this journal's fresh UUID-named container, never shared resources.
            assert re.fullmatch(r"agentogami-exec-[0-9a-f]{32}", name)
            done = subprocess.run(["docker", "inspect", "--format", "{{.Id}}", name],
                capture_output=True, text=True, timeout=10)
            if done.returncode == 0:
                container_id = done.stdout.strip()
                assert re.fullmatch(r"[0-9a-f]{64}", container_id)
                subprocess.run(["docker", "rm", "--force", container_id],
                    capture_output=True, timeout=10, check=True)


def test_0457_image_packages_run_offline_as_unprivileged_user(image_runner):
    execute, promoted = image_runner
    facts = execute('''import os
os.environ['OPENBLAS_NUM_THREADS'] = '1'
import json, sys, pathlib
import numpy as np
import pandas as pd
import httpx
import agentogami_tools
frame = pd.DataFrame({'group': ['a', 'b', 'a'], 'value': [2, 5, 3]})
matrix = np.array([[1, 2], [3, 4]])
with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'offline': True})), trust_env=False) as client:
    response = client.get('https://fixture.invalid/data').json()
pathlib.Path('answer.csv').write_text(frame.to_csv(index=False))
agentogami_tools._seq = 50
print(json.dumps(dict(uid=os.getuid(), gid=os.getgid(), python=list(sys.version_info[:3]),
    versions=[pd.__version__, np.__version__, httpx.__version__],
    groups=frame.groupby('group')['value'].sum().to_dict(), square=(matrix @ matrix).tolist(),
    offline=response, stub=agentogami_tools.__file__, stub_limit=agentogami_tools.call('unavailable.tool'),
    sentinel_present='AGENTOGAMI_0457_TEST_SENTINEL' in os.environ)))''')
    assert (facts["uid"], facts["gid"]) == (65534, 65534)
    assert facts["python"] == [3, 11, 16]
    assert facts["versions"] == ["2.3.3", "2.2.6", "0.28.1"]
    assert facts["groups"] == {"a": 5, "b": 5}
    assert facts["square"] == [[7, 10], [15, 22]]
    assert facts["offline"] == {"offline": True}
    assert facts["stub"] == "/usr/local/lib/python3.11/site-packages/agentogami_tools.py"
    assert facts["stub_limit"] == {"error": "Tool call limit reached (50)"}
    assert not facts["sentinel_present"]
    assert promoted["answer.csv"].replace(b"\r\n", b"\n") == b"group,value\na,2\nb,5\na,3\n"


def test_0457_image_keeps_readonly_scratch_resource_and_egress_boundaries(image_runner):
    execute, promoted = image_runner
    facts = execute('''import errno, json, os, pathlib, socket
def refused(path):
    try:
        pathlib.Path(path).write_text('forbidden')
        return False
    except OSError:
        return True
def cgroup(*names):
    for name in names:
        path = pathlib.Path('/sys/fs/cgroup') / name
        if path.is_file():
            return path.read_text().strip()
    raise AssertionError('required resource controller unavailable')
def tcp(port):
    with socket.socket() as connection:
        connection.settimeout(.2)
        return connection.connect_ex(('192.0.2.1', port)) != 0
def dns_datagram():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.settimeout(.2)
        try:
            connection.sendto(b'not-a-dns-packet', ('192.0.2.1', 53))
            return False
        except OSError:
            return True
full = False
fill = pathlib.Path('/scratch/fill')
try:
    with fill.open('wb', buffering=0) as output:
        for _ in range(4096):
            output.write(b'x' * 4096)
except OSError as error:
    full = error.errno == errno.ENOSPC
filled_bytes = fill.stat().st_size
fill.unlink()
pathlib.Path('scratch-proof.txt').write_text('writable bounded scratch')
print(json.dumps(dict(uid=os.getuid(), cwd=os.getcwd(),
    content=pathlib.Path('/workspace/input.txt').read_text(),
    root_mount_ro=bool(os.statvfs('/').f_flag & os.ST_RDONLY),
    manifest_mount_ro=bool(os.statvfs('/workspace').f_flag & os.ST_RDONLY),
    root_ro=refused('/etc/image-qualification'), manifest_ro=refused('/workspace/input.txt'),
    scratch_full=full, scratch_bytes=filled_bytes,
    memory=cgroup('memory.max', 'memory/memory.limit_in_bytes'),
    pids=cgroup('pids.max', 'pids/pids.max'),
    cpu=cgroup('cpu.max') if pathlib.Path('/sys/fs/cgroup/cpu.max').exists() else
        cgroup('cpu/cpu.cfs_quota_us') + ' ' + cgroup('cpu/cpu.cfs_period_us'),
    interfaces=sorted(os.listdir('/sys/class/net')),
    status=[line for line in pathlib.Path('/proc/self/status').read_text().splitlines()
        if line.startswith(('CapEff:', 'NoNewPrivs:'))],
    direct_tcp_blocked=[tcp(port) for port in (22, 5432, 3306, 8080)],
    dns_datagram_blocked=dns_datagram(),
    docker_socket=pathlib.Path('/var/run/docker.sock').exists(),
    shared_memory_ro=refused('/dev/shm/escape'))))''')
    assert facts["uid"] == 65534 and facts["cwd"] == "/scratch/work"
    assert facts["content"] == "approved manifest input"
    # EACCES from ownership alone does not prove a kernel read-only mount.
    assert facts["root_mount_ro"], facts
    assert facts["manifest_mount_ro"], facts
    assert facts["root_ro"] and facts["manifest_ro"] and facts["shared_memory_ro"]
    assert facts["scratch_full"] and 0 < facts["scratch_bytes"] <= 8 * 1024 * 1024
    assert facts["memory"] == "536870912" and facts["pids"] == "24"
    assert facts["cpu"] == "125000 100000"
    assert facts["interfaces"] == ["lo"]
    assert facts["status"] == ["CapEff:\t0000000000000000", "NoNewPrivs:\t1"]
    assert facts["direct_tcp_blocked"] == [True] * 4 and facts["dns_datagram_blocked"]
    assert not facts["docker_socket"]
    assert promoted["scratch-proof.txt"] == b"writable bounded scratch"
