"""Isolated Docker execution; the host supplies scoped artifacts and journal ports.

The sandbox has no network route; optional 04.52 egress uses a confined broker.
The injected journal owns durable, scoped operation admission (04.51).
"""
from __future__ import annotations

from pathlib import Path
from pathlib import PurePosixPath, PureWindowsPath
import asyncio
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Awaitable, Callable, Mapping, Protocol
from uuid import uuid4

from agentogami.contracts import (AuthorityWidening, ExecFile, ExecLimits, ExecRequest, ExecResult, ExecutionBusy,
    GovernanceBypass, GuardViolation, Principal, StaleGeneration, StateUnavailable)
from agentogami.kernel.dispatch.cancellation import cancellation_reader
from agentogami.adapters.egress_broker import Policy, authority
from agentogami.adapters.sandbox_admission import SandboxAdmission


# The kernel's own run-deciding errors (dispatch's capability.py:_PASS_THROUGH, the part contracts defines). A trusted
# authority or a journal raises them to end or steer the run, so they are never turned into "not started".
_RUN_DECIDING = (GuardViolation, GovernanceBypass, StaleGeneration, StateUnavailable, AuthorityWidening)


class ExecutionNotStarted(ExecutionBusy):
    """The backend refused or failed before the launch intent was journaled (H2-03): nothing was staged for
    a container, journaled or started, so dispatch reports a failure with no effect, never an uncertain operation.
    A subclass of `ExecutionBusy`, which the kernel already maps to that outcome (contracts is not changed); its
    `model_reason` is what the model reads, and the cause (`__cause__`, `str`) stays for the operator's log.
    After `journal.begin` a failure is not this class: the journal and the recovery rule decide it. Neither is a
    run-deciding error of the kernel (`_RUN_DECIDING`), which passes through as itself."""
    model_reason = ("The sandbox could not start, so nothing ran. Try the call again shortly; if it keeps "
                    "failing, tell the person.")


class ManifestRefused(ExecutionNotStarted):
    """The run's files cannot be staged as they are (past the host's byte ceiling, or a path the sandbox cannot stage): the
    same files are refused on every retry, so this is not a start failure that may pass. Raised before anything is read,
    staged or journaled (a proven non-effect, as its base). Its text names the limit or the path and what to change, and is
    both what the model reads and the operator's log line: paths of the task's own files and sizes, no host path, no
    content. Live run par-s2-p14-0202 (2026-11-26): the model read "try again shortly" ten times."""
    def __init__(self, reason: str):
        super().__init__(reason)
        self.model_reason = reason


_NOT_AGAIN = "Calling again unchanged will not help:"


class _Journal(Protocol):
    """Host-scoped 04.51 port; no caller authority may be inferred from op_id.

    begin acknowledges a NEW durable launch intent before returning its stable
    reference. An existing/unresolved intent or lost acknowledgement must raise;
    returning its reference is never permission to launch again. The journal
    records the exact request, limits, container name and optional broker policy.
    finish and result are bound to the same trusted host scope, including recovery.
    """
    async def begin(self, principal: Principal, request: ExecRequest, limits: ExecLimits,
                    container_name: str, *, network_mode: str, egress_policy=None) -> str: ...
    async def finish(self, principal: Principal, result: ExecResult) -> None: ...
    async def result(self, op_id: str) -> ExecResult | None: ...


