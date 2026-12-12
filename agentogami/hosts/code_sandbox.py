"""S1 / the host side of a built agent's code sandbox: the trusted execution binding (I14), the port the
capability reads through, execute_code's tool calls through dispatch, and the operator's configuration.

Configuration (explicit operator settings only; an AgentSpec cannot reach it), read once at start:
- `AGENTOGAMI_CODE_SANDBOX_SOCKET`: the absolute path of the sidecar's socket on the volume this host shares with it
  (the doors: Go live, the code export, the appliance; S2 wires them).
- `AGENTOGAMI_CODE_SANDBOX_CONFIG`: an absolute path to a JSON file `{image, limits: {cpus, memory_bytes, max_processes,
  work_bytes}, host_id?, staging_root?}` for a host that starts its own sidecars with the docker CLI (the brain's host: a designed
  agent's try-out and each self-test case, OD-11). One container per designed agent, with only that agent's skills at
  /skills (`skills_for(spec)`, item K): never a host-wide skills folder (review round 1, finding 3).
Neither: no sandbox (an agent with the capability is refused at validation: no trusted execution backend).

The four EXECUTE tools never run a body (dispatch/guard.py, I14): dispatch hands the admitted action to this binding,
whose request names the program `agentogami-code-sandbox`, the tool, the conversation and the arguments; the backend
checks that the request is exactly the admitted action's, then sends it to the sidecar. The conversation is the run's
own session, read from dispatch's private call authority (namespace_context), never from the model: the folder key is
sha256(client, tenant, subject, session). The agent is the composed spec (the port compose binds per spec,
`for_agent`), so the resource key `sandbox:conversation:<conversation>:<agent>` names both and a launcher starts that
agent's own container. A host that also has the brain's task sandbox gets one binding for both:
requests for `agentogami-code-sandbox` go to the sidecar, the rest to the task sandbox, unchanged.

Every failure is named, never unknown (P1-01; manager item 6): `sandbox_unavailable` (nothing ran: a no-effect
failure), a refusal by the server (`busy`, `outside_folder`, `no_match`, ...: nothing ran), `sandbox_stopped` (the
sidecar stopped during the call: an executed call whose sandbox state may be gone; nothing outside it changed).

execute_code's tool calls (manager answer 2): each request of the script becomes a child call through the
kernel's code bridge (kernel/dispatch/code_bridge.py), as the brain's run_code does: dispatch prepares, decides and
records it. Only the agent's own READ tools are allowed (not an MCP tool, which is durable, and not the sandbox's own);
anything else is refused by dispatch as a denial (`tool.denied`) and never runs. At most 50 per call (the server counts
too). No durable row: a READ child is safe to repeat, and an interrupted execute_code is never replayed (I7).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import replace

from agentogami.adapters.code_sandbox import client as wire_client
from agentogami.capabilities.code_sandbox.tools import (CODE_TIMEOUT_S, EXECUTE_TOOLS, FILE_TOOL_S, GRACE_S,
                                                      READ_TOOLS, TERMINAL_TIMEOUT_S)
from agentogami.contracts import EffectClass, ExecLimits, ExecRequest, ExecResult, ExecutionBusy, GuardViolation
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.dispatch.namespaces import namespace_context

__all__ = ['CodeSandboxHost', 'configured_code_sandbox', 'conversation_key', 'conversation_key_of', 'door_binding']

PROGRAM = 'agentogami-code-sandbox'
RESOURCE_PREFIX = 'sandbox:conversation:'
# OBSERVED: hermes-agent@89a6e05d tools/code_execution_tool.py DEFAULT_MAX_TOOL_CALLS (the server's limit too).
MAX_TOOL_CALLS = 50
# NET-NEW (= hosts/run_code.RESULT_BYTES, NET-NEW there): one tool result handed to the script.
RESULT_BYTES = 1_048_576
# The request's image field when the host reaches a sidecar it did not start (a socket): a fixed name for "the
# configured sidecar", since ExecRequest requires a digest. A launched sidecar uses its image's real digest.
SOCKET_DIGEST = 'sha256:' + hashlib.sha256(b'agentogami-code-sandbox:socket').hexdigest()
_OWN_TOOLS = frozenset(EXECUTE_TOOLS) | frozenset(READ_TOOLS)


def conversation_key_of(principal, session_id: str) -> str:
    """The sandbox folder key of a person's conversation: the run's own key (below) and the files routes (S2) agree on it."""
    material = json.dumps([principal.client_id, principal.tenant_id, principal.subject_id, session_id])
    return hashlib.sha256(material.encode('utf-8')).hexdigest()[:32]


def conversation_key(identity) -> str:
    return conversation_key_of(identity.principal, identity.session_id)


def _deps():
    authority, _call = namespace_context()
    if authority is None or getattr(authority.deps, 'identity', None) is None:
        raise GuardViolation('the code sandbox requires the call\'s own run authority')
    return authority.deps


def _identity():
    return _deps().identity


class _Refused(ExecutionBusy):
    """Nothing ran (the sidecar is unreachable, busy, or refused the request): a no-effect failure with its reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.model_reason = reason


