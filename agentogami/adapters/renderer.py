"""04.85 / D192 / I7,I14: authenticated host-owned fixed renderer lifecycle.

No EXECUTE grant, model code, caller headers, credentials, host binds or ambient
environment enter the worker. Only the scoped host may acknowledge exact new
resource endpoints through its separate broker control. No browser rerun/retry.
"""
import asyncio
from dataclasses import dataclass
import json
import queue
import re
import subprocess
import threading
import time
from typing import Awaitable, Callable
from uuid import uuid4

from agentogami.adapters.egress_broker import Policy
from agentogami.adapters.execution import (_process_env, _remove_container, _retained_worker,
    validate_docker_configuration)
from agentogami.adapters.renderer_policy import (RenderPolicy, RenderOutcomeUnknown,
    RenderCancelledUnknown, endpoint)


def validate_renderer_configuration(engine, metadata, digest):
    if metadata.get("id") != digest:
        raise ValueError("renderer image differs from operator-pinned local identity")
    validate_docker_configuration(engine, {"os": metadata.get("os"), "volumes": metadata.get("volumes"),
        "digests": ["renderer@"+digest]}, digest)


def renderer_argv(*, name, image, mount, job_id, owner_id, generation, docker="docker"):
    if (not re.fullmatch(r"agentogami-exec-[0-9a-f]{32}", name)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
            or not re.fullmatch(r"[0-9a-f]{32}", job_id)
            or not re.fullmatch(r"[0-9a-f]{64}", owner_id) or type(generation) is not int or generation < 0
            or mount != f"type=volume,src={name}-egress,dst=/egress,readonly"):
        raise ValueError("invalid fixed renderer identity")
    
    # fixed image/entrypoint, stdin policy, no workspace/artifact/code mount.
    return [docker, "run", "--interactive", "--name", name, "--pull", "never", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
        "--network", "none", "--ipc", "none", "--memory", "1073741824", "--memory-swap", "1073741824",
        "--pids-limit", "128", "--cpus", "1", "--tmpfs", "/scratch:rw,nosuid,nodev,size=134217728,mode=1777",
        "--mount", mount, "--log-driver", "none", "--label", "agentogami.renderer=1",
        "--label", "agentogami.renderer.job="+job_id, "--label", "agentogami.renderer.owner="+owner_id,
        "--label", "agentogami.renderer.generation="+str(generation), "--entrypoint", "python3", image,
        "-B", "-u", "-m", "agentogami.adapters.renderer_worker"]


