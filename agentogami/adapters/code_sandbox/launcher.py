"""S1 / the brain host's code sandboxes for a designed agent's try-out and self-test, started and removed with
the docker CLI (OD-11 / A3-02: the docker socket is accepted in the brain's host only).

One `DockerSidecars` serves one kernel: the brain host's own (try-outs: one sidecar per designed agent for the host's
life) or one self-test case's (a fresh set per case, `fresh()`). A container starts on its agent's first sandbox call,
labelled with the run that started it, the agent and this host's id; `close()` removes it with `docker rm -f` on every exit path (the kernel's
exit stack); `reap_orphans()`, run when the host starts, removes this host's containers left by an earlier process that
died before its own `close()`.

The isolation flags are the task sandbox's (adapters/execution.py:docker_argv: read-only root, every capability dropped,
no-new-privileges, network none, ipc none, cpus, memory = swap, pids), except that the server is root with four
capabilities added back (SERVER_CAPS) so each conversation runs as a uid of its own (server.py). tmpfs mounts: the work
root (root-owned 0711: nobody may list it) and the socket's folder (root-owned 0755: no sandbox uid may write it). One
container per agent under test, with only that agent's skills folder mounted read-only at /skills (review round 1,
finding 3). The server runs as PID 1 (no --init: it reaps its own zombies).

A brain host that runs inside Docker, with the host's socket (Stack 1), cannot bind-mount a path of its own filesystem: the
daemon resolves a bind source on the HOST. The operator then sets an absolute `staging_root`, a folder with
the same path inside and outside the host's container (Stack 1's SANDBOX_STAGING, like the task sandbox's staging_root).
A container's skills folder is copied to `<staging_root>/code-sandbox/<host>/<container>/skills` (regular files and
folders only, modes normalised) and that copy is what the container mounts read-only. The copy goes when the container
goes (`close()`, a failed start) and the reaper removes this host's copies left by a dead process. Without a
`staging_root` the agent's own folder is mounted as it is.

Ported from hermes-agent@89a6e05d tools/environments/docker.py (_BASE_SECURITY_ARGS: --cap-drop ALL, no-new-privileges;
_resource_args: cpus, memory, pids, --network=none; labels for reuse and orphan reaping: reap_orphan_containers), with
changes: the four server capabilities above instead of Hermes's add-backs, no --init, no reuse across kernels (one
container per agent per kernel, removed at its close), and the reaper removes this host's containers whatever their
state.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import shutil
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from agentogami.adapters.code_sandbox import client as wire_client
from agentogami.adapters.code_sandbox import server as wire

__all__ = ['DockerSidecars', 'SidecarLimits', 'check_staging_root', 'run_argv', 'stage_skills']

LABEL = 'agentogami.code-sandbox'
# NET-NEW: how long a started sidecar may take to answer its first ping.
READY_S = 30.0
# NET-NEW: one docker CLI call (run, rm, ps).
DOCKER_S = 60.0
# A pinned image: name@sha256:<digest> (a loaded or pulled image) or sha256:<id> (a local build's content id).
_IMAGE = re.compile(r'(?:[A-Za-z0-9][A-Za-z0-9._:/-]*@)?sha256:[0-9a-f]{64}')
_MIB = 1 << 20
# The server's capabilities (manager, review rounds 1 and 2): switch a call to its uid (SETUID, SETGID), hand its folder
# to it (CHOWN), end its processes (KILL). No DAC_OVERRIDE (the server never opens a conversation's files) and no FOWNER
# (it changes the mode of its own files only). The server refuses to start with any other set (server.check_confinement).
SERVER_CAPS = ('SETUID', 'SETGID', 'KILL', 'CHOWN')


class SidecarLimits(BaseModel):
    """The container's limits, from the operator's file (never a default here)."""
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    cpus: float = Field(gt=0, allow_inf_nan=False)
    memory_bytes: int = Field(ge=64 * _MIB)
    max_processes: int = Field(ge=16)
    work_bytes: int = Field(ge=_MIB, multiple_of=_MIB)


# Ported from hermes-agent@89a6e05d tools/environments/docker.py:_build_security_args and _resource_args (with changes:
# root with four capabilities instead of Hermes's DAC_OVERRIDE/CHOWN/FOWNER, no --init, a root-owned 0711 work root)
# The IPC namespace's sysctls: a SysV shared memory segment dies with its last process (review round 2, S2), and no
# POSIX message queue can be created at all (review round 3, S2: Docker mounts /dev/mqueue even with --ipc none). The
# cleanup also removes whatever of a uid is left (server.remove_ipc, remove_mqueues).
SANDBOX_SYSCTLS = ('kernel.shm_rmid_forced=1', 'fs.mqueue.queues_max=0')


def run_argv(*, docker: str, name: str, image: str, limits: SidecarLimits, labels: dict[str, str],
             skills_dir: str | None = None, server_args: tuple[str, ...] = (),
             sysctls: tuple[str, ...] = SANDBOX_SYSCTLS) -> list[str]:
    if not _IMAGE.fullmatch(image):
        raise ValueError('the code sandbox requires its pinned image (name@sha256:...)')
    if not re.fullmatch(r'agentogami-sbx-[0-9a-f]{32}', name):
        raise ValueError('invalid code sandbox container name')
    args = [docker, 'run', '-d', '--name', name, '--pull', 'never',
            '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            # Review round 1: the server is root with only the capabilities that switch a call to its conversation's
            # uid, own its folder and kill its processes; each call drops to that uid (no capability left).
            '--user', '0:0', *(arg for cap in SERVER_CAPS for arg in ('--cap-add', cap)),
            '--network', 'none', '--ipc', 'none',
            *(arg for setting in sysctls for arg in ('--sysctl', setting)),
            '--cpus', str(limits.cpus), '--memory', str(limits.memory_bytes),
            '--memory-swap', str(limits.memory_bytes), '--pids-limit', str(limits.max_processes),
            '--tmpfs', f'/work:rw,nosuid,nodev,size={limits.work_bytes},mode=0711',
            '--tmpfs', '/run/agentogami-sandbox:rw,nosuid,nodev,noexec,size=1m,mode=0755',
            '--log-driver', 'local', '--log-opt', 'max-size=1m', '--log-opt', 'max-file=1',
            '--log-opt', 'compress=false']
    for key, value in sorted(labels.items()):
        args += ['--label', f'{key}={value}']
    if skills_dir is not None:
        if any(c in skills_dir for c in ',\r\n\0') or not skills_dir.startswith('/'):
            raise ValueError('invalid skills folder')
        args += ['--mount', f'type=bind,src={skills_dir},dst=/skills,readonly']
    # The image's own command unless the operator replaces it whole (a smaller uid pool, say); never appended to.
    return args + [image, *server_args]


def check_staging_root(value) -> str:
    """The operator's `staging_root`: an absolute path (as the daemon sees it too) of a folder this process can write.
    Raises ValueError with a message that names `staging_root`, and never the folder's contents."""
    if not isinstance(value, str) or not value.startswith('/') or any(c in value for c in ',\r\n\0'):
        raise ValueError('staging_root must be an absolute path')
    if not os.path.isdir(value) or not os.access(value, os.W_OK | os.X_OK):
        raise ValueError('staging_root must be a writable folder')
    return value