_UNAVAILABLE = ('sandbox_unavailable: the code sandbox is not reachable, so nothing ran. Try again shortly; if it keeps '
                'failing, the sandbox container must be started.')
_NO_DOWNLOADS = ('this is a try-out, where files cannot be downloaded; once the agent is live, offer_file gives the '
                 'person a download link. Describe the result in your reply instead.')
_STOPPED = ('sandbox_stopped: the code sandbox stopped during this call; its files may be gone. Nothing outside the '
            'sandbox changed.')


def agent_key(spec) -> str:
    """The agent under test: its spec's name and version (a new version is a new container with its own skills)."""
    return hashlib.sha256(json.dumps([spec.name, spec.version]).encode('utf-8')).hexdigest()[:16]


class CodeSandboxPort:
    """What the capability reaches: the conversation's resource key and the two reads, for one composed agent. `files` is
    dispatch's resolver of the conversation's files (kernel/dispatch/conversation_files.py), which the host puts into the folder
    before the run's first call (hosts/sandbox_staging.py); None: nothing is staged."""

    def __init__(self, host: 'CodeSandboxHost', agent: str = 'default', files=None):
        self._host, self._agent, self._files = host, agent, files

    def for_agent(self, spec) -> 'CodeSandboxPort':
        """Compose binds the port to the spec it builds (composer: `_agent_bound`)."""
        key = agent_key(spec)
        self._host.register(key, spec)
        return CodeSandboxPort(self._host, key, self._files)

    def resource(self) -> str:
        return f'{RESOURCE_PREFIX}{conversation_key(_identity())}:{self._agent}'

    async def _ask(self, op: str, args) -> dict:
        deps = _deps()
        identity = deps.identity
        try:
            connector = await self._host.connector_for(identity, self._agent)
            await self._host.stage(self._files, deps, connector, conversation_key(identity))
            return await wire_client.request(connector, op, conversation_key(identity), dict(args), timeout=FILE_TOOL_S)
        except wire_client.SandboxRefused as refused:
            return {'error': {'code': refused.code, 'message': refused.message}}
        except wire_client.SandboxUnavailable:
            return {'error': {'code': 'sandbox_unavailable', 'message': _UNAVAILABLE.split(': ', 1)[1]}}
        except (wire_client.SandboxStopped, TimeoutError):
            return {'error': {'code': 'sandbox_stopped', 'message': _STOPPED.split(': ', 1)[1]}}

    async def read(self, tool: str, args) -> dict:
        if tool not in READ_TOOLS or tool == 'offer_file':
            raise GuardViolation('not a code sandbox read')
        return await self._ask(tool, args)

    async def offer(self, path: str) -> dict:
        """S2: a download link for a regular file of this conversation's folder (the files routes serve it to the
        conversation's owner only), or the sandbox's named refusal."""
        from urllib.parse import quote
        if self._host.door_connector is None:
            # Only a door mounts the files routes (hosts/api.py); on the brain's host (try-out and
            # self-test) a link would 404, so the tool says plainly where downloads work and sends nothing to the sidecar.
            return {'error': {'code': 'downloads_after_go_live', 'message': _NO_DOWNLOADS}}
        found = await self._ask('stat', {'path': path})
        if 'error' in found:
            return found
        if not found['downloadable']:
            return {'error': {'code': 'too_large', 'message': 'the file is over 8 MiB; make it smaller (compress or split it)'}}
        session = _identity().session_id
        return {'offered': {'name': found['name'], 'size': found['size'], 'path': found['path'],
                            'download': f"/api/sessions/{quote(session, safe='')}/sandbox/files/{quote(found['path'])}"}}