class DockerRenderer:
    """Operator-configured fixed image and renderer-only egress; two workers/host.

    current is a trusted host closure bound to the admitted tenant/run/generation,
    client selection, policy revision, permissions and cancellation. It is checked
    before launch, each grant, every100ms and after result, with a1s timeout.
    """
    def __init__(self, *, image, egress, docker="docker"):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError("renderer requires an operator-pinned image")
        from agentogami.adapters.renderer_egress import RendererEgress
        if not isinstance(egress, RendererEgress):
            raise ValueError("renderer requires its separate trusted control protocol")
        if egress.docker != docker:
            raise ValueError("renderer and private broker require the same Docker engine")
        self.image, self.egress, self.docker = image, egress, docker
        self._slots = asyncio.Semaphore(2)

    def _check_configuration(self):
        engine = json.loads(self.egress._command("info", "--format", '{"os":{{json .OSType}},"memory":{{json .MemoryLimit}},"swap":{{json .SwapLimit}},"cpu_quota":{{json .CPUCfsQuota}},"cpu_period":{{json .CPUCfsPeriod}},"pids":{{json .PidsLimit}}}'))
        image = json.loads(self.egress._command("image", "inspect", self.image, "--format",
            # `index`: with `.Id` Docker renders the raw JSON, which omits Volumes for a locally built image.
            '{"id":{{json .Id}},"os":{{json .Os}},"volumes":{{json (index .Config "Volumes")}}}'))
        validate_renderer_configuration(engine, image, self.image)

    def bind(self, *, documents, current: Callable[[], Awaitable[None]], stop, job_id, owner_id, generation):
        if (not callable(current) or not re.fullmatch(r"[0-9a-f]{32}", job_id)
                or not re.fullmatch(r"[0-9a-f]{64}", owner_id) or type(generation) is not int or generation < 0):
            raise ValueError("renderer requires current authenticated job authority")
        return _BoundRenderer(self, tuple(documents), current, stop, job_id, owner_id, generation)

    async def _recover_job(self, job_id, *, owner_id, generation, authorize: Callable[[], Awaitable[None]]):
        """Fenced host cleanup only; absence never proves a result or permits replay.

        authorize must prove the stored job's tenant/owner and current recovery
        generation on the trusted host. A job id or a Docker label is not a grant.
        No result is invented and no worker/broker is launched by this method.
        """
        if (not re.fullmatch(r"[0-9a-f]{32}", job_id) or not callable(authorize)
                or not re.fullmatch(r"[0-9a-f]{64}", owner_id) or type(generation) is not int or generation < 0):
            raise ValueError("renderer recovery requires scoped host authority")
        await asyncio.wait_for(authorize(), 1)
        workers, brokers, volumes = await asyncio.to_thread(self._inspect_orphans, job_id, owner_id, generation)
        for identifier in workers+brokers:
            await asyncio.wait_for(authorize(), 1)
            await _retained_worker(asyncio.create_task(asyncio.to_thread(_remove_container, self.docker, identifier)))
        for name, observed in volumes:
            await asyncio.wait_for(authorize(), 1)
            def remove_volume():
                if self._inspect_volume(name) != observed:
                    raise PermissionError("renderer recovery volume was replaced")
                self.egress._command("volume", "rm", name)
            await _retained_worker(asyncio.create_task(asyncio.to_thread(remove_volume)))

    def _inspect_volume(self, name):
        return json.loads(self.egress._command("volume", "inspect", name, "--format",
            '{"labels":{{json .Labels}},"driver":{{json .Driver}},"options":{{json .Options}},"created":{{json .CreatedAt}}}'))

    def _inspect_orphans(self, job_id, owner_id, generation):
        filters = ("--filter", "label=agentogami.renderer.job="+job_id,
            "--filter", "label=agentogami.renderer.owner="+owner_id,
            "--filter", "label=agentogami.renderer.generation="+str(generation))
        workers, brokers, volumes = [], [], []
        expected = {"agentogami.renderer.job": job_id, "agentogami.renderer.owner": owner_id,
            "agentogami.renderer.generation": str(generation)}
        def scoped(labels):
            return isinstance(labels, dict) and all(labels.get(k) == v for k, v in expected.items())
        for kind, found in (("worker", workers), ("broker", brokers)):
            marker = "agentogami.renderer=1" if kind == "worker" else "agentogami.renderer.broker=1"
            ids = self.egress._command("ps", "--all", "--no-trunc", "--quiet", "--filter", "label="+marker, *filters).decode().split()
            for identifier in ids:
                row = self._inspect_container(identifier)
                name = row["name"].lstrip("/")
                expected_name = r"agentogami-exec-[0-9a-f]{32}" + ("-egress" if kind == "broker" else "")
                if (not re.fullmatch(r"[0-9a-f]{64}", identifier) or row["id"] != identifier
                        or not re.fullmatch(expected_name, name) or not scoped(row["labels"])
                        or row["image"] != (self.image if kind == "worker" else self.egress.image)
                        or row["network"] != ("none" if kind == "worker" else self.egress.network)
                        or row["readonly"] is not True):
                    raise PermissionError("renderer recovery container differs from its fenced job")
                mount_name = name+"-egress" if kind == "worker" else name
                mounts = [m for m in row["mounts"] if m["Destination"] == "/egress"]
                if (len(mounts) != 1 or mounts[0].get("Type") != "volume" or mounts[0].get("Name") != mount_name
                        or mounts[0].get("RW") is not (kind == "broker")
                        or any(m["Destination"] != "/egress" and not (m.get("Type") == "tmpfs" and m["Destination"] == "/scratch") for m in row["mounts"])):
                    raise PermissionError("renderer recovery mount ownership differs")
                found.append(identifier)
        names = self.egress._command("volume", "ls", "--quiet", "--filter", "label=agentogami.renderer.broker=1", *filters).decode().split()
        for name in names:
            row = self._inspect_volume(name)
            if (not re.fullmatch(r"agentogami-exec-[0-9a-f]{32}-egress", name) or not scoped(row["labels"])
                    or row["driver"] != "local" or row["options"] not in (None, {})
                    or not re.fullmatch(r"[0-9a-f]{64}", row["labels"].get("agentogami.egress.policy", ""))):
                raise PermissionError("renderer recovery volume differs from its fenced job")
            volumes.append((name, row))
        return workers, brokers, volumes

    def _inspect_container(self, identifier):
        fmt = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Config.Image}},'
            '"network":{{json .HostConfig.NetworkMode}},"readonly":{{json .HostConfig.ReadonlyRootfs}},'
            '"labels":{{json .Config.Labels}},"mounts":{{json .Mounts}}}')
        return json.loads(self.egress._command("inspect", "--type", "container", identifier, "--format", fmt))