class DockerExecutionBackend:
    """Only isolated execution; scoped authority and durable journal are injected.

    No local mode, image pull, ambient egress, secret mount, Docker socket, arbitrary
    options, or environment forwarding exists. The host must provide every
    configuration value; this adapter does not supply weaker fallback limits.
    Scratch is disposable and not exported by 04.50 (04.53 owns result artifacts).
    Supported scratch quotas are zero or whole MiB, matching the legacy runner.
    Supported Docker Linux page sizes divide a MiB; arbitrary byte quotas are
    refused so tmpfs never silently rounds the accepted quota upwards.

    authorize must be a trusted host closure checking current admitted EXECUTE
    ownership, generation and policy; returning a model-supplied identity is not
    authorization. read_blob and all journal callbacks are bound to that scope.

    admission caps the live executions (global, per tenant, bounded FIFO queue;
    adapters/sandbox_admission.py). A run takes its lease before it stages anything
    and gives it back on every exit; queue time is spent from the wall-time deadline.
    The host that builds backends per run must pass ONE shared admission: the
    default built here belongs to this backend alone. In memory, per process.
    """
    def __init__(self, *, approved_images: Mapping[str, str],
                 authorize: Callable[[ExecRequest], Awaitable[Principal]],
                 read_blob: Callable[[Principal, ExecFile], Awaitable[bytes]],
                 journal: _Journal, staging_root: Path, manifest_limit_bytes: int,
                 docker: str = "docker", runtime: str | None = None,
                 egress=None, approve_egress=None, admission: SandboxAdmission | None = None):
        if not approved_images or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", k)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@" + re.escape(k), v)
                for k, v in approved_images.items()):
            raise ValueError("execution requires approved pinned images")
        if not callable(authorize) or not callable(read_blob) or any(
                not callable(getattr(journal, method, None)) for method in ("begin", "finish", "result")):
            raise ValueError("execution requires scoped authority, artifacts and journal")
        if type(manifest_limit_bytes) is not int or manifest_limit_bytes < 1:
            raise ValueError("execution requires a manifest byte ceiling")
        self._images = dict(approved_images)
        self._authorize, self._read_blob, self._journal = authorize, read_blob, journal
        self._root = Path(staging_root).resolve(strict=True)
        if not self._root.is_dir():
            raise ValueError("execution requires a staging directory")
        self._manifest_limit = manifest_limit_bytes
        self._docker, self._runtime = docker, runtime
        if (egress is None) != (approve_egress is None) or (approve_egress is not None and not callable(approve_egress)):
            raise ValueError("egress requires a trusted task approval closure and broker")
        self._egress, self._approve_egress = egress, approve_egress
        if admission is not None and not isinstance(admission, SandboxAdmission):
            raise ValueError("execution admission must be a SandboxAdmission")
        self._admission = SandboxAdmission() if admission is None else admission

    async def _egress_policy(self, req, principal):
        # This private host closure must authenticate task approval. Request
        # fields, a model answer or the existence of a broker grant no authority.
        policy = await asyncio.wait_for(self._approve_egress(req, principal), 1)
        if (not isinstance(policy, Policy) or time.time() >= policy.expires_at
                or set(map(authority, policy.endpoints)) != set(map(authority, req.egress_hosts))):
            raise PermissionError("execution egress scope is not currently approved")
        return policy

    async def _watch_egress(self, req, principal, policy, session, stop, cancelled, completed):
        # NET-NEW 100ms recheck / 1s authority timeout: a failed or hung trusted
        # authority check must close existing connections, not only deny new ones.
        try:
            while not completed.is_set():
                if cancelled():
                    raise PermissionError("execution egress cancelled")
                if not session.alive():
                    raise PermissionError("execution egress broker stopped")
                current = Principal.model_validate((await asyncio.wait_for(self._authorize(req), 1)).model_dump())
                if current != principal or await self._egress_policy(req, principal) != policy:
                    raise PermissionError("execution egress authority changed")
                await asyncio.sleep(.1)
        finally:
            stop.set()
            await _retained_worker(asyncio.create_task(asyncio.to_thread(session.close)))

    async def result(self, op_id: str) -> ExecResult | None:
        # The injected lookup is already bound to a trusted recovery scope.
        found = await self._journal.result(op_id)
        if found is not None:
            found = ExecResult.model_validate(found.model_dump())
            if found.op_id != op_id:
                raise ValueError("execution journal returned a different operation")
        return found

    async def _recover(self, op_id):
        """Private host observation; public result keeps its original contract."""
        observed = await self._journal.recovery_observe(op_id)
        if observed.state == "absent":
            return observed.state, observed.result
        image = self._images.get(observed.request.image_digest)
        if observed.network_mode == "broker":
            # Recovery can reclaim verified resources, never infer a terminal
            # effect from their absence or issue a new task approval.
            if image is not None and self._egress is not None:
                try:
                    await _retained_worker(asyncio.create_task(asyncio.to_thread(
                        _remove_broker_execution, self._docker, observed, image)))
                    await _retained_worker(asyncio.create_task(asyncio.to_thread(
                        self._egress.recover, observed.container_name, Policy(**observed.egress_policy))))
                except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
                    pass  # uncertain cleanup never changes durable outcome
            return (observed.state, observed.result) if observed.result is not None else ("unknown", None)
        if observed.result is not None:
            if image is not None:
                try:
                    await asyncio.to_thread(_remove_finished, self._docker, observed, image)
                except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
                    pass  # durable completion survives unavailable cleanup
            return observed.state, observed.result
        if image is None or observed.network_mode != "none":
            return "unknown", None
        cancelled = cancellation_reader()
        stop = threading.Event()
        capture = self._recovery_capture(observed)
        worker = asyncio.create_task(asyncio.to_thread(_recover_container, self._docker,
            observed, image, stop, cancelled, capture))
        try:
            collected = await (asyncio.shield(worker) if capture is None else capture.collect(worker, stop))
        except asyncio.CancelledError:
            stop.set()
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
            worker.result()
            raise
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
            collected = None
        if collected is not None:
            container_id, result = collected
            finish = self._journal.reap if result.timed_out else self._journal.finish
            try:
                await finish(self._journal.principal, result)
            except PermissionError:
                # A competing finisher may have committed the first receipt.
                # Revalidate the recovery fence and use only that durable value.
                winner = await self._journal.recovery_observe(op_id)
                if winner.result is None:
                    raise
                result = winner.result
            # A lost finish ACK raises above: the stopped container stays until
            # another recovery reads the durable receipt. Never launch again.
            try:
                await asyncio.to_thread(_remove_container, self._docker, container_id)
            except (OSError, subprocess.SubprocessError, RuntimeError):
                pass
            return "reaped" if result.timed_out else "finished", result
        # No bridge census/replay proof exists until 04.56. No network is not
        # proof of no trusted host effects. A delayed launcher may still exist.
        winner = await self._journal.recovery_observe(op_id)
        if winner.result is not None:
            return winner.state, winner.result
        return "unknown", None

    async def run(self, req: ExecRequest, limits: ExecLimits) -> ExecResult:
        try:
            req = ExecRequest.model_validate(req.model_dump())
            limits = ExecLimits.model_validate(limits.model_dump())
            image = self._images.get(req.image_digest)
            if image is None or (req.egress_hosts and self._egress is None):
                raise ValueError("execution image or egress is not approved")
            _validate_scratch(req.scratch_quota_bytes)
            principal = Principal.model_validate((await self._authorize(req)).model_dump())
            policy = await self._egress_policy(req, principal) if req.egress_hosts else None
            paths = _manifest_paths(req, self._manifest_limit)
            await asyncio.to_thread(_check_configuration, self._docker, image, req.image_digest)
        except (*_RUN_DECIDING, ExecutionNotStarted):
            raise   # a host's own named not-started refusal keeps its words for the model (RF-19b)
        except Exception as error:
            # H2-03: nothing was staged, journaled or started, so this is a proven non-effect for dispatch.
            raise ExecutionNotStarted(str(error)) from error
        # Before any staging, journal intent or container: a refusal here has no effect to undo. The wait
        # is spent from this run's own wall-time deadline (`_launch` deducts it from the launch deadline)
        # and ends at half of it, so the clean refusal always comes before dispatch's own timeout and a
        # run granted at the last moment still has half its time.
        queued = time.monotonic()
        lease = await self._admission.acquire((principal.client_id, principal.tenant_id),
            deadline=queued + limits.wall_time_s / 2)
        try:
            return await self._launch(req, limits, image, principal, policy, paths,
                waited=time.monotonic() - queued)
        finally:
            lease.release()

    async def _launch(self, req, limits, image, principal, policy, paths, *, waited):
        cancelled = cancellation_reader()
        stop = threading.Event()
        # Retain setup's result even when cancelled, so its exact owned tree can
        # be cleaned only after setup (and any writer) has stopped.
        staging = asyncio.create_task(asyncio.to_thread(_create_staging, self._root))
        broker_start = watcher = None
        monitor_completed = asyncio.Event()
        name = None
        begun = False
        try:
            directory, manifest = await _retained_worker(staging)
            for file, path in zip(req.files, paths):
                if cancelled():
                    raise asyncio.CancelledError()
                data = await self._read_blob(principal, file)
                if not isinstance(data, bytes) or len(data) != file.ref.size or hashlib.sha256(data).hexdigest() != file.ref.sha256:
                    raise ValueError("execution manifest bytes do not match their reference")
                writer = asyncio.create_task(asyncio.to_thread(_write_file, manifest, path, data))
                await _retained_worker(writer)
            # A scoped artifact read is not launch authorization. Revalidate after I/O.
            current = Principal.model_validate((await self._authorize(req)).model_dump())
            if current != principal or cancelled():
                raise PermissionError("execution authority changed before launch")
            name = "agentogami-exec-" + uuid4().hex
            mount = None if policy is None else f"type=volume,src={name}-egress,dst=/egress,readonly"
            argv = docker_argv(req, limits, image=image, manifest=manifest, name=name,
                               docker=self._docker, runtime=self._runtime, _egress_mount=mount)
            deadline = time.monotonic() + limits.wall_time_s - waited  # queue time is not a fresh allowance
            evidence = {} if policy is None else {"egress_policy": {
                "endpoints": list(policy.endpoints), "expires_at": policy.expires_at}}
            begun = True  # from here on the intent may be durable: the journal and the recovery rule decide (H2-03)
            journal_ref = await self._journal.begin(principal, req, limits, name,
                network_mode="none" if policy is None else "broker", **evidence)
            if not isinstance(journal_ref, str) or not journal_ref.strip():
                raise ValueError("execution journal did not acknowledge launch intent")
            remaining = getattr(self._journal, "launch_remaining", None)
            if remaining is not None:
                sampled = time.monotonic()
                deadline = min(deadline, sampled + await remaining(req.op_id))
            # No retry of begin/launch/finish. Only a matching durable receipt can resolve a lost finish ACK.
            current = Principal.model_validate((await self._authorize(req)).model_dump())
            if current != principal:
                raise PermissionError("execution authority changed after journal admission")
            if cancelled():
                raise asyncio.CancelledError()
            if time.monotonic() >= deadline:
                raise TimeoutError("execution deadline expired before launch")
            if policy is not None:
                if await self._egress_policy(req, principal) != policy:
                    raise PermissionError("execution egress approval changed after admission")
                deadline = min(deadline, time.monotonic() + policy.expires_at - time.time())
                broker_start = asyncio.create_task(asyncio.to_thread(self._egress.start, name, policy))
                session = await _retained_worker(broker_start)
                # Revalidate after potentially slow Docker readiness, before the
                # queued launch can expose the socket to untrusted code.
                current = Principal.model_validate((await self._authorize(req)).model_dump())
                if current != principal or await self._egress_policy(req, principal) != policy or cancelled():
                    raise PermissionError("execution egress authority changed during readiness")
                if time.monotonic() >= deadline:
                    raise TimeoutError("execution deadline expired during readiness")
                watcher = asyncio.create_task(self._watch_egress(req, principal, policy, session, stop, cancelled, monitor_completed))
            capture = self._capture(req, limits, principal, journal_ref, deadline)
            if capture is not None:
                argv = await asyncio.to_thread(capture.command, argv)
            # Supervisor preparation can await filesystem work. Validate current
            # authority after it, then enforce cancellation/deadline without an
            # intervening await before scheduling the worker's queued checks.
            if policy is not None and await self._egress_policy(req, principal) != policy:
                raise PermissionError("execution egress authority changed during preparation")
            current = Principal.model_validate((await self._authorize(req)).model_dump())
            if current != principal:
                raise PermissionError("execution authority changed during preparation")
            if cancelled():
                raise asyncio.CancelledError()
            if time.monotonic() >= deadline:
                raise TimeoutError("execution deadline expired during preparation")
            worker = asyncio.create_task(asyncio.to_thread(_execute, argv, limits,
                name=name, docker=self._docker, stop=stop, cancelled=cancelled, deadline=deadline,
                capture=capture))
            try:
                code, out, err, truncated, timed_out = await (
                    asyncio.shield(worker) if capture is None else capture.collect(worker, stop))
            except asyncio.CancelledError:
                stop.set()
                # Retain ownership until the container is stopped and CLI is gone.
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                worker.result()
                raise
            if watcher is not None:
                # Await the monitor's outcome even when its worker is still in
                # cleanup. Cancelling it here could erase a pending refusal.
                monitor_completed.set()
                await asyncio.shield(watcher)
                watcher = None
                if await self._egress_policy(req, principal) != policy or cancelled():
                    raise PermissionError("execution egress authority changed before completion")
            result = capture.result if capture is not None else _execution_result(
                req.op_id, journal_ref, code, out, err, limits, truncated, timed_out)
            try:
                await self._journal.finish(principal, result)
            except StateUnavailable as lost:
                if not lost.commit_unknown:
                    raise
                # Read only: neither a launch nor a finish retry. Unavailable or
                # conflicting evidence leaves the stopped container for recovery.
                if await self.result(req.op_id) != result:
                    raise
            try:
                await asyncio.to_thread(_remove_container, self._docker, name)
            except (OSError, subprocess.SubprocessError, RuntimeError):
                # The durable result is already known. 04.51 may reap this stopped
                # container; cleanup failure must not turn it into an unknown effect.
                pass
            return result
        except Exception as error:
            if begun and isinstance(error, ExecutionNotStarted):
                # RF-19b review F1: past the launch intent "nothing ran" is not proven (a `begun` journal row exists), so a
                # host's not-started refusal raised by a post-intent recheck becomes a non-busy, run-deciding error: the
                # journal and the recovery rule decide the outcome (I7), never a no-effect failure beside a `begun` row.
                raise GuardViolation(str(error)) from error
            if begun or isinstance(error, (ExecutionBusy, *_RUN_DECIDING)):
                raise
            raise ExecutionNotStarted(str(error)) from error  # H2-03: before the launch intent, nothing to undo
        finally:
            if watcher is not None:
                watcher.cancel()
                try:
                    await _retained_worker(watcher)
                except (asyncio.CancelledError, PermissionError, asyncio.TimeoutError):
                    pass
            if broker_start is not None and broker_start.done() and not broker_start.cancelled() and broker_start.exception() is None:
                # The retained worker has ended before this cleanup. Unknown
                # broker runs keep journal intent/holds, not stopped containers:
                # Docker cannot release their unique volume while still mounted.
                observed = SimpleNamespace(container_name=name, network_mode="broker",
                    fingerprint=hashlib.sha256((req.model_dump_json() + "\n" + limits.model_dump_json()).encode()).hexdigest())
                await _retained_worker(asyncio.create_task(asyncio.to_thread(
                    _remove_broker_execution, self._docker, observed, image)))
                await _retained_worker(asyncio.create_task(asyncio.to_thread(broker_start.result().close)))
            if staging.done() and not staging.cancelled() and staging.exception() is None:
                directory, _ = staging.result()
                cleanup = asyncio.create_task(asyncio.to_thread(directory.cleanup))
                await _retained_worker(cleanup)

    def _capture(self, req, limits, principal, journal_ref, deadline):
        return None  # 04.53's opt-in supervised collector; unchanged 04.50 path.

    def _recovery_capture(self, observed):
        return None  # The default 04.51 path does not sample an extra deadline.