class _CodeCalls:
    """Answers one execute_code script's tool requests through dispatch (see the module docstring)."""

    def __init__(self, action):
        from agentogami.kernel.dispatch.code_bridge import current_execution
        self.outer = current_execution()
        if self.outer.action.prepared != action.prepared:
            raise GuardViolation('execute_code lacks its live dispatch invocation')
        self.kernel, self.ctx = self.outer.kernel, self.outer.ctx
        if self.ctx.tool_manager is None:
            raise GuardViolation('execute_code requires its composed tool manager')
        self.parent = action.prepared.op_id

    def permitted(self, tool: str) -> bool:
        declaration = self.kernel.registry.resolve(tool)
        return (declaration is not None and declaration.effect is EffectClass.READ and tool not in _OWN_TOOLS
                and tool not in getattr(self.kernel, '_mcp_tools', {}) and tool in self.ctx.available_tool_names)

    async def __call__(self, seq, tool, args):
        from pydantic import ValidationError
        from pydantic_ai.exceptions import ModelRetry
        from pydantic_ai.messages import ToolCallPart
        from pydantic_ai.tools import ToolDefinition
        from agentogami.kernel.dispatch.code_bridge import child_call
        from agentogami.kernel.policy.evaluation import _evaluate
        if (type(seq) is not int or not 1 <= seq <= MAX_TOOL_CALLS or not isinstance(tool, str) or not tool
                or len(tool) > 256 or not isinstance(args, dict)):
            return {'error': 'a tool request is a tool name and an object of arguments'}
        if not self.outer.active:
            return {'error': 'execute_code has ended'}
        if self.outer.poll_task is None:
            self.outer.poll_task = asyncio.current_task()
        elif self.outer.poll_task is not asyncio.current_task():
            return {'error': 'execute_code tool requests have another owner'}
        call_id = 'rpc-' + hashlib.sha256(f'{self.parent}:{seq}'.encode()).hexdigest()
        allowed = self.permitted(tool)
        deps = self.ctx.deps

        async def decide(prepared, spec):
            return _evaluate(deps.identity, prepared, scope=deps.scope, tool=spec, policy=self.kernel.policy,
                             conditional_default=self.kernel._conditional_approval_defaults.get(spec.name))

        async def verify(uow, principal, prepared, spec):
            raise GuardViolation('an execute_code child is a read and never durable')

        with child_call(self.outer, call_id, tool, verify, decide, allowed=allowed):
            call = ToolCallPart(tool, args, call_id)
            try:
                if not allowed:
                    async def never(_args):
                        raise GuardViolation('a refused execute_code tool request cannot run')
                    context = replace(self.ctx, tool_call_id=call_id, tool_name=tool, tool_call_approved=False,
                                      tool_call_metadata=None)
                    refusal = await self.kernel.wrap_tool_execute(context, call=call, tool_def=ToolDefinition(name=tool),
                                                                  args=args, handler=never)
                    return {'error': str(refusal)[:2000]}
                validated = await self.ctx.tool_manager.validate_tool_call(call, wrap_validation_errors=False)
                result = await self.ctx.tool_manager.execute_tool_call(validated, wrap_validation_errors=False)
            except (ValidationError, ModelRetry):
                return {'error': 'Invalid tool arguments'}
        try:
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, default=str)
        except (TypeError, ValueError):
            return {'error': 'the tool result is not JSON'}
        if len(encoded.encode('utf-8')) > RESULT_BYTES:
            return {'error': 'the tool result exceeds the execute_code response limit'}
        return {'result': json.loads(encoded)}


