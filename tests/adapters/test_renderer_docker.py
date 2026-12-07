"""04.85 actual fixed worker + renderer broker, entirely local internal network."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from uuid import uuid4

import pytest

from agentogami.testing.db import run_async

pytestmark = pytest.mark.docker


def docker(*args, check=True):
    return subprocess.run(["docker", *args], stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=20, check=check).stdout.strip()


@pytest.mark.parametrize("mode", ["rendered", "revoked", "cancelled"])
def test_renderer_real_host_authorizes_each_exact_resource_origin_and_revokes_job(mode):
    assert importlib.util.find_spec("agentogami.adapters.renderer") is not None, (
        "04.85 requires fixed renderer lifecycle and revocation without arbitrary EXECUTE")
    from agentogami.adapters.renderer import DockerRenderer
    from agentogami.adapters.renderer_egress import RendererEgress
    from agentogami.adapters.renderer_policy import RenderOutcomeUnknown, RenderCancelledUnknown
    image = os.environ["AGENTOGAMI_TEST_RENDERER_IMAGE"]
    broker_image = os.environ["AGENTOGAMI_TEST_RENDERER_BROKER_IMAGE"]
    identity = "agentogami-renderer-test-"+uuid4().hex
    network, server = identity, identity+"-origin"
    docker("network", "create", "--internal", "--subnet", "11.45.85.0/24", network)
    try:
        docker("run", "--detach", "--pull", "never", "--name", server, "--network", network,
            "--ip", "11.45.85.3", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534", "--entrypoint", "python3", image, "-B", "-u", "-c",
            "import asyncio\n"
            "async def serve(r,w):\n"
            " try:\n"
            "  request=await r.readuntil(b'\\r\\n\\r\\n');path=request.split(b' ')[1];print(path.decode(),flush=True)\n"
            "  if path==b'/app.js':body=b\"document.getElementById('root').textContent='rendered words'\";typ='application/javascript'\n"
            "  else:body=b\"<div id='root'></div><script src='http://11.45.85.3:8081/app.js'></script>\";typ='text/html'\n"
            "  w.write(('HTTP/1.1 200 OK\\r\\nContent-Type: '+typ+'\\r\\nContent-Length: '+str(len(body))+'\\r\\nConnection: close\\r\\n\\r\\n').encode()+body);await w.drain()\n"
            " finally:w.close();await w.wait_closed()\n"
            "async def main():\n"
            " a=await asyncio.start_server(serve,'0.0.0.0',8080);b=await asyncio.start_server(serve,'0.0.0.0',8081);print('ready',flush=True)\n"
            " await asyncio.Event().wait()\n"
            "asyncio.run(main())")
        end = time.monotonic()+10
        while "ready" not in docker("logs", server):
            assert time.monotonic() < end
        async def scenario():
            calls = []
            async def current():
                calls.append(time.monotonic())
                if mode == "revoked" and "/app.js" in await asyncio.to_thread(docker, "logs", server):
                    raise PermissionError("current authenticated job authority revoked")
            adapter = DockerRenderer(image=image, egress=RendererEgress(image=broker_image, network=network))
            bound = adapter.bind(documents=("http://11.45.85.3:8080/chosen",), current=current,
                stop=asyncio.Event(), job_id=uuid4().hex, owner_id="1"*64, generation=0)
            if mode == "cancelled":
                task = asyncio.create_task(bound.render("http://11.45.85.3:8080/chosen", before_request=lambda url: None))
                deadline = time.monotonic()+20
                while "/app.js" not in await asyncio.to_thread(docker, "logs", server):
                    assert time.monotonic() < deadline
                    await asyncio.sleep(.01)
                task.cancel()
                with pytest.raises(RenderCancelledUnknown):
                    await task
            elif mode == "revoked":
                with pytest.raises(RenderOutcomeUnknown):
                    await bound.render("http://11.45.85.3:8080/chosen", before_request=lambda url: None)
            else:
                result = await bound.render("http://11.45.85.3:8080/chosen", before_request=lambda url: None)
                assert "rendered words" in result["html"]
            assert len(calls) >= 3
        run_async(scenario())
        assert "/unticked" not in docker("logs", server)
        assert docker("ps", "--all", "--filter", "label=agentogami.renderer=1", "--format", "{{.Names}}") == ""
    finally:
        docker("rm", "--force", server, check=False)
        docker("network", "rm", network, check=False)


@pytest.mark.parametrize("phase", ["worker", "broker", "volume"])
def test_renderer_orphan_cleanup_requires_fence_and_preserves_other_job_resources(phase):
    from agentogami.adapters.renderer import DockerRenderer, renderer_argv
    assert hasattr(DockerRenderer, "_recover_job"), "04.85 needs fenced orphan cleanup without result invention or relaunch"
    from agentogami.adapters.renderer_egress import RendererEgress
    assert hasattr(RendererEgress, "for_job"), "startup broker/volume resources need immutable scoped job labels"
    from agentogami.adapters.egress_broker import Policy
    image = os.environ["AGENTOGAMI_TEST_RENDERER_IMAGE"]
    egress = RendererEgress(image=os.environ["AGENTOGAMI_TEST_RENDERER_BROKER_IMAGE"])
    adapter = DockerRenderer(image=image, egress=egress)
    owned, foreign = "agentogami-exec-"+uuid4().hex, "agentogami-exec-"+uuid4().hex
    job, other = uuid4().hex, uuid4().hex
    sessions = []
    try:
        for name, identity in ((owned, job), (foreign, other)):
            session = egress.for_job(identity, owner_id="1"*64, generation=0).start(name, Policy(("example.test:443",), time.time()+30))
            sessions.append(session)
            if name == foreign or phase == "worker":
                args = renderer_argv(name=name, image=image, mount=session.mount, job_id=identity, owner_id="1"*64, generation=0)
                args[1] = "create"
                docker(*args[1:])
            elif phase == "volume":
                docker("rm", "--force", name+"-egress")
        async def denied():
            raise PermissionError("recovery fence denied")
        async def current():
            pass
        async def scenario():
            with pytest.raises(PermissionError):
                await adapter._recover_job(job, owner_id="1"*64, generation=0, authorize=denied)
            await adapter._recover_job(job, owner_id="2"*64, generation=0, authorize=current)
            assert docker("volume", "inspect", owned+"-egress", "--format", "{{.Name}}")
            calls = []
            async def lost_fence():
                calls.append(1)
                if len(calls) > 1:
                    raise PermissionError("new host owns the recovery generation")
            with pytest.raises(PermissionError):
                await adapter._recover_job(job, owner_id="1"*64, generation=0, authorize=lost_fence)
            assert docker("volume", "inspect", owned+"-egress", "--format", "{{.Name}}")
            await adapter._recover_job(job, owner_id="1"*64, generation=0, authorize=current)
            assert docker("ps", "--all", "--filter", "name="+owned, "--format", "{{.Names}}") == ""
            assert docker("inspect", foreign, "--format", "{{.Name}}")
            assert docker("volume", "inspect", owned+"-egress", check=False) == "[]"
        run_async(scenario())
    finally:
        for name in (owned, foreign):
            docker("rm", "--force", name, check=False)
        for session in sessions:
            session.close()


def test_renderer_revocation_closes_active_tunnel_before_stalled_owned_cleanup(monkeypatch):
    from agentogami.adapters import renderer as api
    from agentogami.adapters.renderer_egress import RendererEgress
    from agentogami.adapters.renderer_policy import RenderOutcomeUnknown
    image = os.environ["AGENTOGAMI_TEST_RENDERER_IMAGE"]
    identity = "agentogami-renderer-stream-"+uuid4().hex
    network, server = identity, identity+"-origin"
    entered, release = threading.Event(), threading.Event()
    owned = []
    original_remove = api._remove_container
    def stalled_remove(engine, name):
        owned.append(name)
        entered.set()
        assert release.wait(12), "test must release only its owned cleanup"
        return original_remove(engine, name)
    monkeypatch.setattr(api, "_remove_container", stalled_remove)
    docker("network", "create", "--internal", "--subnet", "11.45.86.0/24", network)
    try:
        docker("run", "--detach", "--pull", "never", "--name", server, "--network", network,
            "--ip", "11.45.86.3", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534", "--entrypoint", "python3", image, "-B", "-u", "-c",
            "import asyncio\n"
            "async def serve(r,w):\n"
            " try:\n"
            "  request=await r.readuntil(b'\\r\\n\\r\\n');path=request.split(b' ')[1]\n"
            "  if path==b'/stream.js':\n"
            "   w.write(b'HTTP/1.1 200 OK\\r\\nContent-Type: application/javascript\\r\\nTransfer-Encoding: chunked\\r\\n\\r\\n');await w.drain()\n"
            "   for n in range(500):\n"
            "    if r.at_eof():print('stream-closed',flush=True);break\n"
            "    body=b'//'+b'x'*1020+b'\\n';w.write(('%x\\r\\n'%len(body)).encode()+body+b'\\r\\n');await w.drain();print('stream:'+str(n),flush=True);await asyncio.sleep(.05)\n"
            "  else:\n"
            "   body=b'<script src=\"/stream.js\"></script>';w.write(('HTTP/1.1 200 OK\\r\\nContent-Length: '+str(len(body))+'\\r\\n\\r\\n').encode()+body);await w.drain()\n"
            " except (ConnectionError,BrokenPipeError):print('stream-closed',flush=True)\n"
            " finally:w.close()\n"
            "async def main():\n"
            " await asyncio.start_server(serve,'0.0.0.0',8080);print('ready',flush=True);await asyncio.Event().wait()\n"
            "asyncio.run(main())")
        end = time.monotonic()+10
        while "ready" not in docker("logs", server):
            assert time.monotonic() < end
        async def scenario():
            async def current():
                if "stream:3" in await asyncio.to_thread(docker, "logs", server):
                    raise PermissionError("revoke active authenticated renderer job")
            adapter = api.DockerRenderer(image=image, egress=RendererEgress(
                image=os.environ["AGENTOGAMI_TEST_RENDERER_BROKER_IMAGE"], network=network))
            url = "http://11.45.86.3:8080/chosen"
            bound = adapter.bind(documents=(url,), current=current, stop=asyncio.Event(),
                job_id=uuid4().hex, owner_id="1"*64, generation=0)
            task = asyncio.create_task(bound.render(url, before_request=lambda url: None))
            try:
                end = time.monotonic()+20
                while not entered.is_set():
                    assert time.monotonic() < end
                    await asyncio.sleep(.01)
                assert "stream:3" in await asyncio.to_thread(docker, "logs", server), "prove a live response before revocation"
                # The broker's one-second lease must expire while Docker rm is still stalled.
                end = time.monotonic()+2.5
                while "stream-closed" not in await asyncio.to_thread(docker, "logs", server):
                    assert time.monotonic() < end, "active tunnel survived revocation during owned cleanup"
                    await asyncio.sleep(.05)
                assert not task.done() and not release.is_set(), "cleanup remains retained"
                assert await asyncio.to_thread(docker, "inspect", owned[0], "--format", "{{.State.Running}}") == "true"
                snapshot = await asyncio.to_thread(docker, "logs", server)
                await asyncio.sleep(.3)
                assert await asyncio.to_thread(docker, "logs", server) == snapshot
            finally:
                release.set()
                with pytest.raises(RenderOutcomeUnknown):
                    await task
        run_async(scenario())
    finally:
        release.set()
        for name in owned:
            docker("rm", "--force", name, name+"-egress", check=False)
            docker("volume", "rm", name+"-egress", check=False)
        docker("rm", "--force", server, check=False)
        docker("network", "rm", network, check=False)


def test_renderer_configuration_reads_a_local_image_whose_config_has_no_volumes_key():
    """Docker's containerd store omits Config.Volumes from a locally built image; that is still no volume."""
    from agentogami.adapters.renderer import DockerRenderer
    from agentogami.adapters.renderer_egress import RendererEgress
    tag = "agentogami-test-renderer-novolumes:" + uuid4().hex
    built = subprocess.run(["docker", "build", "--quiet", "--tag", tag, "-"], input=b"FROM scratch\nLABEL a=b\n",
        capture_output=True, timeout=60)
    assert built.returncode == 0, built.stderr
    try:
        image = docker("image", "inspect", tag, "--format", "{{.Id}}")
        DockerRenderer(image=image, egress=RendererEgress(image=image))._check_configuration()
    finally:
        docker("rmi", "--force", tag, check=False)