@dataclass(frozen=True)
class _BoundRenderer:
    owner: DockerRenderer
    documents: tuple[str, ...]
    current: Callable[[], Awaitable[None]]
    stop: object
    job_id: str
    owner_id: str
    generation: int

    async def render(self, url, *, before_request):
        async with self.owner._slots:
            return await self._render(url, before_request)

    async def _render(self, url, before_request):
        policy = RenderPolicy(self.documents, (), time.time()+30, public_resources=True)
        url = policy.authorize(url, document=True)
        before_request(url)
        name, holder = "agentogami-exec-"+uuid4().hex, {}
        messages, halted = queue.Queue(maxsize=1), threading.Event()
        launched, sequence = False, 0
        deadline = time.monotonic()+30

        async def current():
            if self.stop.is_set() or time.monotonic() >= deadline:
                raise PermissionError("renderer authority stopped or expired")
            await asyncio.wait_for(self.current(), 1)

        def start_broker():
            holder["session"] = self.owner.egress.for_job(self.job_id, owner_id=self.owner_id,
                generation=self.generation).start(name, Policy(policy.endpoints, policy.expires_at))
            return holder["session"]

        def start_worker(session):
            process = subprocess.Popen(renderer_argv(name=name, image=self.owner.image,
                mount=session.mount, job_id=self.job_id, owner_id=self.owner_id,
                generation=self.generation, docker=self.owner.docker), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_process_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            holder["process"] = process
            def read():
                try:
                    while not halted.is_set():
                        line = process.stdout.readline(1024*1024+1)
                        if not line:
                            break
                        while not halted.is_set():
                            try:
                                messages.put(line, timeout=.05)
                                break
                            except queue.Full:
                                continue
                finally:
                    holder["reader_done"] = True
            reader = threading.Thread(target=read, daemon=True)
            holder["reader"] = reader
            reader.start()
            process.stdin.write((json.dumps({"url": url, "documents": policy.documents,
                "resources": [], "public_resources": True, "expires_at": policy.expires_at})+"\n").encode())
            process.stdin.flush()
            return process

        def cleanup_owned():
            halted.set()
            try:
                try:
                    if "session" in holder:
                        holder["session"].revoke()
                finally:
                    _remove_container(self.owner.docker, name)
            finally:
                process = holder.get("process")
                try:
                    if process is not None:
                        if process.stdin and not process.stdin.closed:
                            try:
                                process.stdin.close()
                            except OSError:
                                pass
                        process.wait(timeout=10)
                        holder["reader"].join(timeout=2)
                        process.stdout.close()
                finally:
                    if "session" in holder:
                        holder["session"].close()

        def cleanup():
            # Return ordinary teardown failures so retained ownership cannot lose
            # an in-flight cancellation when retrieving the worker's exception.
            try:
                cleanup_owned()
            except Exception as error:
                return error

        pending = None
        try:
            await current()
            await asyncio.to_thread(self.owner._check_configuration)
            await current()
            session = await _retained_worker(asyncio.create_task(asyncio.to_thread(start_broker)))
            await current()
            launched = True  # launch outcome can be unknown even if Docker CLI fails
            process = await _retained_worker(asyncio.create_task(asyncio.to_thread(start_worker, session)))
            checked = 0
            while True:
                if time.monotonic()-checked >= .1:
                    await current()
                    if not session.alive():
                        raise PermissionError("renderer broker stopped")
                    checked = time.monotonic()
                try:
                    line = messages.get_nowait()
                except queue.Empty:
                    if holder.get("reader_done"):
                        raise RuntimeError("renderer result unacknowledged")
                    await asyncio.sleep(.01)
                    continue
                if len(line) > 1024*1024:
                    raise ValueError("renderer output limit exceeded")
                value = json.loads(line)
                if type(value) is dict and set(value) == {"authorize", "method", "document", "sequence"}:
                    if (type(value["sequence"]) is not int or value["sequence"] != sequence+1 or sequence >= 256
                            or type(value["document"]) is not bool or value["method"] not in {"GET", "HEAD"}):
                        raise ValueError("invalid renderer resource grant")
                    target = policy.authorize(value["authorize"], document=value["document"])
                    if value["document"]:
                        before_request(target)
                    await current()
                    await asyncio.to_thread(session.extend, endpoint(target))
                    await current()
                    sequence += 1
                    def acknowledge():
                        process.stdin.write((json.dumps({"authorized": sequence})+"\n").encode())
                        process.stdin.flush()
                    await asyncio.to_thread(acknowledge)
                    continue
                if type(value) is not dict or set(value) != {"url", "html"} or type(value["html"]) is not str:
                    raise ValueError("invalid renderer result")
                value["url"] = policy.authorize(value["url"], document=True)
                before_request(value["url"])
                await current()
                return value
        except asyncio.CancelledError as error:
            pending = (RenderCancelledUnknown() if launched and not isinstance(error, RenderCancelledUnknown) else error)
            raise pending from None
        except Exception as error:
            pending = (RenderOutcomeUnknown("Launched renderer outcome is unacknowledged")
                if launched and not isinstance(error, RenderOutcomeUnknown) else error)
            raise pending from None
        except BaseException as error:
            pending = error
            raise
        finally:
            # Revoke the private lease before queuing potentially slow Docker
            # cleanup. The broker then closes existing tunnels within its lease.
            if "session" in holder:
                holder["session"].stopped.set()
            cleanup_error = None
            try:
                cleanup_error = await _retained_worker(asyncio.create_task(asyncio.to_thread(cleanup)))
            except asyncio.CancelledError:
                if pending is None or isinstance(pending, Exception):
                    if launched:
                        raise RenderCancelledUnknown() from None
                    raise
                # Preserve an earlier cancellation or other BaseException.
            except Exception as error:
                cleanup_error = error
            if cleanup_error is not None and pending is None:
                if launched:
                    raise RenderOutcomeUnknown("Launched renderer cleanup is unacknowledged") from None
                raise cleanup_error
