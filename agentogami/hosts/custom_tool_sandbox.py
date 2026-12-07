"""The confined runners of a custom tool's code. A tool's code never runs as a plain child of a host (security review 1:
such a child read the host's environment through /proc, its files, and reached its network).

* `TaskSandboxToolRunner`, on the platform: one container per call through the task sandbox's own mechanism and settings
  (`AGENTOGAMI_TASK_SANDBOX_CONFIG`, `hosts/task_sandbox.TaskSandboxHost`): the same pinned image, `--network none`,
  `--read-only`, `--cap-drop ALL`, no-new-privileges, uid 65534, the same memory, CPU and pid limits, the same admission caps.
  The call's request is a read-only file of its folder; nothing of the host is mounted, no environment is passed.
* `SidecarToolRunner`, in a delivered agent: the code-sandbox sidecar the deployer starts beside the agent
  (`hosts/sandbox_service.add_sidecar`: no network, read-only, its own uid per call, pid, memory and CPU limits), reached
  over its socket. Each call is a conversation of its own, forgotten after the answer, so no call sees another's files.

Neither has a network, so a tool that declares it changes things (write: hosts and keys) is refused before any key is
read (`network = False`, `hosts/custom_tools.CustomTools.call`); network limited to its declared hosts is a later slice.
Both answer `(exit code, stdout, stderr, flooded, timed out)` as the host's runner port takes it.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import PurePosixPath

DRIVER_PATH, REQUEST_PATH = 'driver.py', 'request.json'
# NET-NEW (docs/REFERENCE-PARAMETERS.md): the host's backstop beyond a call's timeout, for its container (or the sidecar's
# answer) to start; the tool's own time is bounded inside, from when the driver starts (`custom_tools._DRIVER`: RLIMIT_CPU and an
# alarm at the call's timeout)
START_ALLOWANCE_S = 10.0
_LIMIT_EXITS = frozenset({124, 128 + 14, 128 + 24, -14, -24})   # the driver's own timeout exit; SIGALRM, SIGXCPU


# This runner's own container labels: whose it is (`identity`, from the host's staging root) and the epoch second its call's
# deadline passes. The start-up sweep removes only containers with BOTH this runner's identity and a passed deadline; the
# general `agentogami.execution=1` label is every sandbox run's on the machine and is never swept here.
LABEL, UNTIL = 'agentogami.custom-tool', 'agentogami.custom-tool.until'


class TaskSandboxToolRunner:
    network = False

    def __init__(self, host, *, docker: str = 'docker'):
        import hashlib
        self.host, self.docker = host, docker
        self.identity = hashlib.sha256(str(host.options['staging_root']).encode('utf-8')).hexdigest()[:16]

    def sweep(self) -> list[str]:
        """Remove this runner's own call containers whose deadline has passed (left by a host that died mid-call: confined,
        but not time-bounded once nobody kills them). Returns the names removed; a Docker error removes nothing more."""
        import subprocess
        from agentogami.adapters.execution import _process_env
        try:
            listed = subprocess.run([self.docker, 'ps', '-a', '--filter', f'label={LABEL}={self.identity}', '--format',
                                     '{{.Names}} {{.Label "' + UNTIL + '"}}'], capture_output=True, text=True, timeout=30,
                                    env=_process_env())
        except (OSError, subprocess.SubprocessError):
            return []
        now, removed = time.time(), []
        for line in listed.stdout.splitlines():
            name, _, until = line.partition(' ')
            if until.isdigit() and int(until) < now:
                done = subprocess.run([self.docker, 'rm', '--force', name], capture_output=True, timeout=30, env=_process_env())
                if done.returncode == 0:
                    removed.append(name)
        return removed

    async def run(self, tools, payload: bytes, *, stop, tenant=None):
        from agentogami.adapters.sandbox_admission import SandboxAdmissionRefused
        if tenant is None:
            # review 3 (finding 1): every call is admitted under its caller's own client and tenant, as a run_code task run is
            # (adapters/execution.py); a call whose run cannot be read is never admitted under a shared key
            raise OSError('the caller\'s tenant is unknown')
        admission = self.host.options['admission']
        try:
            lease = await admission.acquire(tuple(tenant), deadline=time.monotonic() + tools.timeout_s)
        except SandboxAdmissionRefused as refused:
            raise OSError(refused.code) from None    # the host's caller: "could not be started, nothing ran"
        try:
            return await asyncio.to_thread(self._run, tools, payload, stop)
        finally:
            lease.release()

    def _run(self, tools, payload, stop):
        from agentogami.adapters import execution
        from agentogami.contracts import ExecRequest
        from agentogami.hosts.custom_tools import _DRIVER
        options = self.host.options
        directory, manifest = execution._create_staging(options['staging_root'])
        name = 'agentogami-exec-' + uuid.uuid4().hex
        try:
            execution._write_file(manifest, PurePosixPath(DRIVER_PATH), _DRIVER.encode('utf-8'))
            execution._write_file(manifest, PurePosixPath(REQUEST_PATH), payload)
            python = options['sandbox_python']
            request = ExecRequest(op_id='custom-tool-' + name[-32:], image_digest=self.host.image_digest,
                                  argv=(python, '-I', '-B', '-X', 'utf8', '/workspace/' + DRIVER_PATH, '/workspace/' + REQUEST_PATH),
                                  files=(), scratch_quota_bytes=0, egress_hosts=())
            limits = self.host.limits.model_copy(update={'wall_time_s': min(self.host.limits.wall_time_s, tools.timeout_s),
                                                         'output_bytes': min(self.host.limits.output_bytes, tools.max_bytes)})
            argv = execution.docker_argv(request, limits, image=options['approved_images'][self.host.image_digest],
                                         manifest=manifest, name=name, docker=self.docker)
            # this runner's own labels, before the entrypoint (docker_argv keeps the command after the image)
            until = int(time.time() + limits.wall_time_s + START_ALLOWANCE_S) + 1
            at = argv.index('--entrypoint')
            argv[at:at] = ['--label', f'{LABEL}={self.identity}', '--label', f'{UNTIL}={until}']
            deadline = time.monotonic() + limits.wall_time_s + START_ALLOWANCE_S
            code, out, err, flooded, timed_out = execution._execute(argv, limits, name=name, docker=self.docker, stop=stop,
                                                                    cancelled=lambda: False, deadline=deadline)
            # the driver's own limits end a tool at its timeout: SIGALRM (wall) or SIGXCPU (CPU), 128 + the signal in Docker
            return code, out, err, flooded, timed_out or code in _LIMIT_EXITS
        finally:
            try:
                execution._remove_container(self.docker, name)
            except Exception:   # noqa: BLE001 - the call's answer stands; a leftover stopped container is the operator's sweep
                pass
            directory.cleanup()


class SidecarToolRunner:
    network = False

    def __init__(self, connector):
        self.connector = connector
        self._forgetting = set()

    async def _forget(self, conversation):
        from agentogami.adapters.code_sandbox import client as wire
        for wait in (0, 2, 5):   # a call the server is still ending answers `busy`: ask again, then leave it to the reaper
            await asyncio.sleep(wait)
            try:
                await wire.request(self.connector, 'forget', conversation, {}, timeout=START_ALLOWANCE_S)
                return
            except wire.SandboxRefused as refused:
                if refused.code != 'busy':
                    return
            except Exception:   # noqa: BLE001 - the sidecar's idle reaper removes the folder within the hour
                return

    async def run(self, tools, payload: bytes, *, stop, tenant=None):
        from agentogami.adapters.code_sandbox import client as wire
        from agentogami.hosts.custom_tools import _DRIVER
        conversation = uuid.uuid4().hex          # one folder and one uid for this call only
        script = 'import sys\nsys.argv = ["driver", "-"]\nREQUEST = ' + repr(payload.decode('utf-8')) + '\n' + _DRIVER
        timeout = max(1, int(tools.timeout_s))
        try:
            result = await wire.request(self.connector, 'execute_code', conversation, {'code': script, 'timeout': timeout},
                                        timeout=tools.timeout_s + START_ALLOWANCE_S)
        except (wire.SandboxUnavailable, wire.SandboxRefused):
            raise OSError('sandbox unavailable') from None
        except (wire.SandboxStopped, TimeoutError):
            return -1, b'', b'', False, True
        finally:
            # the call's folder and uid go back to the pool after the answer, off the answer's path
            task = asyncio.get_running_loop().create_task(self._forget(conversation))
            self._forgetting.add(task)
            task.add_done_callback(self._forgetting.discard)
        out = str(result.get('stdout', '')).encode('utf-8')
        return (int(result.get('exit_code', -1)), out, str(result.get('stderr', '')).encode('utf-8'),
                bool(result.get('truncated')), bool(result.get('timed_out')))


def runner_for(task_sandbox, code_sandbox):
    """The confined runner a host has: the task sandbox's mechanism (the platform), else the code-sandbox sidecar it reaches
    over its socket (a delivered agent), else None (every custom tool call is refused by name)."""
    if task_sandbox is not None:
        runner = TaskSandboxToolRunner(task_sandbox)
        import threading
        threading.Thread(target=runner.sweep, name='custom-tool-sweep', daemon=True).start()   # off the start-up path
        return runner
    connector = None if code_sandbox is None else code_sandbox.door_connector
    return None if connector is None else SidecarToolRunner(connector)