async def _retained_worker(worker):
    """Cancellation never releases ownership while a filesystem worker runs."""
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
        worker.result()
        raise


def _create_staging(root):
    # TemporaryDirectory owns exactly this invocation, never another task's tree.
    directory = tempfile.TemporaryDirectory(prefix="agentogami-exec-", dir=root)
    try:
        manifest = Path(directory.name) / "manifest"
        manifest.mkdir(mode=0o755)
        # mkdir's mode is filtered by the host umask; container UID 65534 must
        # be able to traverse the read-only bind root independently of it.
        manifest.chmod(0o755)
        return directory, manifest
    except BaseException:
        directory.cleanup()
        raise


def _manifest_paths(req: ExecRequest, byte_limit: int) -> list[PurePosixPath]:
    """The staged paths of `req.files`, or a `ManifestRefused` that names what cannot be staged (no file is read first)."""
    paths: list[PurePosixPath] = []
    seen: dict[str, str] = {}
    total = 0
    for file in req.files:
        try:
            path = PurePosixPath(_manifest_path(file.path))
        except ValueError:
            raise ManifestRefused(
                f"Nothing ran: the file {file.path[:200]!r} cannot be staged into the sandbox, because a staged path must be "
                f"a plain relative path (no drive, leading / or ~, '..' or empty part, backslash, control character, "
                f"< > : \" | ? *, or reserved device name). {_NOT_AGAIN} keep the content under a plain path such as "
                "work/data.csv.") from None
        key = file.path.casefold()
        clash = next((p for k, p in seen.items() if k == key or key.startswith(k + "/") or k.startswith(key + "/")), None)
        if clash is not None:
            raise ManifestRefused(
                f"Nothing ran: the files {clash[:200]!r} and {file.path[:200]!r} cannot both be staged into the sandbox, "
                f"because their paths differ only in capital letters or one is a folder of the other. {_NOT_AGAIN} keep "
                "one of them under another name.")
        seen[key] = file.path
        total += file.ref.size + len(file.path.encode("utf-8"))
        paths.append(path)
    if total > byte_limit:
        largest = sorted(req.files, key=lambda f: (-f.ref.size, f.path))[:3]
        named = ", ".join(f"{f.path[:200]} ({f.ref.size:,} bytes)" for f in largest)
        raise ManifestRefused(
            f"Nothing ran: the files this run would stage come to {total:,} bytes, more than the {byte_limit:,} bytes a "
            f"sandbox run can take in. The largest: {named}. {_NOT_AGAIN} make the task's files "
            "smaller, for example overwrite a large file with a shorter one, then run again; if that cannot be done, tell "
            "the person.")
    return paths


