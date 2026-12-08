"""04.59 explicit host wiring for the existing isolated runner and broker.

No ambient Docker configuration, secret resolver or approval callback. Operator
configuration creates this private host object; AgentSpec cannot construct it.
The bound authority belongs to one composed registry, including designed agents.
"""
from agentogami.adapters.sandbox_admission import SandboxAdmission
from agentogami.adapters.sandbox_runner import DockerSandboxRunner
from agentogami.capabilities.exec.journal import ExecutionJournal
from agentogami.contracts import ExecLimits, ExecRequest, GuardViolation
from agentogami.hosts.sandbox_outputs import SandboxOutputs
from agentogami.hosts.sandbox_runner import TaskSandboxRunner
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.dispatch.namespaces import namespace_context


def configured_task_sandbox(environ=None):
    """Explicit operator file only; construction performs no launch/discovery."""
    import json
    import os
    from pathlib import Path
    from agentogami.hosts.settings import SettingsError
    values = os.environ if environ is None else environ
    source = values.get('AGENTOGAMI_TASK_SANDBOX_CONFIG')
    if source is None:
        return None
    try:
        path = Path(source)
        if not path.is_absolute() or path.suffix.lower() != '.json':
            raise ValueError('explicit JSON file required')
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data,dict) or not Path(data['staging_root']).is_absolute():
            raise ValueError('absolute operator staging root required')
        data['limits'] = ExecLimits.model_validate(data['limits'])
        return TaskSandboxHost(**data)
    except (OSError,ValueError,TypeError,KeyError):
        raise SettingsError('AGENTOGAMI_TASK_SANDBOX_CONFIG','requires a valid explicit pinned sandbox configuration') from None


class TaskSandboxHost:
    """max_active_runs, max_tenant_active_runs and max_queued_runs are the operator's caps on live
    executions (adapters/sandbox_admission.py); the defaults are conservative. They are in memory and
    per process, and one controller serves every backend this host builds (a backend is built per run).
    """
    def __init__(self, *, image_digest, image, staging_root, limits, scratch_quota_bytes,
                 manifest_limit_bytes, sandbox_python, egress=None, installer=None,
                 max_active_runs=8, max_tenant_active_runs=2, max_queued_runs=16):
        self.image_digest = image_digest
        self.limits = ExecLimits.model_validate(limits.model_dump())
        # Reuse the existing request/backend validation; constructing allocates
        # no directory, container, broker or journal record.
        ExecRequest(op_id='configuration', image_digest=image_digest, argv=(sandbox_python,),
            files=(), scratch_quota_bytes=scratch_quota_bytes, egress_hosts=())
        self.scratch_quota_bytes = scratch_quota_bytes
        from agentogami.hosts.package_install import PackageInstaller
        self.installer = None if installer is None else PackageInstaller(**installer)
        self.options = dict(approved_images={image_digest: image}, staging_root=staging_root,
            manifest_limit_bytes=manifest_limit_bytes, sandbox_python=sandbox_python, egress=egress,
            admission=SandboxAdmission(max_active_runs=max_active_runs,
                max_tenant_active_runs=max_tenant_active_runs, max_queued_runs=max_queued_runs))
        self.backend(None)  # validate trusted options before assembly

    def backend(self, journal, *, outputs=None, rpc=None):
        async def unavailable(*args):
            raise PermissionError('execution requires its current task authority')
        if journal is None:
            from types import SimpleNamespace
            journal = SimpleNamespace(begin=unavailable, finish=unavailable, result=unavailable)
        return DockerSandboxRunner(**self.options, journal=journal, _rpc=rpc,
            authorize=unavailable if outputs is None else outputs.authorize,
            read_blob=unavailable if outputs is None else outputs.read_blob,
            promote=unavailable if outputs is None else outputs.promote,
            mask_output=getattr(outputs, 'mask', None),
            collect_scratch=getattr(outputs, 'collect_scratch', True),
            approve_egress=(None if self.options['egress'] is None else
                unavailable if outputs is None else outputs.approve_egress))

    def bind(self, *, units, fence, artifacts, clock, execution_scope, environment, writes=None):
        if execution_scope is not None:
            execution_scope.image_digest = self.image_digest
            execution_scope.installer = self.installer
        route = _TaskSandboxRoute(self, units, fence, artifacts, clock, execution_scope, writes)
        requests = {'run_in_sandbox': route.request, 'run_code': route.request}
        if execution_scope is not None and getattr(execution_scope, 'scaffold', None) is not None:
            requests['test_scaffold'] = route.request
        if self.installer is not None:
            requests['install_packages'] = route.request
        return _ExecutionBinding(route, 'isolated', self.limits, requests, environment)


