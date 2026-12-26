"""S2 / (design §5 L497, I14): the code sandbox's sidecar as a Compose service, the same in every door.

Go live's per-agent set (`golive_deployer.py`), the code export's `compose.yaml` (`package.py`) and the appliance's
companion file (`appliance_build.py`) all call `add_sidecar(doc, ...)`, so one flag set is written in one place. The flags
are the fragment that the server checks at start (it refuses without
no-new-privileges and a capability set of exactly SETUID, SETGID, KILL and CHOWN):

| Flag | Why |
|---|---|
| `network_mode: none`, `ipc: none` | no network, no shared memory with anything (Codex: network off by default; Hermes `--network=none`) |
| `read_only`, `cap_drop: [ALL]`, `cap_add` the four, `no-new-privileges`, `shm_rmid_forced`, `mqueue.queues_max: 0` (no SysV segment outlives its processes, no POSIX queue exists) | the server is root with only the capabilities that give each conversation its own uid |
| no `env_file`, no `environment`, no network | the sidecar holds no secret: it never gets app.env, the database password or a provider key |
| `/work` a root-owned 0711 tmpfs | nobody may list the conversations' folders |
| the socket's volume (root-owned 0755), shared with the app only | no sandbox uid may delete or replace the socket |
| `/skills` read-only | the agent's own skills only (item K) |
| pids, memory, cpus, `stop_signal: SIGKILL` | the server is PID 1 and ignores SIGTERM |

The service has a health check that sends the server's `ping` as its relay user (the one local peer it admits), so
`depends_on: service_healthy` and `docker compose up --wait` mean the socket answers.

Limits (`DEFAULT_LIMITS`): cpus 1.0 is OBSERVED (hermes-agent@89a6e05d tools/terminal_tool.py `container_cpu` 1); memory,
processes and work space are NET-NEW (Hermes's 5 GiB and 2048 suit a developer's machine; a staff agent's sidecar shares a
server with other agents' containers, and the work folder is a tmpfs that counts against the memory).
"""
import re

from agentogami.adapters.code_sandbox.launcher import SERVER_CAPS, SidecarLimits
from agentogami.adapters.code_sandbox.server import RELAY_UID

__all__ = ['DEFAULT_LIMITS', 'PINNED_IMAGE', 'SERVICE', 'SOCKET_DIR', 'SOCKET_ENV', 'SOCKET_PATH', 'SOCKET_VOLUME',
           'add_sidecar', 'has_code_sandbox', 'has_custom_tools', 'is_pinned', 'needs_sidecar', 'refusal']

SERVICE = 'sandbox'
SOCKET_DIR = '/run/agentogami-sandbox'
SOCKET_PATH = SOCKET_DIR + '/sandbox.sock'
SOCKET_VOLUME = 'sandbox-socket'
SOCKET_ENV = 'AGENTOGAMI_CODE_SANDBOX_SOCKET'
# A pinned image: name@sha256:<digest> (a loaded or pulled image) or sha256:<id> (a local build's content id), as the
# brain launcher's own pattern (adapters/code_sandbox/launcher.py).
PINNED_IMAGE = r'^(?:[A-Za-z0-9][A-Za-z0-9._:/-]*@)?sha256:[0-9a-f]{64}$'
_PINNED = re.compile(PINNED_IMAGE)
def is_pinned(image) -> bool:
    return isinstance(image, str) and bool(_PINNED.fullmatch(image))


DEFAULT_LIMITS = SidecarLimits(cpus=1.0, memory_bytes=1 << 30, max_processes=256, work_bytes=256 << 20)
# The ping as the relay user (server.RELAY_UID): the one peer the server admits from inside its own PID namespace.
_PING = ("import os,socket,sys;os.setgid({u});os.setuid({u});s=socket.socket(socket.AF_UNIX);s.settimeout(3);"
         "s.connect('{path}');s.sendall(b'{{\"v\":1,\"op\":\"ping\"}}\\n');sys.exit(0 if b'\"ok\"' in s.makefile('rb').readline() else 1)"
         ).format(u=RELAY_UID, path=SOCKET_PATH)


def has_code_sandbox(agent: dict) -> bool:
    return 'code_sandbox' in (agent.get('capabilities') or {})


def has_custom_tools(agent: dict) -> bool:
    """The agent carries a custom tool (a generated `agentogami_tool_` module), whose code runs only confined."""
    modules = ((agent.get('tools') or {}).get('modules') or ()) if isinstance(agent.get('tools'), dict) else ()
    return any(isinstance(module, str) and module.startswith('agentogami_tool_') for module in modules)