def _validate_scratch(quota: int) -> None:
    
    # / _RunnerContainerSandbox.build_argv's whole-MiB storage support boundary.
    if quota % (1024 * 1024):
        raise ValueError("execution scratch quota must be zero or positive whole MiB")


def _write_file(manifest: Path, path: PurePosixPath, data: bytes) -> None:
    parent = manifest
    for part in path.parts[:-1]:
        parent = parent / part
        parent.mkdir(mode=0o755, exist_ok=True)
        parent.chmod(0o755)
    target = parent / path.name
    target.write_bytes(data)
    target.chmod(0o644)


def _manifest_path(value: str) -> str:
    
    # Do not import
    # a capability into its backend. Windows aliases must be rejected on Linux
    # too, so an identical manifest stages identically on every host.
    if not value or unicodedata.normalize("NFC", value) != value:
        raise ValueError("execution manifest requires canonical relative paths")
    win = PureWindowsPath(value)
    parts = value.split("/")
    if (win.drive or win.root or value.startswith("~") or "\\" in value
            or any(c in value for c in '<>:"|?*')
            or re.search(r"[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202f\u2060\ufeff]", value)
            or any(not p or p in {".", ".."} or p.endswith((".", " "))
                or re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", p, re.I) for p in parts)
            or PurePosixPath(value).as_posix() != value):
        raise ValueError("execution manifest requires canonical relative paths")
    return value


def _process_env() -> dict[str, str]:
    # Docker's client needs OS paths, never service credentials or Docker overrides.
    return {key: value for key, value in os.environ.items()
            if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}}