def stage_skills(skills: Path, into: Path) -> None:
    """A copy of the skill folder with the modes the sandbox's conversation users need: folders 0755, files 0644, and 0755
    for a file its owner could run. `docker cp` and a bind mount keep the builder's owner and modes, so a folder written
    0700 would be unreadable to the sandbox's conversation uids (S4-2). Regular files and folders only (a link is not
    copied). Moved here from hosts/appliance_build.py:_stage_skills, which now uses it."""
    for here, dirs, names in os.walk(skills, followlinks=False):
        target = into / Path(here).relative_to(skills)
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(target, 0o755)
        dirs[:] = sorted(d for d in dirs if not (Path(here) / d).is_symlink())
        for name in sorted(names):
            source = Path(here) / name
            if source.is_symlink() or not source.is_file():
                continue
            shutil.copyfile(source, target / name)
            os.chmod(target / name, 0o755 if source.stat().st_mode & 0o100 else 0o644)


def _stage(skills_dir: str, root: Path, host_folder: str, name: str) -> str:
    """Copy one agent's skills under the staging root; returns the copy's path (what the container mounts)."""
    source = Path(skills_dir)
    if not source.is_dir() or source.is_symlink():
        raise wire_client.SandboxUnavailable('the agent\'s skills folder is not a folder')
    base = root / 'code-sandbox'
    for folder in (base, base / host_folder, base / host_folder / name):
        folder.mkdir(exist_ok=True)
        os.chmod(folder, 0o755)   # the daemon (root) and nobody else needs to walk to the copy
    stage_skills(source, base / host_folder / name / 'skills')
    return str(base / host_folder / name / 'skills')


async def _docker(*argv, timeout=DOCKER_S):
    process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise wire_client.SandboxUnavailable('docker did not answer') from None
    return process.returncode, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace')