def needs_sidecar(agent: dict) -> bool:
    """Whether a door serves the agent with the code-sandbox sidecar: its own code sandbox (S2 / ), or a custom tool, whose
    code runs only there in a delivered agent (hosts/custom_tool_sandbox.SidecarToolRunner)."""
    return has_code_sandbox(agent) or has_custom_tools(agent)


def refusal(agent: dict, audience: str, *, door: str, delivered: bool = True) -> str | None:
    """The sandbox rules every door shares, as one sentence for a person, or None. `agent` is an export's agent.yaml and
    `door` finishes the sentence about the brain's own task sandbox (`exec`, `tasks`), which no delivered agent carries
    (B1-07: Go live had this check and the appliance build did not). The private code sandbox is for an internal (staff)
    agent only, never beside that task sandbox, and the `operator` profile belongs to it alone.

    `delivered=False` is a static check of any project (`agentogami check`): the brain's own `exec` and `tasks` and the
    `operator` profile they run under are legitimate there, so only the rules that name the code sandbox apply."""
    capabilities = set(agent.get('capabilities') or {})
    task_sandbox = capabilities & {'exec', 'tasks'}
    if task_sandbox:
        if delivered:
            return f'this agent runs code in a sandbox, which {door}'
        if 'code_sandbox' in capabilities:
            return 'the private code sandbox is never beside exec or tasks, the brain\'s own task sandbox'
    if 'code_sandbox' in capabilities:
        if audience != 'internal':
            return 'a customer agent never runs code; the code sandbox is for an internal (staff) agent'
    elif agent.get('profile') == 'operator' and (delivered or not task_sandbox):
        return 'the operator profile belongs only to an agent with the code sandbox'
    return None


def add_sidecar(doc: dict, app: str, image: str, *, skills: str | None, limits: SidecarLimits = DEFAULT_LIMITS,
                pinned: bool = True, suffix: str = '') -> dict:
    """Add the sidecar service and the shared socket volume to the Compose document `doc`, and point the service named
    `app` at the socket (its environment variable, the volume, and a wait for the sidecar's health). Returns the sidecar.

    `skills` is the source of the read-only /skills mount (a path or a relative folder), or None when the image already holds
    them (the appliance bakes them in); `image` is pinned by digest, or refused (`pinned=False`: the appliance's own tag of
    an image it ships in the archive the client checks by sha256). `suffix` names a second sidecar and its socket's volume, for a second
    version of the agent beside the first (hosts/golive_switch.py)."""
    if pinned and not _PINNED.fullmatch(image):
        raise ValueError('the code sandbox image must be pinned by digest (name@sha256:<64 hex>)')
    service_name, volume = SERVICE + suffix, SOCKET_VOLUME + suffix
    sidecar = {
        'image': image, 'pull_policy': 'never', 'network_mode': 'none', 'ipc': 'none', 'read_only': True,
        'user': '0:0', 'cap_drop': ['ALL'], 'cap_add': list(SERVER_CAPS),
        'security_opt': ['no-new-privileges:true'], 'sysctls': {'kernel.shm_rmid_forced': 1, 'fs.mqueue.queues_max': 0},
        'pids_limit': limits.max_processes, 'mem_limit': limits.memory_bytes, 'memswap_limit': limits.memory_bytes,
        'cpus': limits.cpus, 'stop_signal': 'SIGKILL', 'restart': 'unless-stopped',
        'tmpfs': [f'/work:rw,nosuid,nodev,size={limits.work_bytes},mode=0711'],
        'volumes': [f'{volume}:{SOCKET_DIR}', *([f'{skills}:/skills:ro'] if skills is not None else [])],
        'healthcheck': {'test': ['CMD', 'python3', '-I', '-c', _PING], 'interval': '10s', 'timeout': '5s',
                        'retries': 6, 'start_period': '5s'},
    }
    doc['services'][service_name] = sidecar
    doc.setdefault('volumes', {})[volume] = {}
    service = doc['services'][app]
    service['environment'] = {**(service.get('environment') or {}), SOCKET_ENV: SOCKET_PATH}
    service['volumes'] = [*service.get('volumes', []), f'{volume}:{SOCKET_DIR}']
    service['depends_on'] = {**(service.get('depends_on') or {}), service_name: {'condition': 'service_healthy'}}
    return sidecar