class _Backend:
    """The ExecutionBackend of a binding with the code sandbox (and, on the brain's host, the task sandbox)."""

    def __init__(self, host: 'CodeSandboxHost', task=None, files=None):
        self._host, self._task, self._files = host, task, files

    async def run(self, req: ExecRequest, limits: ExecLimits) -> ExecResult:
        if req.argv[0] != PROGRAM:
            if self._task is None:
                raise GuardViolation('no task sandbox is bound to this host')
            return await self._task.run(req, limits)
        from agentogami.kernel.dispatch.capability import authorized_action
        action = authorized_action()
        if action is None or self._host.request(action) != req:
            raise GuardViolation('the code sandbox requires its exact admitted action')
        _program, tool, key, agent, body = req.argv
        deps = _deps()
        identity = deps.identity
        if conversation_key(identity) != key:
            raise GuardViolation('the code sandbox call names another conversation')
        args = json.loads(body)
        wall = limits.wall_time_s
        inner = max(1, int(wall - GRACE_S))
        if tool == 'terminal':
            args = {'command': args['command'],
                    'timeout': min(args.get('timeout') or TERMINAL_TIMEOUT_S, inner)}
        elif tool == 'execute_code':
            args = {'code': args['code'], 'timeout': min(CODE_TIMEOUT_S, inner)}
        rpc = _CodeCalls(action) if tool == 'execute_code' else None
        try:
            connector = await self._host.connector_for(identity, agent)
            await self._host.stage(self._files, deps, connector, key)
            result = await wire_client.request(connector, tool, key, args, timeout=wall, rpc=rpc)
        except wire_client.SandboxUnavailable:
            raise _Refused(_UNAVAILABLE) from None
        except wire_client.SandboxRefused as refused:
            raise _Refused(f'{refused.code}: {refused.message}') from None
        except wire_client.SandboxStopped:
            return self._result(req, exit_code=-1, stderr=_STOPPED)
        except TimeoutError:
            return self._result(req, exit_code=-1, stderr='sandbox_timeout: the code sandbox did not answer in time; '
                                'every process of the call is ended by the sandbox.', timed_out=True)
        if tool in ('terminal', 'execute_code'):
            stderr = result.get('stderr', '')
            return self._result(req, exit_code=int(result['exit_code']), stdout=result.get('stdout', ''),
                                stderr=stderr, truncated=bool(result.get('truncated')),
                                timed_out=bool(result.get('timed_out')))
        return self._result(req, exit_code=0, stdout=json.dumps(result, ensure_ascii=False))

    @staticmethod
    def _result(req, *, exit_code, stdout='', stderr='', truncated=False, timed_out=False):
        return ExecResult(op_id=req.op_id, exit_code=exit_code, stdout_excerpt=stdout, stderr_excerpt=stderr,
                          truncated=truncated, timed_out=timed_out, scratch_files=(),
                          journal_ref='code-sandbox:' + req.op_id)

    async def result(self, op_id: str):
        # No journal: an interrupted sandbox call stays unknown for its conversation (design L840); never replayed.
        return None if self._task is None else await self._task.result(op_id)