def validate_docker_configuration(engine: Mapping, image: Mapping, digest: str) -> None:
    """Operator check: unsupported limits and implicit image volumes fail closed."""
    if (engine.get("os") != "linux" or image.get("os") != "linux"
            or any(engine.get(key) is not True for key in ("memory", "swap", "cpu_quota", "cpu_period", "pids"))
            or image.get("volumes") not in (None, {})
            or not any(isinstance(ref, str) and ref.endswith("@" + digest)
                for ref in image.get("digests", ()) or ())):
        raise ValueError("Docker configuration cannot enforce execution isolation")


def _check_configuration(docker: str, image: str, digest: str) -> None:
    # Read only the necessary public metadata, never Config.Env or Docker info's
    # proxy/auth settings. No pull or weakened-resource retry is permitted.
    def query(command):
        done = subprocess.run([docker, *command], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, env=_process_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if done.returncode:
            raise RuntimeError("execution Docker configuration is unavailable")
        try:
            return json.loads(done.stdout)
        except (ValueError, UnicodeError):
            raise RuntimeError("execution Docker configuration is invalid") from None
    engine = query(["info", "--format", '{"os":{{json .OSType}},"memory":{{json .MemoryLimit}},"swap":{{json .SwapLimit}},"cpu_quota":{{json .CPUCfsQuota}},"cpu_period":{{json .CPUCfsPeriod}},"pids":{{json .PidsLimit}}}'])
    # `index`: a locally built image on the containerd store has no Volumes key; index yields nil, which means no volumes.
    metadata = query(["image", "inspect", image, "--format", '{"os":{{json .Os}},"volumes":{{json (index .Config "Volumes")}},"digests":{{json .RepoDigests}}}'])
    validate_docker_configuration(engine, metadata, digest)


def _remove_container(docker: str, name: str) -> None:
    
    done = subprocess.run([docker, "rm", "--force", name], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, env=_process_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode and b"No such container" not in done.stderr:
        raise RuntimeError("execution container cleanup failed")


def _inspect_execution(docker, name, observed, image, *, _allow_starting=False):
    # Ported from hermes-agent@0a374d167 tools/process_registry_checkpoint.py:
    # recover_from_checkpoint (82-106), with changes: immutable Docker identity
    # and launch fingerprint replace the host PID/start-time pair. Missing or
    # unavailable evidence never establishes completion or permits a rerun.
    fmt = ('{"id":{{json .Id}},"running":{{json .State.Running}},'
        '"status":{{json .State.Status}},"exit":{{json .State.ExitCode}},'
        '"network":{{json .HostConfig.NetworkMode}},"image":{{json .Config.Image}},'
        '"fingerprint":{{json (index .Config.Labels "agentogami.execution.request")}}}')
    done = subprocess.run([docker, "inspect", "--type", "container", name, "--format", fmt],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=10, env=_process_env(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode:
        return None
    row = json.loads(done.stdout)
    if (not isinstance(row, dict) or row.get("fingerprint") != observed.fingerprint
            or row.get("image") != image or row.get("network") != ("none" if observed.network_mode == "broker" else observed.network_mode)
            or not isinstance(row.get("id"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", row.get("id", ""))
            or type(row.get("running")) is not bool or type(row.get("exit")) is not int
            or row.get("status") not in ({"created", "running", "exited"} if _allow_starting else {"running", "exited"})
            or row.get("status") == "created" and (row["running"] or row["exit"] != 0)):
        raise RuntimeError("execution container identity does not match its durable intent")
    return row


def _remove_broker_execution(docker, observed, image):
    row = _inspect_execution(docker, observed.container_name, observed, image)
    if row is not None:
        if row["running"]:
            _stop_container(docker, row["id"])
        _remove_container(docker, row["id"])


def _recover_container(docker, observed, image, stop, cancelled, capture=None):
    row = _inspect_execution(docker, observed.container_name, observed, image)
    if row is None:
        return None
    container_id = row["id"]  # never signal/remove by name after inspection
    try:
        remaining = (observed.deadline - datetime.now(timezone.utc)).total_seconds()
        expired = row["running"] and remaining <= 0
        if expired and capture is None:
            _stop_container(docker, container_id)
        # Reuse 04.50's bounded reader threads and stop/wait lifecycle. For an
        # already-stopped container only, the existing 10s cleanup bound collects
        # retained logs; it grants no additional process runtime.
        deadline = time.monotonic() + (max(0, remaining) if row["running"] and not expired else 10)
        code, out, err, truncated, timed_out = _execute(
            [docker, "logs", "--follow", container_id], observed.limits,
            name=container_id, docker=docker, stop=stop, cancelled=cancelled, deadline=deadline, capture=capture)
    except BaseException:
        # Inspection transferred ownership of an existing container. _execute's
        # queued cancellation/deadline checks can exit before its cleanup starts.
        # Stop and wait by verified ID; retain exit/log evidence without a receipt.
        try:
            _stop_container(docker, container_id)
        finally:
            waited = subprocess.run([docker, "wait", container_id], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, env=_process_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if waited.returncode:
                raise RuntimeError("execution container wait failed")
        raise
    final = _inspect_execution(docker, container_id, observed, image)
    if final is None or final["running"] or final["id"] != container_id:
        return None
    if code != 0 and not (expired or timed_out or truncated or stop.is_set() or cancelled()):
        return None  # a failed log transport is not command output
    result = capture.result if capture is not None else _execution_result(
        observed.request.op_id, observed.journal_ref, final["exit"],
        out, err, observed.limits, truncated, expired or timed_out)
    return container_id, result


def _execution_result(op_id, journal_ref, code, out, err, limits, truncated, timed_out):
    stdout = out.decode("utf-8", errors="replace").encode("utf-8")
    stderr = err.decode("utf-8", errors="replace").encode("utf-8")
    truncated = truncated or len(stdout) + len(stderr) > limits.output_bytes
    
    # PostgreSQL JSONB cannot represent U+0000. Bound first; never expand output.
    stdout_text = stdout[:limits.output_bytes].decode("utf-8", errors="ignore").replace("\x00", "")
    left = limits.output_bytes - len(stdout_text.encode("utf-8"))
    stderr_text = stderr[:left].decode("utf-8", errors="ignore").replace("\x00", "")
    return ExecResult(op_id=op_id, exit_code=code, stdout_excerpt=stdout_text, stderr_excerpt=stderr_text,
        truncated=truncated, timed_out=timed_out, scratch_files=(), journal_ref=journal_ref)


def _remove_finished(docker, observed, image):
    row = _inspect_execution(docker, observed.container_name, observed, image)
    if row is not None and not row["running"]:
        _remove_container(docker, row["id"])


def _stop_container(docker: str, name: str) -> None:
    # Keep stopped exit/log metadata until durable finish acknowledges (04.51).
    done = subprocess.run([docker, "kill", name], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, env=_process_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode and not any(text in done.stderr for text in
            (b"No such container", b"is not running")):
        raise RuntimeError("execution container stop failed")


def _kill_process(proc: subprocess.Popen) -> None:
    # Ported from hermes-agent@0a374d167 tools/process_registry.py:_terminate_host_pid.
    # Only our newly spawned process/session is touched; never a global process scan.
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=_process_env())
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.poll() is None:
        proc.kill()


def _execute(argv: list[str], limits: ExecLimits, *, name: str, docker: str,
             stop: threading.Event, cancelled: Callable[[], bool], deadline: float, capture=None):
    """Popen and bounded reader threads, compatible with Windows Selector."""
    if stop.is_set() or cancelled():
        raise asyncio.CancelledError()
    if time.monotonic() >= deadline:
        raise TimeoutError("execution deadline expired while queued")
    buffers = [bytearray(), bytearray()]
    lock = threading.Lock()
    flooded = threading.Event()
    errors: list[BaseException] = []
    proc = None
    readers: list[threading.Thread] = []
    readers_joined = False
    timed_out = False
    collecting = None

    def read(pipe, index):
        try:
            # Ported from hermes-agent@0a374d167 tools/process_registry.py:_reader_loop.
            while True:
                data = pipe.read1(4096)
                if not data:
                    break
                with lock:
                    available = (limits.output_bytes if capture is None else capture.byte_limit) - sum(map(len, buffers))
                    buffers[index].extend(data[:available])
                    if len(data) > available:
                        flooded.set()
                    if capture is not None and index == 0:
                        capture.observe(buffers[0])
        except BaseException as error:
            errors.append(error)
        finally:
            pipe.close()

    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=_process_env(), start_new_session=(os.name != "nt"),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for index, pipe in enumerate((proc.stdout, proc.stderr)):
            reader = threading.Thread(target=read, args=(pipe, index), daemon=True)
            reader.start()
            readers.append(reader)
        while proc.poll() is None:
            if capture is not None and capture.ready.is_set():
                break
            timed_out = time.monotonic() >= deadline
            interrupted = timed_out or stop.is_set() or cancelled()
            if capture is not None and interrupted and collecting is None:
                # Cooperative supervisor stops the command/tree, publishes its
                # bounded packet and holds tmpfs until promotion. Existing 10s
                # teardown allowance grants no further command runtime.
                collecting = time.monotonic() + 10
                subprocess.run([docker, 'kill', '--signal', 'USR1', name],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, env=_process_env(), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if ((interrupted and capture is None) or flooded.is_set() or errors
                    or collecting is not None and time.monotonic() >= collecting):
                break
            if stop.is_set():
                time.sleep(0.01)  # bounded worker wait; event already signalled
            else:
                stop.wait(0.01)
    finally:
        # Stopping and deleting are distinct: recovery retains exit/log evidence.
        try:
            try:
                if capture is not None:
                    if proc is not None and proc.poll() is not None:
                        # An exited log CLI can leave its complete packet in the
                        # pipes while readers are still draining. Live capture
                        # must instead hand off before stopping the container.
                        readers_joined = True
                        for reader in readers:
                            reader.join(timeout=10)
                        if any(reader.is_alive() for reader in readers):
                            raise RuntimeError("execution output reader did not stop")
                    capture.handoff(bytes(buffers[0]))
            finally:
                _stop_container(docker, name)
        finally:
            if proc is not None:
                _kill_process(proc)
                proc.wait(timeout=10)
            if not readers_joined:
                for reader in readers:
                    reader.join(timeout=10)
        if any(reader.is_alive() for reader in readers):
            raise RuntimeError("execution output reader did not stop")
    if errors:
        raise RuntimeError("execution output reader failed")
    return proc.returncode, bytes(buffers[0]), bytes(buffers[1]), flooded.is_set(), timed_out


def docker_argv(
    request: ExecRequest, limits: ExecLimits, *, image: str, manifest: Path,
    name: str, docker: str = "docker", runtime: str | None = None, _egress_mount=None,
) -> list[str]:
    """Build a fixed isolation plan, keeping command arguments after the image."""
    request = ExecRequest.model_validate(request.model_dump())
    limits = ExecLimits.model_validate(limits.model_dump())
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@" + re.escape(request.image_digest), image):
        raise ValueError("execution requires the approved pinned image")
    if bool(request.egress_hosts) != (_egress_mount is not None):
        raise ValueError("execution egress is not supported")
    if _egress_mount is not None and _egress_mount != f"type=volume,src={name}-egress,dst=/egress,readonly":
        raise ValueError("execution broker mount does not match its intent")
    _validate_scratch(request.scratch_quota_bytes)
    if not re.fullmatch(r"agentogami-exec-[0-9a-f]{32}", name):
        raise ValueError("invalid execution container name")
    mount = str(manifest.resolve(strict=True))
    if not manifest.is_dir() or any(c in mount for c in ",\r\n\0"):
        raise ValueError("invalid execution manifest directory")
    if not docker or (runtime is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+", runtime)):
        raise ValueError("invalid execution runtime")
    
    # agentogami/ext/runner.py:_RunnerContainerSandbox.build_argv (/I14).
    # Ported from hermes-agent@0a374d167 tools/environments/docker.py:_resource_args;
    # resource failures are fatal here, never retried without isolation flags.
    fingerprint = hashlib.sha256((request.model_dump_json() + "\n" + limits.model_dump_json()).encode()).hexdigest()
    args = [docker, "run", "--name", name, "--pull", "never",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534", "--network", "none", "--ipc", "none",
            "--cpus", str(limits.cpus), "--memory", str(limits.memory_bytes),
            "--memory-swap", str(limits.memory_bytes), "--pids-limit", str(limits.max_processes),
            "--mount", f"type=bind,src={mount},dst=/workspace,readonly",
            "--workdir", "/workspace", "--label", "agentogami.execution=1",
            "--label", "agentogami.execution.request=" + fingerprint,
            "--log-driver", "local", "--log-opt", f"max-size={limits.output_bytes}",
            "--log-opt", "max-file=1", "--log-opt", "compress=false"]
    if runtime is not None:
        args += ["--runtime", runtime]
    if _egress_mount is not None:
        args += ["--mount", _egress_mount]
    if request.scratch_quota_bytes:
        args += ["--tmpfs", f"/scratch:rw,nosuid,nodev,size={request.scratch_quota_bytes},mode=1777"]
    # Explicit entrypoint prevents an image entrypoint from interpreting argv as
    # Docker options. No shell, environment forwarding, socket, or host bind.
    return args + ["--entrypoint", request.argv[0], image, *request.argv[1:]]
