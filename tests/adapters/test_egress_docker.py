"""04.52 actual namespace and UDS confinement; cached images, local server only."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
from uuid import uuid4

import pytest

from test_execution_docker import REAL_IMAGE

pytestmark = pytest.mark.docker


def docker(*args, input=None, check=True):
    return subprocess.run(["docker", *args], input=input, capture_output=True,
                          text=True, timeout=30, check=check).stdout.strip()


@pytest.fixture
def egress_network():
    name = "agentogami-egress-test-" + uuid4().hex
    server = name + "-server"
    # RFC1918 must stay blocked. This non-private test subnet is INTERNAL: Docker
    # cannot route it to external hosts. No host/privileged networking or caps.
    docker("network", "create", "--internal", "--subnet", "11.45.52.0/24", name)
    try:
        docker("run", "--detach", "--pull", "never", "--name", server,
               "--network", name, "--ip", "11.45.52.3", "--read-only", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges", "--user", "65534:65534",
               "--entrypoint", "python", REAL_IMAGE, "-u", "-c",
               "import socket,threading;s=socket.socket();s.bind(('0.0.0.0',8080));s.listen();print('ready',flush=True)\n"
               "def echo(c):\n"
               " try:\n  c.sendall(b'local-proof')\n  while c.recv(1024): c.sendall(b'echo')\n"
               " finally:c.close()\n"
               "while True:\n c,a=s.accept();print('accepted',flush=True);threading.Thread(target=echo,args=(c,),daemon=True).start()")
        end = time.monotonic() + 10
        while "ready" not in docker("logs", server):
            assert time.monotonic() < end
        yield name
    finally:
        docker("rm", "--force", server, check=False)
        docker("network", "rm", name, check=False)


def launcher(network):
    assert importlib.util.find_spec("agentogami.adapters.egress"), "04.52 needs the confined Docker broker lifecycle"
    from agentogami.adapters.egress import DockerEgress
    image = os.environ.get("AGENTOGAMI_TEST_EGRESS_IMAGE")
    assert image and image.startswith("sha256:"), "provision and record the locally built broker image"
    return DockerEgress(image=image, network=network)


def probe(session, code):
    return json.loads(docker("run", "--rm", "--pull", "never", "--network", "none",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "65534:65534", "--mount", session.mount,
        "--entrypoint", "python", REAL_IMAGE, "-c", code))


def test_egress_actual_namespace_and_direct_socket_enforce_same_policy(egress_network):
    from agentogami.adapters.egress_broker import Policy
    broker = launcher(egress_network)
    session = broker.start("agentogami-exec-" + uuid4().hex,
        Policy(("11.45.52.3:8080",), time.time() + 60))
    try:
        result = probe(session, '''import socket,json,os
os.environ.update(HTTP_PROXY='http://11.45.52.3:8080',HTTPS_PROXY='',ALL_PROXY='')
def tunnel(target):
 s=socket.socket(socket.AF_UNIX);s.settimeout(2);s.connect('/egress/proxy.sock')
 s.sendall(('CONNECT '+target+' HTTP/1.1\\r\\nHost: '+target+'\\r\\n\\r\\n').encode())
 r=s.recv(4096);s.close();return r.decode()
def raw(family,kind,address):
 s=socket.socket(family,kind);s.settimeout(.2)
 try:
  s.connect(address);s.send(b'x');s.recv(1);return 'BYPASS'
 except OSError:return 'blocked'
 finally:s.close()
print(json.dumps({'allowed':tunnel('11.45.52.3:8080'),
 'host':tunnel('11.45.52.4:8080'),'port':tunnel('11.45.52.3:8081'),
 'raw':[raw(socket.AF_INET,socket.SOCK_STREAM,('11.45.52.3',8080)),
 raw(socket.AF_INET,socket.SOCK_DGRAM,('11.45.52.3',8080)),
 raw(socket.AF_INET,socket.SOCK_DGRAM,('11.45.52.3',53)),
 raw(socket.AF_INET6,socket.SOCK_STREAM,('2001:4860::1',8080)),
 raw(socket.AF_INET6,socket.SOCK_DGRAM,('2001:4860::1',53))]}))''')
        assert "200" in result["allowed"]
        assert "403" in result["host"] and "403" in result["port"]
        assert result["raw"] == ["blocked"] * 5
    finally:
        session.close()
    assert docker("volume", "inspect", session.volume, check=False) == "[]"


def test_egress_broker_stops_when_host_control_dies(egress_network):
    from agentogami.adapters.egress_broker import Policy
    broker = launcher(egress_network)
    session = broker.start("agentogami-exec-" + uuid4().hex,
        Policy(("11.45.52.3:8080",), time.time() + 60))
    try:
        session.control.close()
        session.process.wait(timeout=5)
        assert docker("inspect", "--format", "{{.State.Running}}", session.name) == "false"
    finally:
        session.close()


def test_egress_task_volumes_cannot_borrow_another_tasks_policy(egress_network):
    from agentogami.adapters.egress_broker import Policy
    broker = launcher(egress_network)
    left = broker.start("agentogami-exec-" + uuid4().hex,
        Policy(("11.45.52.3:8080",), time.time() + 60))
    right = broker.start("agentogami-exec-" + uuid4().hex,
        Policy(("11.45.52.4:8080",), time.time() + 60))
    try:
        assert left.volume != right.volume
        result = probe(right, '''import socket,json,pathlib
s=socket.socket(socket.AF_UNIX);s.connect('/egress/proxy.sock')
s.sendall(b'CONNECT 11.45.52.3:8080 HTTP/1.1\\r\\nHost: 11.45.52.3:8080\\r\\n\\r\\n')
reply=s.recv(4096).decode()
try:pathlib.Path('/egress/injected').write_text('bad');writable=True
except OSError:writable=False
print(json.dumps({'reply':reply,'writable':writable,'entries':sorted(p.name for p in pathlib.Path('/egress').iterdir())}))''')
        assert "403" in result["reply"] and not result["writable"]
        assert result["entries"] == ["proxy.sock"]
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("failure", ["expired", "no-heartbeat", "broker-death"])
def test_egress_live_tunnel_closes_on_authority_lifetime_end(egress_network, failure):
    from agentogami.adapters.egress_broker import Policy
    broker = launcher(egress_network)
    session = broker.start("agentogami-exec-" + uuid4().hex,
        Policy(("11.45.52.3:8080",), time.time() + (8 if failure == "expired" else 60)))
    probe_name = "agentogami-egress-probe-" + uuid4().hex
    try:
        docker("run", "--detach", "--name", probe_name, "--pull", "never", "--network", "none",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534", "--mount", session.mount,
            "--entrypoint", "python", REAL_IMAGE, "-u", "-c", r'''import socket
s=socket.socket(socket.AF_UNIX);s.settimeout(15);s.connect('/egress/proxy.sock')
s.sendall(b'CONNECT 11.45.52.3:8080 HTTP/1.1\r\nHost: 11.45.52.3:8080\r\n\r\n')
data=b''
while b'local-proof' not in data:
 chunk=s.recv(4096)
 assert chunk,'tunnel closed before local proof'
 data+=chunk
assert b'200' in data;print('connected',flush=True)
try:
 while s.recv(4096):pass
except ConnectionResetError:pass
print('closed',flush=True)''')
        end = time.monotonic() + 10
        while "connected" not in docker("logs", probe_name):
            assert time.monotonic() < end
        if failure == "no-heartbeat":
            session.stopped.set()  # parent crash: no more lease frames, stdin remains open
            session.pump.join(timeout=2)
        elif failure == "broker-death":
            docker("kill", session.name)
        assert docker("wait", probe_name) == "0"
        assert "closed" in docker("logs", probe_name)
    finally:
        docker("rm", "--force", probe_name, check=False)
        session.close()
        assert docker("volume", "inspect", session.volume, check=False) == "[]"


def test_egress_real_dns_mixed_answers_and_numeric_rebinding(egress_network, monkeypatch):
    from agentogami.adapters.egress_broker import Policy
    # Inject only the Docker resolver fixture: no policy or broker method is
    # replaced, and all resulting network traffic stays in the internal network.
    popen = subprocess.Popen
    def resolver_fixture(argv, *args, **kwargs):
        if argv[1:2] == ["run"] and "/app/broker.py" in argv:
            argv = argv[:2] + ["--add-host", "mixed.test:11.45.52.3",
                              "--add-host", "mixed.test:127.0.0.1"] + argv[2:]
        return popen(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", resolver_fixture)
    session = launcher(egress_network).start("agentogami-exec-" + uuid4().hex,
        Policy(("mixed.test:8080",), time.time() + 60))
    try:
        result = probe(session, '''import socket,json
s=socket.socket(socket.AF_UNIX);s.connect('/egress/proxy.sock')
s.sendall(b'CONNECT mixed.test:8080 HTTP/1.1\\r\\nHost: mixed.test:8080\\r\\n\\r\\n')
print(json.dumps(s.recv(4096).decode()))''')
        assert "403" in result
        numeric = docker("exec", session.name, "python", "-B", "-c", '''import asyncio,socket,broker
calls=[]
def dns(*args):
 calls.append(args)
 return [(socket.AF_INET,socket.SOCK_STREAM,6,'',(('11.45.52.3' if len(calls)==1 else '127.0.0.1'),8080))]
socket.getaddrinfo=dns
async def go():
 r,w=await broker.dial('rebind.test',8080)
 assert await r.read(32)==b'local-proof';w.close();await w.wait_closed()
 assert len(calls)==1;print('numeric-pinned')
asyncio.run(go())''')
        assert numeric == "numeric-pinned"
    finally:
        session.close()


def test_egress_malformed_http_cannot_smuggle_an_authority(egress_network):
    from agentogami.adapters.egress_broker import Policy
    session = launcher(egress_network).start("agentogami-exec-" + uuid4().hex,
        Policy(("11.45.52.3:8080",), time.time() + 60))
    try:
        result = probe(session, r'''import socket,json
requests=[
 b'CONNECT 11.45.52.3:8080 HTTP/1.1\r\nHost: 11.45.52.3:8080\r\nHost: other.test:8080\r\n\r\n',
 b'CONNECT 11.45.52.3:8080 HTTP/1.1\r\nHost: 11.45.52.3:8080\r\nContent-Length: 1\r\n\r\nx',
 b'CONNECT 11.45.52.3:8080 HTTP/1.1\r\nHost: 11.45.52.3:8080\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n',
 b'CONNECT user@11.45.52.3:8080 HTTP/1.1\r\nHost: 11.45.52.3:8080\r\n\r\n',
 b'GET http://11.45.52.3:8080/ HTTP/1.1\r\nHost: 11.45.52.3:8080\r\n\r\n',
 b'CONNECT 11.45.52.3:8080 HTTP/1.1\r\nHost: 11.45.52.3:8080\r\nX-Flood: '+b'x'*20000]
answers=[]
for request in requests:
 s=socket.socket(socket.AF_UNIX);s.settimeout(3);s.connect('/egress/proxy.sock')
 try:
  s.sendall(request);answers.append(s.recv(4096).decode())
 except ConnectionResetError:answers.append('closed')
 finally:s.close()
print(json.dumps(answers))''')
        assert len(result) == 6 and all("403" in response or response == "closed" for response in result)
    finally:
        session.close()


@pytest.mark.parametrize("failure", ["revoked", "broker-death", "cancel", "approval-changed", "approval-hung"])
def test_egress_backend_journals_before_launch_and_revocation_retains_unknown(egress_network, tmp_path, failure):
    import asyncio
    from agentogami.adapters.egress_broker import Policy
    from agentogami.testing.db import run_async
    from test_execution_docker import backend, request, limits, REAL_DIGEST, TestJournal, PRINCIPAL
    approved = Policy(("11.45.52.3:8080",), time.time() + 60)
    class Journal(TestJournal):
        async def begin(self, principal, req, limits, name, *, network_mode, egress_policy=None):
            assert network_mode == "broker" and egress_policy == {
                "endpoints": list(approved.endpoints), "expires_at": approved.expires_at}
            self.container_name = name
            self.events.append(("begun", req.op_id))
            return "test-only-journal-" + req.op_id
    journal = Journal()
    revoked = False
    async def allow(req, principal):
        assert principal == PRINCIPAL
        if revoked:
            if failure == "approval-changed":
                return Policy(approved.endpoints, approved.expires_at + 60)
            if failure == "approval-hung":
                await asyncio.Event().wait()
            raise PermissionError("task scope revoked")
        return approved
    adapter, _, _ = backend(tmp_path, journal=journal, egress=launcher(egress_network), approve_egress=allow)
    async def scenario():
        nonlocal revoked
        task = asyncio.create_task(adapter.run(request(image_digest=REAL_DIGEST,
            egress_hosts=list(approved.endpoints), argv=["python", "-u", "-c",
            "import time;print('ready');time.sleep(60)"]), limits(wall_time_s=30)))
        end = time.monotonic() + 15
        while True:
            name = getattr(journal, "container_name", None)
            if name and "ready" in await asyncio.to_thread(docker, "logs", name, check=False):
                break
            assert time.monotonic() < end
            await asyncio.sleep(.1)
        if failure == "broker-death":
            await asyncio.to_thread(docker, "kill", name + "-egress")
        elif failure == "cancel":
            task.cancel()
        else:
            revoked = True
        with pytest.raises((PermissionError, asyncio.CancelledError, asyncio.TimeoutError)):
            await asyncio.wait_for(task, 10)
    try:
        run_async(scenario())
        assert journal.events == [("begun", "operation-a")]
        assert docker("inspect", "--type", "container", journal.container_name, check=False) == "[]"
        assert docker("inspect", "--type", "container", journal.container_name + "-egress", check=False) == "[]"
        assert docker("volume", "inspect", journal.container_name + "-egress", check=False) == "[]"
    finally:
        if hasattr(journal, "container_name"):
            docker("rm", "--force", journal.container_name, check=False)


@pytest.mark.parametrize("mismatched", [False, True])
def test_egress_recovery_reclaims_only_policy_bound_broker_and_never_finishes(egress_network, tmp_path, mismatched):
    from types import SimpleNamespace
    from datetime import datetime, timezone, timedelta
    from agentogami.adapters.egress_broker import Policy
    from agentogami.testing.db import run_async
    from test_execution_docker import backend, request, limits, REAL_DIGEST, TestJournal
    broker = launcher(egress_network)
    policy = Policy(("11.45.52.3:8080",), time.time() + 60)
    name = "agentogami-exec-" + uuid4().hex
    session = broker.start(name, policy)
    other = broker.start("agentogami-exec-" + uuid4().hex, policy)
    class Journal(TestJournal):
        async def recovery_observe(self, op_id):
            return SimpleNamespace(state="begun", result=None, container_name=name,
                request=request(image_digest=REAL_DIGEST, egress_hosts=list(policy.endpoints)),
                limits=limits(), network_mode="broker", fingerprint="no-sandbox-was-launched",
                deadline=datetime.now(timezone.utc) + timedelta(seconds=30),
                egress_policy={"endpoints": list(policy.endpoints), "expires_at": policy.expires_at + (1 if mismatched else 0)})
    async def forbidden(*args):
        raise AssertionError("recovery never grants a fresh task approval")
    journal = Journal()
    adapter, _, _ = backend(tmp_path, journal=journal, egress=broker, approve_egress=forbidden)
    try:
        assert run_async(adapter._recover("operation-a")) == ("unknown", None)
        assert journal.events == []
        assert (docker("inspect", "--type", "container", session.name, check=False) == "[]") is (not mismatched)
        assert (docker("volume", "inspect", session.volume, check=False) == "[]") is (not mismatched)
        assert other.alive()
        assert docker("volume", "inspect", other.volume, "--format", "{{.Name}}") == other.volume
    finally:
        session.close()
        other.close()


@pytest.mark.parametrize("ack", ["begin", "finish"])
def test_egress_backend_ack_loss_never_replays_launch_or_finish(egress_network, tmp_path, ack):
    from agentogami.adapters.egress_broker import Policy
    from agentogami.contracts import StateUnavailable
    from agentogami.testing.db import run_async
    from test_execution_docker import backend, request, limits, REAL_DIGEST, TestJournal
    policy = Policy(("11.45.52.3:8080",), time.time() + 60)
    class Journal(TestJournal):
        async def begin(self, principal, req, limits, name, **kwargs):
            self.container_name = name
            self.events.append("begin")
            if ack == "begin": raise StateUnavailable(commit_unknown=True)
            return "test-only-journal-" + req.op_id
        async def finish(self, principal, result):
            self.events.append("finish")
            self.finished[result.op_id] = result
            raise StateUnavailable(commit_unknown=True)
    async def allow(*args): return policy
    journal = Journal()
    adapter, _, _ = backend(tmp_path, journal=journal, egress=launcher(egress_network), approve_egress=allow)
    req = request(image_digest=REAL_DIGEST, egress_hosts=list(policy.endpoints), argv=["python", "-c",
        "import socket;s=socket.socket(socket.AF_UNIX);s.connect('/egress/proxy.sock');"
        "s.sendall(b'CONNECT 11.45.52.3:8080 HTTP/1.1\\r\\nHost: 11.45.52.3:8080\\r\\n\\r\\n');"
        "r=s.recv(4096);assert b'200' in r;print('allowed-once')"])
    if ack == "begin":
        with pytest.raises(StateUnavailable): run_async(adapter.run(req, limits()))
        assert journal.events == ["begin"]
    else:
        result = run_async(adapter.run(req, limits()))
        assert result.exit_code == 0 and result.stdout_excerpt.strip() == "allowed-once"
        assert journal.events == ["begin", "finish"]
    assert docker("inspect", "--type", "container", journal.container_name, check=False) == "[]"
    assert docker("inspect", "--type", "container", journal.container_name + "-egress", check=False) == "[]"
    assert docker("volume", "inspect", journal.container_name + "-egress", check=False) == "[]"


@pytest.mark.parametrize("authority_state", ["revoked", "changed", "current", "deadline"])
def test_egress_readiness_requires_current_execution_authority_before_worker(egress_network, tmp_path, monkeypatch, authority_state):
    import asyncio
    import threading
    from agentogami.adapters.egress_broker import Policy
    from agentogami.testing.db import run_async
    from test_execution_docker import backend, request, limits, REAL_DIGEST, REAL_IMAGE, TestJournal, PRINCIPAL

    policy = Policy(("11.45.52.3:8080",), time.time() + 60)
    entered, release, boundary = threading.Event(), threading.Event(), threading.Event()
    launches, approval_calls = [], []
    after_readiness = False
    run_task = release_watcher = None

    class Journal(TestJournal):
        async def begin(self, principal, req, execution_limits, name, **kwargs):
            self.container_name = name
            self.events.append("begin")
            self.deadline = time.monotonic() + execution_limits.wall_time_s
            return "test-only-journal-" + req.op_id

    async def authorize(req):
        if after_readiness and authority_state in {"revoked", "changed"}:
            # A concurrent monitor cannot serve as prelaunch authorization:
            # its authority lookup can remain pending while the worker runs.
            if asyncio.current_task() is not run_task:
                await release_watcher.wait()
            if authority_state == "revoked":
                raise PermissionError("execution generation revoked during readiness")
            return PRINCIPAL.model_copy(update={"subject_id": "different-requester"})
        return PRINCIPAL

    async def allow(req, principal):
        approval_calls.append(policy)
        return policy  # Egress approval deliberately survives execution revocation.

    original = subprocess.Popen

    class PausedReadiness:
        def __init__(self, stream):
            self.stream = stream
        def readline(self, size):
            line = self.stream.readline(size)
            assert line == b"ready\n"
            entered.set()
            assert release.wait(15)
            return line
        def close(self):
            self.stream.close()

    def paused_transport(argv, *args, **kwargs):
        process = original(argv, *args, **kwargs)
        if "/app/broker.py" in argv:
            process.stdout = PausedReadiness(process.stdout)
        elif argv[1:2] == ["run"] and REAL_IMAGE in argv:
            launches.append(argv)
            boundary.set()
        return process

    monkeypatch.setattr(subprocess, "Popen", paused_transport)
    journal = Journal()
    adapter, _, _ = backend(tmp_path, journal=journal, authorize=authorize,
        egress=launcher(egress_network), approve_egress=allow)
    req = request(image_digest=REAL_DIGEST, egress_hosts=list(policy.endpoints), argv=["python", "-c",
        "import socket;s=socket.socket(socket.AF_UNIX);s.connect('/egress/proxy.sock');"
        "s.sendall(b'CONNECT 11.45.52.3:8080 HTTP/1.1\\r\\nHost: 11.45.52.3:8080\\r\\n\\r\\n');"
        "r=s.recv(4096);assert b'200' in r;print('effect')"])

    async def scenario():
        nonlocal after_readiness, run_task, release_watcher
        release_watcher = asyncio.Event()
        run_task = asyncio.create_task(adapter.run(req,
            limits(wall_time_s=2 if authority_state == "deadline" else 30)))
        run_task.add_done_callback(lambda _: boundary.set())
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            after_readiness = True
            if authority_state == "deadline":
                # Advance real time to the original admission deadline while
                # the broker's actual readiness acknowledgement is retained.
                asyncio.get_running_loop().call_later(
                    max(0, journal.deadline - time.monotonic()) + .02, release.set)
            else:
                release.set()
            assert await asyncio.to_thread(boundary.wait, 10)
        finally:
            release.set()
            release_watcher.set()
        if authority_state == "current":
            result = await asyncio.wait_for(run_task, 10)
            assert result.exit_code == 0 and result.stdout_excerpt.strip() == "effect"
        else:
            with pytest.raises((PermissionError, TimeoutError)):
                await asyncio.wait_for(run_task, 10)

    run_async(scenario())
    assert approval_calls and all(approved is policy for approved in approval_calls)
    if authority_state == "current":
        assert len(launches) == 1 and journal.events == ["begin", ("finished", "operation-a")]
        assert "accepted" in docker("logs", egress_network + "-server")
    else:
        assert launches == [], "invalid execution authority reached the sandbox worker"
        assert "accepted" not in docker("logs", egress_network + "-server")
        assert journal.events == ["begin"] and journal.finished == {}
    assert list(tmp_path.iterdir()) == []
    assert docker("inspect", "--type", "container", journal.container_name, check=False) == "[]"
    assert docker("inspect", "--type", "container", journal.container_name + "-egress", check=False) == "[]"
    assert docker("volume", "inspect", journal.container_name + "-egress", check=False) == "[]"


def test_egress_cancel_during_queued_readiness_retains_worker_until_owned_cleanup(egress_network, tmp_path, monkeypatch):
    import asyncio
    import threading
    from agentogami.adapters.egress_broker import Policy
    from agentogami.testing.db import run_async
    from test_execution_docker import backend, request, limits, REAL_DIGEST, TestJournal
    policy = Policy(("11.45.52.3:8080",), time.time() + 60)
    class Journal(TestJournal):
        async def begin(self, principal, req, limits, name, **kwargs):
            self.container_name = name
            self.events.append("begin")
            return "test-only-journal-" + req.op_id
    async def allow(*args): return policy
    entered, release = threading.Event(), threading.Event()
    original = subprocess.Popen
    def paused_transport(argv, *args, **kwargs):
        if "/app/broker.py" in argv:
            entered.set()
            assert release.wait(10)
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", paused_transport)
    journal = Journal()
    adapter, _, _ = backend(tmp_path, journal=journal, egress=launcher(egress_network), approve_egress=allow)
    async def scenario():
        task = asyncio.create_task(adapter.run(request(image_digest=REAL_DIGEST,
            egress_hosts=list(policy.endpoints)), limits()))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError): await task
    run_async(scenario())
    assert journal.events == ["begin"] and list(tmp_path.iterdir()) == []
    for kind, name in (("container", journal.container_name), ("container", journal.container_name + "-egress")):
        assert docker("inspect", "--type", kind, name, check=False) == "[]"
    assert docker("volume", "inspect", journal.container_name + "-egress", check=False) == "[]"


@pytest.mark.parametrize('revoke', [False, True])
def test_egress_monitor_remains_active_during_supervised_output_promotion(egress_network, tmp_path, revoke):
    import asyncio
    from agentogami.adapters.egress_broker import Policy
    from agentogami.testing.db import run_async
    from test_execution_docker import TestJournal, REAL_DIGEST, request, limits
    from test_sandbox_runner import runner

    policy = Policy(('11.45.52.3:8080',), time.time() + 60)
    revoked = False
    checked = asyncio.Event()
    class Journal(TestJournal):
        async def begin(self, principal, req, execution_limits, name, *, network_mode, egress_policy=None):
            assert network_mode == 'broker' and egress_policy == {
                'endpoints': list(policy.endpoints), 'expires_at': policy.expires_at}
            self.container_name = name
            self.events.append(('begun', req.op_id))
            return 'test-only-journal-' + req.op_id
    journal = Journal()
    async def allow(req, principal):
        if revoked:
            checked.set()
            raise PermissionError('scope revoked during actual output promotion')
        return policy
    adapter, _, artifacts = runner(tmp_path, journal=journal,
        egress=launcher(egress_network), approve_egress=allow)
    original = adapter._promote
    async def promote(principal, req, outputs, scratch):
        nonlocal revoked
        assert any(b'captured-output' in data for data in outputs.values())
        refs = await original(principal, req, outputs, scratch)
        if revoke:
            revoked = True
            await asyncio.wait_for(checked.wait(), 8)
        return refs
    adapter._promote = promote
    async def scenario():
        invocation = adapter.run(request(image_digest=REAL_DIGEST, egress_hosts=list(policy.endpoints),
            argv=('python', '-c', "print('captured-output')")), limits(wall_time_s=30))
        if revoke:
            with pytest.raises(PermissionError, match='scope revoked'):
                await invocation
            assert checked.is_set() and journal.finished == {}
            assert journal.events == [('begun', 'operation-a')]
        else:
            result = await invocation
            assert result.exit_code == 0 and result.stdout_excerpt == 'captured-output\n'
            assert len(result.scratch_files) == 2 and journal.finished[result.op_id] == result
            refs = {item.path.rsplit('/', 1)[-1]: item.ref for item in result.scratch_files}
            assert await artifacts.open(refs['stdout.txt']) == b'captured-output\n'
    try:
        run_async(scenario())
        assert docker('inspect', '--type', 'container', journal.container_name, check=False) == '[]'
        assert docker('inspect', '--type', 'container', journal.container_name+'-egress', check=False) == '[]'
        assert docker('volume', 'inspect', journal.container_name+'-egress', check=False) == '[]'
    finally:
        if hasattr(journal, 'container_name'):
            docker('rm', '--force', journal.container_name, check=False)