class CodeSandboxHost:
    """The operator's code sandbox configuration for one kernel: a socket (doors) or a launcher (the brain's host)."""

    def __init__(self, *, connector=None, launcher=None, skills_for=None):
        if (connector is None) == (launcher is None):
            raise TypeError('a code sandbox is reached by one socket or one launcher')
        self._connector, self._launcher, self._skills_for = connector, launcher, skills_for
        self.image_digest = SOCKET_DIGEST if launcher is None else launcher.image_digest
        self._skills: dict[str, str | None] = {}
        self._staged = None   # the runs whose conversation files are in the sandbox (hosts/sandbox_staging.Staged), made at first use

    def with_skills(self, skills_for) -> 'CodeSandboxHost':
        """The host's `skills_for(spec)` hook (item K: the agent's own skills folder), set once by the host that has the
        workspaces; an operator-set hook stays."""
        self._skills_for = self._skills_for or skills_for
        return self

    def fresh(self) -> 'CodeSandboxHost':
        """The same configuration with sidecars of its own (one set per self-test case); a socket is shared."""
        return self if self._launcher is None else CodeSandboxHost(launcher=self._launcher.fresh(),
                                                                   skills_for=self._skills_for)

    def register(self, key: str, spec) -> None:
        """The agent's own skills folder, from the trusted host hook (K), never from the spec's words."""
        self._skills[key] = None if self._skills_for is None else self._skills_for(spec)

    async def stage(self, files, deps, connector, key: str) -> None:
        """Put the conversation's files into the folder `key` before the run's first call in it (hosts/sandbox_staging.py); once per
        run. `files`: dispatch's resolver of the run's own conversation, or None for no staging."""
        if files is None:
            return
        if self._staged is None:
            from agentogami.hosts.sandbox_staging import Staged
            self._staged = Staged()
        await self._staged(files, deps, connector, key)

    async def connector_for(self, identity, agent: str = 'default'):
        if self._launcher is None:
            return self._connector   # a door's sidecar serves its one agent
        return await self._launcher.connector(identity, agent, skills_dir=self._skills.get(agent))

    async def forget_conversations(self, keys) -> dict:
        """S3-3: remove these conversations' folders from the sidecar(s) that are running (a door's one sidecar, or each
        running container of the brain's launcher; none is started for this). Returns the folders asked after and the
        calls that could not reach a sidecar. A sidecar that is down or busy is not an error: its folders go with its
        container, or the sidecar's idle reaper removes them within `server.IDLE_REAP_S` of the last call (an hour)."""
        if self._launcher is None:
            connectors = [self._connector]
        else:
            connectors = [wire_client.DockerRelay(name, docker=self._launcher.docker)
                          for name in tuple(self._launcher.containers.values())]
        asked = unreachable = 0
        for key in dict.fromkeys(keys):
            for connector in connectors:
                try:
                    await wire_client.request(connector, 'forget', key, {}, timeout=FILE_TOOL_S)
                    asked += 1
                except (wire_client.SandboxUnavailable, wire_client.SandboxStopped, wire_client.SandboxRefused, TimeoutError):
                    unreachable += 1
        return {'conversations': asked, 'unreachable': unreachable}

    @property
    def door_connector(self):
        """S2: the one sidecar a door's host reaches over its socket (Go live, the export, the appliance), or None for a
        host that launches sidecars (the brain's): only a door serves a person's files."""
        return self._connector if self._launcher is None else None

    async def aclose(self):
        if self._launcher is not None:
            await self._launcher.close()

    async def reap_orphans(self):
        return [] if self._launcher is None else await self._launcher.reap_orphans()

    def port(self, files=None) -> CodeSandboxPort:
        return CodeSandboxPort(self, files=files)

    def request(self, action) -> ExecRequest:
        prepared = action.prepared
        resource = prepared.resource_key or ''
        conversation, _, agent = resource[len(RESOURCE_PREFIX):].partition(':')
        if prepared.tool not in EXECUTE_TOOLS or not resource.startswith(RESOURCE_PREFIX) or not agent:
            raise GuardViolation('not a code sandbox action')
        return ExecRequest(op_id=prepared.op_id, image_digest=self.image_digest,
            argv=(PROGRAM, prepared.tool, conversation, agent,
                  json.dumps(prepared.model_dump(mode='json')['args'], sort_keys=True, ensure_ascii=False)),
            files=(), scratch_quota_bytes=0, egress_hosts=())

    def bind(self, execution: _ExecutionBinding | None, environment: str, files=None) -> _ExecutionBinding:
        """One binding with this sandbox's four EXECUTE tools, beside the task sandbox's when the host has one. `files`: as
        `CodeSandboxPort`'s."""
        ours = {name: self.request for name in EXECUTE_TOOLS}
        if execution is None:
            # The container enforces its own CPU, memory and process limits; these record the host's bounds: the
            # longest call it admits (terminal's maximum plus the grace) and the output it keeps.
            from agentogami.adapters.code_sandbox.server import MAX_STDERR_BYTES, MAX_STDOUT_BYTES
            from agentogami.capabilities.code_sandbox.tools import TERMINAL_MAX_TIMEOUT_S
            limits = ExecLimits(cpus=1.0, memory_bytes=1, max_processes=1,
                                wall_time_s=float(TERMINAL_MAX_TIMEOUT_S + GRACE_S),
                                output_bytes=MAX_STDOUT_BYTES + MAX_STDERR_BYTES)
            return _ExecutionBinding(_Backend(self, files=files), 'isolated', limits, ours, environment)
        if set(ours) & set(execution.requests):
            raise GuardViolation('the code sandbox and the task sandbox name the same tool')
        return _ExecutionBinding(_Backend(self, execution.backend, files), execution.mode, execution.limits,
                                 {**execution.requests, **ours}, execution.environment)