class _TaskSandboxRoute:
    def __init__(self, host, units, fence, artifacts, clock, execution_scope, writes=None):
        self.host, self.units, self.fence = host, units, fence
        self.artifacts, self.clock, self.execution_scope = artifacts, clock, execution_scope
        # S4c: the host's owned write port; every output object built below writes through it.
        self.writes = writes

    def request(self, action):
        if action.prepared.tool not in {'run_in_sandbox', 'run_code', 'install_packages', 'test_scaffold'}:
            raise GuardViolation('task sandbox only binds declared execution tools')
        from agentogami.adapters.code_rpc import code_argv
        code = action.prepared.args.get('code')
        if action.prepared.args.get('installation') is not None:
            code = "import sys;sys.path.insert(0,'/scratch/work/.installed');\n" + code
        from agentogami.hosts.scaffold_execution import argv as scaffold_argv
        argv = (scaffold_argv(self.host.options['sandbox_python'], action.prepared.op_id) if action.prepared.tool == 'test_scaffold' else
            self.host.installer.argv(self.host.options['sandbox_python'],
                action.prepared.preconditions['package_plan']) if action.prepared.tool == 'install_packages' else
            code_argv(self.host.options['sandbox_python'], code)
            if action.prepared.tool == 'run_code' else tuple(action.prepared.args['argv']))
        return ExecRequest(op_id=action.prepared.op_id, image_digest=self.host.image_digest,
            argv=argv, files=(),
            scratch_quota_bytes=self.host.scratch_quota_bytes,
            egress_hosts=tuple(action.prepared.preconditions.get('egress_hosts', ())))

    def journal(self):
        authority, _ = namespace_context()
        if authority is None:
            raise GuardViolation('execution journal requires bound run authority')
        identity = authority.deps.identity
        return ExecutionJournal(self.units, principal=identity.principal,
            run_id=identity.run_id, generation=identity.generation, clock=self.clock)

    async def run(self, request, limits):
        from agentogami.kernel.dispatch.capability import authorized_action
        action = authorized_action()
        if action is None or self.execution_scope is None or self.request(action) != request:
            raise GuardViolation('task sandbox requires its composed task authority')
        # RF-19: a workbench run (its trusted, digest-bound preconditions say so: hosts/task_execution.py workbench_facts) gets
        # the workbench's own wall time and only the workbench's files: no skill script of the composition is staged in it.
        workbench = action.prepared.preconditions.get('workbench') is True
        if workbench:
            from agentogami.capabilities.tasks.workbench import WALL_TIME_S
            limits = limits.model_copy(update={'wall_time_s': min(limits.wall_time_s, WALL_TIME_S)})
        outputs = SandboxOutputs(units=self.units, fence=self.fence, artifacts=self.artifacts,
            task=action.prepared.args['task'], image_digest=self.host.image_digest,
            execution_scope=self.execution_scope, skill_files={} if workbench else self.execution_scope.skill_files,
            writes=self.writes, manifest_limit=self.host.options['manifest_limit_bytes'])   # The room for staged uploads
        # RF-19 review round 2, R3: a workbench run collects no scratch offers; the brain keeps a file with ws_write.
        outputs.collect_scratch = not workbench
        if action.prepared.tool == 'test_scaffold':
            from agentogami.hosts.scaffold_execution import ScaffoldOutputs
            outputs = ScaffoldOutputs(units=self.units, fence=self.fence, artifacts=self.artifacts,
                task=action.prepared.args['task'], image_digest=self.host.image_digest,
                execution_scope=self.execution_scope, skill_files={} if workbench else self.execution_scope.skill_files,
                writes=self.writes, manifest_limit=self.host.options['manifest_limit_bytes'])   # Its tests see the uploads
            outputs.collect_scratch = not workbench   # A pure tool's tests on the workbench, as a workbench run
            outputs._code_request = request
            principal = outputs._live()[0].deps.identity.principal
            files = await outputs.manifest(principal, request)
            request = request.model_copy(update={'files':files})
            backend = self.host.backend(self.journal(), outputs=outputs)
            try:
                await self.execution_scope.scaffold.started(outputs)
                result = await backend.run(request, limits)
                await self.execution_scope.scaffold.complete(outputs, self.journal(), request, result)
                return result
            finally:
                outputs._inputs.pop(request.op_id, None)
        if action.prepared.tool == 'install_packages' or action.prepared.args.get('installation') is not None:
            from agentogami.hosts.package_install import PackageOutputs
            from agentogami.contracts import ExecFile, Scope
            options = dict(units=self.units, fence=self.fence, artifacts=self.artifacts,
                task=action.prepared.args['task'], image_digest=self.host.image_digest,
                execution_scope=self.execution_scope, installer=self.host.installer,
                skill_files=self.execution_scope.skill_files, writes=self.writes)
            if action.prepared.tool == 'install_packages':
                # The kernel's admitted operation (including full reviewed plan,
                # licence and index) commits before acquisition. Never turn a
                # duplicate/uncertain invocation into fresh download permission.
                observed = await self.journal().observe(request.op_id)
                if observed.state != 'absent':
                    raise GuardViolation('package install already attempted; reconcile its original outcome')
                active = outputs._live()
                principal = active[0].deps.identity.principal
                async def prove():
                    async with self.units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
                        await outputs._proof(uow, active)
                from agentogami.capabilities.tasks.adapter import plain
                plan = plain(action.prepared.preconditions['package_plan'])
                data = await self.host.installer.download(plan, prove)
                requirements = ''.join('/workspace/.install/wheels/'+w['filename']+' --hash=sha256:'+w['sha256']+'\n'
                    for w in plan).encode('utf-8')
                data['.install/requirements.txt'] = requirements
                outputs = PackageOutputs(**options, data=data)
            else:
                outputs = PackageOutputs(**options, extra=tuple(ExecFile.model_validate(dict(f))
                    for f in action.prepared.preconditions['installation']['files']))
            outputs._code_request = request
        if action.prepared.tool == 'install_packages':
            files = await outputs.manifest(outputs._live()[0].deps.identity.principal, request)
            backend = self.host.backend(self.journal(), outputs=outputs)
            try:
                return await backend.run(request.model_copy(update={'files': files}), limits)
            finally:
                outputs._inputs.pop(request.op_id, None)
        if action.prepared.tool == 'run_code':
            from agentogami.hosts.run_code import CodeSession
            outputs._code_request = request
            session = CodeSession(outputs)
            backend = self.host.backend(self.journal(), outputs=outputs, rpc=session)
            files = await outputs.manifest(outputs._live()[0].deps.identity.principal, request)
            limits = limits.model_copy(update={'wall_time_s': min(limits.wall_time_s, 300.0),
                'output_bytes': min(limits.output_bytes, 60_000)})
            try:
                return await backend.run(request.model_copy(update={'files': files}), limits)
            finally:
                outputs._inputs.pop(request.op_id, None)
        backend = self.host.backend(self.journal(), outputs=outputs)
        runner = TaskSandboxRunner(backend, outputs=outputs, scratch_quota_bytes=self.host.scratch_quota_bytes)
        return await runner.run(request, limits)

    async def result(self, op_id):
        return await self.journal().result(op_id)