class DockerSidecars:
    """The sidecars of one kernel: one container per agent under test (review round 1, finding 3), each with only that
    agent's own skills mounted at /skills, never a host-wide folder."""

    def __init__(self, *, image: str, limits: SidecarLimits, host_id: str, docker: str = 'docker',
                 server_args: tuple[str, ...] = (), _sysctls: tuple[str, ...] = SANDBOX_SYSCTLS,
                 staging_root: str | None = None):
        if not _IMAGE.fullmatch(image):
            raise ValueError('the code sandbox requires its pinned image (name@sha256:... or sha256:...)')
        self.image, self.limits, self.host_id = image, SidecarLimits.model_validate(limits), host_id
        self.docker, self.server_args = docker, tuple(server_args)
        self.staging_root = None if staging_root is None else check_staging_root(staging_root)
        self._host_folder = hashlib.sha256(host_id.encode('utf-8')).hexdigest()[:16]
        self._sysctls = tuple(_sysctls)   # tests only: a container without them proves the cleanup on its own
        self.containers: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def image_digest(self) -> str:
        return self.image.rsplit('@', 1)[-1]

    @property
    def name(self) -> str | None:
        """The container, when exactly one runs (the tests' and a self-test case's usual case)."""
        return next(iter(self.containers.values())) if len(self.containers) == 1 else None

    def fresh(self) -> 'DockerSidecars':
        """Another set of sidecars of the same configuration (one per self-test case)."""
        return DockerSidecars(image=self.image, limits=self.limits, host_id=self.host_id, docker=self.docker,
                              server_args=self.server_args, _sysctls=self._sysctls,
                              staging_root=self.staging_root)

    def _staged_folder(self, name: str) -> Path | None:
        return None if self.staging_root is None else Path(self.staging_root) / 'code-sandbox' / self._host_folder / name

    async def connector(self, identity, agent: str = 'default', skills_dir: str | None = None):
        if not re.fullmatch(r'[0-9a-z-]{1,64}', agent):
            raise ValueError('invalid agent key')
        async with self._lock:
            if self._closed:
                raise wire_client.SandboxUnavailable('the code sandbox was closed')
            if agent not in self.containers:
                await self._start(identity, agent, skills_dir)
            name = self.containers[agent]
        return wire_client.DockerRelay(name, docker=self.docker)

    async def _start(self, identity, agent, skills_dir):
        name = 'agentogami-sbx-' + secrets.token_hex(16)
        labels = {LABEL: '1', f'{LABEL}.host': self.host_id, f'{LABEL}.run': identity.run_id,
                  f'{LABEL}.root-run': identity.root_run_id, f'{LABEL}.agent': agent}
        self.containers[agent] = name   # before the run: close() removes it even when `docker run` fails half-way
        if skills_dir is not None and self.staging_root is not None:
            try:   # the daemon resolves a bind source on the host: mount the copy under the shared staging root
                skills_dir = await asyncio.to_thread(_stage, skills_dir, Path(self.staging_root), self._host_folder, name)
            except (OSError, wire_client.SandboxUnavailable) as problem:
                await self._remove(agent)
                if isinstance(problem, wire_client.SandboxUnavailable):
                    raise
                raise wire_client.SandboxUnavailable('the agent\'s skills could not be staged for the code sandbox') from None
        code, _out, err = await _docker(*run_argv(docker=self.docker, name=name, image=self.image, limits=self.limits,
                                                   labels=labels, skills_dir=skills_dir,
                                                   server_args=self.server_args, sysctls=self._sysctls))
        if code != 0:
            await self._remove(agent)
            raise wire_client.SandboxUnavailable(f'docker run failed ({code}): {err.strip()[-300:]}')
        relay = wire_client.DockerRelay(name, docker=self.docker)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + READY_S
        while True:
            try:
                await wire_client.request(relay, 'ping', None, {}, timeout=5.0)
                return
            except (wire_client.SandboxUnavailable, wire_client.SandboxStopped, wire_client.SandboxRefused,
                    TimeoutError):
                if loop.time() >= deadline:
                    await self._remove(agent)
                    raise wire_client.SandboxUnavailable('the code sandbox did not start') from None
                await asyncio.sleep(0.2)

    async def _remove(self, agent):
        name = self.containers.pop(agent, None)
        if name is None:
            return
        try:
            await _docker(self.docker, 'rm', '-f', name)
        except (OSError, wire_client.SandboxUnavailable):
            pass
        staged = self._staged_folder(name)
        if staged is not None:   # the copy goes with its container, on every exit path
            await asyncio.to_thread(shutil.rmtree, staged, ignore_errors=True)

    async def close(self):
        """`docker rm -f` every container started; idempotent; never raises."""
        self._closed = True
        for agent in list(self.containers):
            await self._remove(agent)

    # Ported from hermes-agent@89a6e05d tools/environments/docker.py:reap_orphan_containers (with changes: this host's
    # label only, any state)
    async def reap_orphans(self) -> list[str]:
        """Remove every container labelled with this host's id (an earlier process of this host that died left them)."""
        code, out, _err = await _docker(self.docker, 'ps', '-aq', '--filter', f'label={LABEL}.host={self.host_id}')
        if code != 0:
            return []
        removed = [line.strip() for line in out.splitlines() if line.strip()]
        for container in removed:
            await _docker(self.docker, 'rm', '-f', container)
        if self.staging_root is not None:   # this host's copies left by the dead process (no container uses them now)
            await asyncio.to_thread(shutil.rmtree, Path(self.staging_root) / 'code-sandbox' / self._host_folder,
                                    ignore_errors=True)
        return removed


def host_id_for(*parts: str) -> str:
    """A stable id for one host (its client folder and environment): its own containers, never another host's."""
    return hashlib.sha256('\0'.join(parts).encode('utf-8')).hexdigest()[:24]


SERVER_ARGS = ('--socket', wire_client.SOCKET_PATH, '--work', '/work', '--skills', '/skills', '--lib', '/opt/agentogami/lib',
               '--uid-pool', '20000:256')