def door_binding(spec, environment):
    """S2: the execution binding a STATIC check of a project (`agentogami check`, the export's own check, `agentogami package`,
    the appliance build) assumes for an agent with the code sandbox: the one every door provides, a sidecar on the shared
    socket. Nothing is connected or started here; the host that runs the project checks its own configuration at start
    (`start_checks.check_start`), so an agent run where no sandbox is configured is still refused there. None for an agent
    without the capability."""
    if 'code_sandbox' not in spec.capabilities:
        return None
    return CodeSandboxHost(connector=wire_client.UnixSocket(wire_client.SOCKET_PATH)).bind(None, environment)


def configured_code_sandbox(environ=None) -> CodeSandboxHost | None:
    """The operator's explicit setting (module docstring), or None. Constructing starts nothing."""
    from pathlib import Path
    from agentogami.hosts.settings import SettingsError
    values = os.environ if environ is None else environ
    socket_path, config = values.get('AGENTOGAMI_CODE_SANDBOX_SOCKET'), values.get('AGENTOGAMI_CODE_SANDBOX_CONFIG')
    if socket_path is None and config is None:
        return None
    if socket_path is not None and config is not None:
        raise SettingsError('AGENTOGAMI_CODE_SANDBOX_SOCKET', 'set either the socket or the launcher file, not both')
    if socket_path is not None:
        if not socket_path.startswith('/') or len(socket_path.encode()) > 107:
            raise SettingsError('AGENTOGAMI_CODE_SANDBOX_SOCKET', 'requires an absolute socket path')
        return CodeSandboxHost(connector=wire_client.UnixSocket(socket_path))
    from agentogami.adapters.code_sandbox.launcher import DockerSidecars, SidecarLimits, check_staging_root, host_id_for
    try:
        path = Path(config)
        if not path.is_absolute() or path.suffix.lower() != '.json':
            raise ValueError('explicit JSON file required')
        data = json.loads(path.read_text(encoding='utf-8'))
        # No host-wide skills folder (review round 1, finding 3): each agent's own comes from `skills_for` (K).
        if not isinstance(data, dict) or set(data) - {'image', 'limits', 'host_id', 'staging_root'}:
            raise ValueError('unknown keys')
        staging = data.get('staging_root')
        if 'staging_root' in data:
            try:   # Where a dockerized host copies an agent's skills for the daemon (absolute, writable folder)
                staging = check_staging_root(staging)
            except ValueError as problem:
                raise SettingsError('AGENTOGAMI_CODE_SANDBOX_CONFIG', str(problem)) from None
            # E1 review note 1: in Docker the config path is the same in every container of one image, so a derived id would
            # be shared by two hosts, and one host's start-up reaper would remove the other's sidecars and staged copies.
            if not isinstance(data.get('host_id'), str) or not data['host_id'].strip():
                raise SettingsError('AGENTOGAMI_CODE_SANDBOX_CONFIG',
                                    'staging_root requires an explicit host_id, unique to this host on the Docker server')
        launcher = DockerSidecars(image=data['image'], limits=SidecarLimits.model_validate(data['limits']),
                                  host_id=data.get('host_id') or host_id_for(str(path.resolve())), staging_root=staging)
    except SettingsError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise SettingsError('AGENTOGAMI_CODE_SANDBOX_CONFIG',
                            'requires a valid explicit pinned code sandbox configuration') from None
    return CodeSandboxHost(launcher=launcher)
