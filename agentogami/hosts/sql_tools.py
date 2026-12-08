"""04.58/private, opt-in SQL tools under the live CodeSession authority.

Task scope and credential custody remain separate from fixed metadata probes.
No RPC opcode, capability, credential writer or replay permission is introduced.
"""
from contextlib import asynccontextmanager
import asyncio
from datetime import datetime
from dataclasses import asdict
import hashlib
from types import MappingProxyType, SimpleNamespace

from agentogami.adapters.egress_broker import authority as egress_authority
from agentogami.adapters.sql import MySQLDriver, NamedQuery, PostgresDriver, SqlBinding, SqlHelper, SqlResult
from agentogami.adapters.sql.tools import named_read, task_exploration
from agentogami.contracts import Allow, EffectClass, GuardViolation, PolicySpec, RunFence, SecretRef
from agentogami.hosts import credential_rows
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.code_bridge import child_for, current_execution
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision


def endpoint(destination):
    host = destination.host.lower()
    return f'[{host}]:{destination.port}' if ':' in host else f'{host}:{destination.port}'


def endpoints(binding):
    return (endpoint(binding.destination),) + (() if binding.ssh is None else (
        f'[{binding.ssh.bastion_host}]:{binding.ssh.bastion_port}' if ':' in binding.ssh.bastion_host
        else f'{binding.ssh.bastion_host}:{binding.ssh.bastion_port}',))


class SqlTools:
    """Trusted declarations supplied explicitly by a host, never by AgentSpec/model data."""
    def __init__(self, *, credentials, declarations=(), exploration=False, _drivers=None, _captures=None):
        if type(exploration) is not bool:
            raise ValueError('SQL exploration requires an explicit host boolean')
        registry = {}
        for binding, query in declarations:
            if not isinstance(binding, SqlBinding) or not isinstance(query, NamedQuery) or query.name in registry:
                raise ValueError('SQL tools require unique reviewed bindings and queries')
            registry[query.name] = (binding, query)
        if exploration and 'sql_explore' in registry:
            raise ValueError('SQL exploration cannot replace a named declaration')
        self._exploration = exploration
        self._declarations = MappingProxyType(registry)
        self._credentials = credentials
        self._drivers = MappingProxyType(dict(_drivers or {}))
        self._captures = _captures

    def bind(self, execution, *, fence):
        if execution is None:
            raise GuardViolation('SQL tools require trusted task authority')
        return _BoundSqlTools(self, execution, fence)


class _BoundSqlTools:
    def __init__(self, source, execution, fence):
        self.source, self.execution = source, execution
        self.fence = fence
        self._capture_refs = {}
        self.bindings = tuple(named_read(binding, query, self.read,capture_ref=self.capture_ref)
            for binding, query in source._declarations.values())
        if source._exploration:
            self.bindings += (task_exploration(self.explore,capture_ref=self.capture_ref),)
        self._specs = MappingProxyType({binding.spec.name: binding.spec for binding in self.bindings})
        self._exploration_calls = {}  # live original bindings/results, never durable replay permission

    def handles(self, name):
        return name in self._specs

    def capture_ref(self,action):
        return self._capture_refs.get(action.prepared.call_key)

    def _live(self, outer, prepared, *, action=None, replay=False, _owned_task=None):
        identity = outer.ctx.deps.identity
        if (current_execution() is not outer or not outer.active
                or prepared.call_key[0] != identity.run_id or outer.action.generation != identity.generation
                or prepared.tool not in self._specs
                or prepared.tool_version != self._specs[prepared.tool].version):
            raise GuardViolation('SQL read lacks its exact live execution')
        if not replay:
            child = child_for(*prepared.call_key, prepared.tool)
            authority, call = namespace_context()
            if (child is None or child.outer is not outer or not child.entered
                    or authorized_action() is not action or action.generation != identity.generation
                    or authority is None or call is None or not authority.active or not call.active
                    or call.authority is not authority
                    or (call.task is not asyncio.current_task() and (
                        _owned_task is None or _owned_task is not asyncio.current_task() or _owned_task.done()))
                    or call.task.done() or authority.cancelled() or authority.deps.stop.is_set()
                    or authority.effect is not EffectClass.READ or action.prepared.effect is not EffectClass.READ
                    or authority.deps.identity != identity or authority.key[1] != prepared.call_key[1]):
                raise GuardViolation('SQL read lacks its exact dispatched child')
        return identity

    def _matches(self, row, actor, binding):
        from agentogami.adapters.sql import SqlBinding
        try:
            return (row is not None and (actor.client_id, actor.tenant_id, actor.subject_id) == (
                binding.client_id, binding.tenant_id, binding.subject_id)
                and row['ref'] == binding.credential.secret and str(row['revision']) == binding.credential_version
                and row['owner_subject_id'] == binding.subject_id and row['kind'] == binding.destination.driver
                and binding == SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
                    binding.credential, row['revision'], row['destination']))
        except ValueError:
            return False  # a malformed stored destination is a changed binding

    async def sandbox_hosts(self, uow, run, scope, hosts):
        """Missing/changed metadata cannot fall back to sandbox database access."""
        if self.source._exploration:
            return await self._exploration_hosts(uow, run, scope, hosts)
        excluded = {egress_authority(host) for binding, _ in self.source._declarations.values()
            for host in endpoints(binding)}
        for ref in scope.credential_refs:
            found = [binding for binding, _ in self.source._declarations.values()
                if (binding.credential.secret == ref or binding.ssh is not None and binding.ssh.credential.secret == ref)
                    and (binding.client_id, binding.tenant_id, binding.subject_id)
                    == (run.client_id, run.tenant_id, run.principal.subject_id)]
            row = await credential_rows.owned(uow, ref, run.principal)
            if not found or not all(self._matches(row, run.principal, binding) if binding.credential.secret == ref
                    else row is not None and row['owner_subject_id'] == binding.subject_id
                    and row['kind'] == 'ssh' and row['destination'] is None
                    and str(row['revision']) == binding.ssh.credential_version for binding in found):
                raise GuardViolation('trusted SQL destination classification is unavailable')
        return [host for host in hosts if egress_authority(host) not in excluded]

    async def _owned_binding(self, uow, actor, ref):
        await self.source._credentials._authorize(uow, actor)
        row = await credential_rows.owned(uow, ref, actor)
        if row is None or row['kind'] not in ('postgresql', 'mysql'):
            raise GuardViolation('owned SQL metadata is unavailable')
        binding = SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
            SecretRef(secret=ref), row['revision'], row['destination'])
        if not self._matches(row, actor, binding):
            raise GuardViolation('owned SQL metadata changed')
        return binding

    async def _exploration_hosts(self, uow, run, scope, hosts):
        # Only SQL roots classify companions. Unknown/orphan refs fail closed.
        # No credential locks here: facts runs before the task lock; final SQL
        # custody takes run -> policy -> task -> sorted credentials once.
        actor = run.principal
        await self.source._credentials._authorize(uow, actor)
        rows = {ref: await credential_rows.owned(uow, ref, actor) for ref in scope.credential_refs}
        covered, excluded = set(), {egress_authority(host)
            for binding, _ in self.source._declarations.values() for host in endpoints(binding)}
        for ref, row in rows.items():
            if row is None or row['kind'] not in ('postgresql', 'mysql'):
                continue
            binding = SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
                SecretRef(secret=ref), row['revision'], row['destination'])
            if not self._matches(row, actor, binding):
                raise GuardViolation('trusted SQL destination classification is unavailable')
            if not set(map(egress_authority, endpoints(binding))) <= set(map(egress_authority, scope.egress_hosts)):
                raise GuardViolation('trusted SQL destination classification is unavailable')
            covered.add(ref)
            if binding.ssh is not None:
                companion = rows.get(binding.ssh.credential.secret)
                if (companion is None or companion['kind'] != 'ssh' or companion['destination'] is not None
                        or str(companion['revision']) != binding.ssh.credential_version):
                    raise GuardViolation('trusted SQL destination classification is unavailable')
                covered.add(binding.ssh.credential.secret)
            excluded.update(map(egress_authority, endpoints(binding)))
        if covered != set(scope.credential_refs):
            raise GuardViolation('trusted SQL destination classification is unavailable')
        return [host for host in hosts if egress_authority(host) not in excluded]

    async def _scope(self, uow, outer, prepared, *, action=None, replay=False, _owned_task=None, binding=None):
        identity = self._live(outer, prepared, action=action, replay=replay, _owned_task=_owned_task)
        run = await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if run.principal != identity.principal or run.session_id != identity.session_id or run.cancel_requested:
            raise GuardViolation('SQL execution run changed')
        await current_revision(uow)  # run -> policy -> task -> credential
        parent = outer.action.prepared
        tool = self.execution.registry.resolve(parent.tool)
        await self.execution.check(uow, run, parent, tool)
        binding,query,_,_=await self._source_scope(uow,run,identity,prepared,parent.args['task'],binding=binding)
        self._live(outer, prepared, action=action, replay=replay, _owned_task=_owned_task)
        return run,binding,query

    async def _source_scope(self,uow,run,identity,prepared,task_id,*,binding=None):
        """The existing task/source checks, also for immutable captured bytes.

        This checks current permission only; it never dispatches a READ or
        manufactures an AuthorizedAction from a draft WRITE invocation.
        """
        await current_revision(uow)  # shared task/source entry always policy before task
        declaration = self._specs.get(prepared.tool)
        if declaration is None or declaration.version!=prepared.tool_version or prepared.effect is not EffectClass.READ:
            raise GuardViolation('SQL source declaration changed')
        task = await self.execution.task(uow, run, task_id, lock=True, tool=prepared.tool)
        scope = await self.execution.scope(uow, task)
        if self.source._exploration and prepared.tool == 'sql_explore':
            if binding is None:
                binding = await self._owned_binding(uow, run.principal, prepared.args['ref'])
            query = None
        else:
            current_binding, query = self.source._declarations[prepared.tool]
            if binding is not None and binding!=current_binding:
                raise GuardViolation('SQL source declaration binding changed')
            binding=current_binding
        if (scope is None or self.execution.clock() >= datetime.fromisoformat(scope.expires_at.replace('Z', '+00:00'))
                or binding.credential.secret not in scope.credential_refs
                or binding.ssh is not None and binding.ssh.credential.secret not in scope.credential_refs
                or not set(map(egress_authority, endpoints(binding))) <= set(map(egress_authority, scope.egress_hosts))
                or (binding.client_id, binding.tenant_id, binding.subject_id) != (
                    run.client_id, run.tenant_id, run.principal.subject_id)):
            raise GuardViolation('SQL rows require their current approved task/ref/destination')
        revision = await current_revision(uow)
        # CurrentAuthority may change independently of the locked database rows.
        # Read it at final use, after structural/policy awaits; expiry stays below.
        current = await current_requester(self.execution.authority, run.principal, declaration)
        if revision is None or not isinstance(_evaluate(identity.model_copy(
                update={'principal': current.principal}), prepared, scope=run.scope,
                tool=declaration, policy=PolicySpec.model_validate(revision.content)), Allow):
            raise GuardViolation('current SQL policy refused')
        if self.execution.clock() >= datetime.fromisoformat(scope.expires_at.replace('Z', '+00:00')):
            raise GuardViolation('SQL task scope expired')
        return binding,query,task,scope

    def _completion(self,outer,action,binding,owned,active,pending):
        if self.source._captures is None:
            return None
        async def completed(result,query,safe_metadata):
            from agentogami.capabilities.quality.models import canonical,digest
            from agentogami.kernel.runtime.workspace_reads import verified_workspace
            uow=active[0]
            if uow is None:
                raise GuardViolation('quality capture exceeds its source custody/cap')
            if query.row_cap>200:
                return  # Preserve a larger reviewed READ; no capture is advertised.
            run,_,_=await self._scope(uow,outer,action.prepared,action=action,_owned_task=owned[0],binding=binding)
            task=await self.execution.task(uow,run,outer.action.prepared.args['task'],lock=True,tool=action.prepared.tool)
            scope=await self.execution.scope(uow,task)
            workspace=await verified_workspace(uow,run)
            if workspace is None:
                return  # Ordinary SQL READs acquire no workspace/capture authority.
            destination=asdict(binding.destination)
            if binding.ssh is not None:
                destination['ssh']={**asdict(binding.ssh),'credential':binding.ssh.credential.secret}
            facts={'run_id':run.run_id,'generation':run.generation,'session_id':run.session_id,
                'root_run_id':run.root_run_id,'parent_run_id':run.parent_run_id,
                'principal':run.principal.model_dump(mode='json'),'source_scope':run.scope.model_dump(mode='json'),
                'parent_op_id':outer.action.prepared.op_id,'parent_digest':outer.action.prepared.digest,
                'parent_approval_id':outer.action.approval_id,'prepared':action.prepared.model_dump(mode='json'),
                'task_id':task['task_id'],'scope_operation':task['execution_scope_operation'],
                'execution_scope_sha256':digest(scope),'binding':{'ref':binding.credential.secret,
                    'revision':binding.credential_version,'destination':destination},'row_cap':query.row_cap,
                'workspace_id':workspace.workspace_id,'client_id':run.client_id,'tenant_id':run.tenant_id,
                'subject_id':run.principal.subject_id}
            pins=(facts['parent_digest'],facts['prepared']['digest'],facts['execution_scope_sha256'])
            pins+=(task['task_id'].removeprefix('task_'),action.prepared.call_key[1].removeprefix('rpc-'))
            if action.prepared.tool!='sql_explore':
                pins+=(self._specs[action.prepared.tool].version,)
            safe=safe_metadata(facts,_sha256=pins)
            if canonical(safe)!=canonical(facts):
                raise GuardViolation('quality source metadata cannot be retained exactly')
            pending.append(await self.source._captures.record(uow,run,action,kind='sql',metadata=safe,
                payload=asdict(result),row_cap=query.row_cap))
        return completed

    async def read_capture(self,uow,run,workspace_id,source):
        return (await self.read_captures(uow,run,workspace_id,(source,)))[source.source_id]

    async def _select_captures(self,uow,run,workspace_id,sources):
        from agentogami.capabilities.quality.models import canonical,digest
        from agentogami.contracts import PreparedAction
        from agentogami.kernel.state.repositories import OperationRepository
        if self.source._captures is None or any(source.kind!='sql' for source in sources):
            raise GuardViolation('quality captured source is unavailable')
        run=await self.fence(uow,RunFence(run_id=run.run_id,generation=run.generation))
        authority,_=namespace_context()
        if authority is None or run.principal!=authority.deps.identity.principal or run.cancel_requested:
            raise GuardViolation('quality source requester changed')
        selected=[]
        for source in sources:
            row=await self.source._captures.load(uow,run,workspace_id,source)
            facts=row['metadata']
            origin=await uow.runs.get(facts['run_id'])
            parent=await OperationRepository(uow.session,uow.scope).get(facts['parent_op_id'])
            if (origin.principal.model_dump(mode='json')!=facts['principal']
                    or origin.scope.model_dump(mode='json')!=facts['source_scope']
                    or (origin.session_id,origin.root_run_id,origin.parent_run_id)!=(
                        facts['session_id'],facts['root_run_id'],facts['parent_run_id'])
                    or origin.generation<facts['generation'] or parent.run_id!=origin.run_id
                    or parent.digest!=facts['parent_digest'] or parent.approval_id!=facts['parent_approval_id']
                    or parent.grant_id is not None):
                raise GuardViolation('quality captured source origin changed')
            prepared=PreparedAction.model_validate_json(canonical(facts['prepared']))
            pin=facts['binding']
            binding=SqlBinding.from_metadata(run.client_id,run.tenant_id,run.principal.subject_id,
                SecretRef(secret=pin['ref']),pin['revision'],pin['destination'])
            selected.append((source,row,facts,prepared,binding))
        async def current(item):
            _,_,facts,prepared,binding=item
            checked,_,task,scope=await self._source_scope(uow,run,authority.deps.identity,prepared,
                facts['task_id'],binding=binding)
            if (checked!=binding or task['execution_scope_operation']!=facts['scope_operation']
                    or digest(scope)!=facts['execution_scope_sha256']):
                raise GuardViolation('quality captured source scope changed')
        selected.sort(key=lambda item:(item[2]['task_id'],item[0].source_id))
        # All task locks precede every credential lock, including requests
        # selecting captures from multiple tasks or paired SSH credentials.
        for item in selected:
            await current(item)
        return selected

    async def read_captures(self,uow,run,workspace_id,sources):
        selected=await self._select_captures(uow,run,workspace_id,sources)
        async def current(item):
            from agentogami.capabilities.quality.models import digest
            _,_,facts,prepared,binding=item
            authority,_=namespace_context()
            checked,_,task,scope=await self._source_scope(uow,run,authority.deps.identity,prepared,
                facts['task_id'],binding=binding)
            if (checked!=binding or task['execution_scope_operation']!=facts['scope_operation']
                    or digest(scope)!=facts['execution_scope_sha256']):
                raise GuardViolation('quality captured source scope changed')
        await self.source._credentials._authorize(uow,run.principal)
        refs={ref for item in selected for ref in (item[4].credential.secret,
            *((item[4].ssh.credential.secret,) if item[4].ssh is not None else ())) }
        credentials={}
        for ref in sorted(refs):
            credentials[ref]=await credential_rows.owned(uow,ref,run.principal,lock=True)
        await self.source._credentials._authorize(uow,run.principal)
        for item in selected:
            binding=item[4]
            if binding.ssh is not None:
                from agentogami.hosts.credential_sql import locked_sql_rows
                _,matches=await locked_sql_rows(self.source._credentials,uow,run.principal,binding)
            else:
                matches=self._matches(credentials[binding.credential.secret],run.principal,binding)
            await current(item)
            if not matches:
                raise GuardViolation('quality captured source credential changed')
        return {source.source_id:row for source,row,_,_,_ in selected}

    async def explore(self, action, declaration):
        """Resolve once, then preserve that exact binding across every suspension."""
        try:
            outer, prepared = current_execution(), action.prepared
            self._live(outer, prepared, action=action)
            actor, owned = outer.ctx.deps.identity.principal, [None]
            active,pending=[None],[]

            def spawn_io(operation):
                self._live(outer, prepared, action=action)
                if owned[0] is not None:
                    raise GuardViolation('SQL helper already owns its I/O task')
                owned[0] = asyncio.create_task(operation())
                return owned[0]

            async def operation():
                async with self.execution.units(scope_of(actor)) as uow:
                    _, binding, _ = await self._scope(uow, outer, prepared, action=action, _owned_task=owned[0])

                async def recheck(uow):
                    await self._scope(uow, outer, prepared, action=action, _owned_task=owned[0], binding=binding)

                @asynccontextmanager
                async def custody():
                    try:
                        async with self.execution.units(scope_of(actor)) as uow:
                            await recheck(uow)
                            active[0]=uow
                            yield uow
                            await recheck(uow)  # current authority after I/O
                            # Completion may register its owner check while
                            # yielded. Source authority is observed after it.
                            uow.before_commit(lambda:recheck(uow))
                    finally:
                        active[0]=None

                secrets = self.source._credentials._resolver(actor, binding.credential.secret,
                    revision=int(binding.credential_version), _custody=custody, _recheck=recheck)
                async def rows(principal, checked, name):
                    return principal == actor and checked == binding and name == 'sql_explore'
                async def no_metadata(*args):
                    return False
                driver = self.source._drivers.get(binding.destination.driver)
                if driver is None:
                    driver = PostgresDriver() if binding.destination.driver == 'postgresql' else MySQLDriver()
                helper = SqlHelper(binding=binding, secrets=secrets, driver=driver,
                    authorize_rows=rows, authorize_metadata=no_metadata,
                    _completed=self._completion(outer,action,binding,owned,active,pending))
                # This invocation already owns the helper's total deadline task:
                # metadata/key waits AND native I/O/drain share its 30s budget.
                result = await helper._explore(actor, prepared.args['sql'], dict(prepared.args['parameters']))
                if result.ok:
                    from agentogami.kernel.dispatch.prepare import canonical_json
                    value=asdict(result)
                    if pending:
                        self._capture_refs[prepared.call_key]=pending[0]
                        value['quality_source']=pending[0]
                    digest = hashlib.sha256(canonical_json(value).encode()).hexdigest()
                    self._exploration_calls[prepared.call_key] = (outer, prepared, binding, digest)
                return result

            return await SqlHelper._deadline(SimpleNamespace(_spawn_io=spawn_io), operation, 30_000)
        except Exception:
            return SqlResult(False, 'rows_not_approved')

    async def replay(self, uow, outer, prepared):
        captured = None
        if self.source._exploration and prepared.tool == 'sql_explore':
            captured = self._exploration_calls.get(prepared.call_key)
            # AuthorizedAction revalidates its frozen PreparedAction instance;
            # compare every validated field, while the live parent is exact.
            if captured is None or captured[0] is not outer or captured[1] != prepared:
                raise GuardViolation('SQL replay lacks original live binding evidence')
        run, binding, _ = await self._scope(uow, outer, prepared, replay=True,
            binding=None if captured is None else captured[2])
        if binding.ssh is not None:
            from agentogami.hosts.credential_sql import locked_sql_rows
            _, matches = await locked_sql_rows(self.source._credentials, uow, run.principal, binding)
            await self._scope(uow, outer, prepared, replay=True, binding=binding)
            if not matches:
                raise GuardViolation('SQL credential binding changed')
        else:
            await self.source._credentials._authorize(uow, run.principal)
            row = await credential_rows.owned(uow, binding.credential.secret, run.principal, lock=True)
            # Credential row-lock waits and current-authority lookups may suspend.
            await self.source._credentials._authorize(uow, run.principal)
            await self._scope(uow, outer, prepared, replay=True, binding=binding)
            if not self._matches(row, run.principal, binding):
                raise GuardViolation('SQL credential binding changed')
        if captured is not None:
            from sqlalchemy import select
            from agentogami.capabilities.exec.rpc import rpc, request_hash
            from agentogami.kernel.dispatch.prepare import canonical_json
            from agentogami.kernel.state.repositories import in_scope
            row = (await uow.session.execute(select(rpc).where(*in_scope(rpc, uow.scope),
                rpc.c.parent_op_id == outer.action.prepared.op_id,
                rpc.c.tool_call_id == prepared.call_key[1]))).mappings().one_or_none()
            args = prepared.model_dump(mode='json')['args']
            if (row is None or row['state'] != 'completed' or row['run_id'] != prepared.call_key[0]
                    or row['generation'] != outer.ctx.deps.identity.generation or row['tool'] != prepared.tool
                    or row['args'] != args or row['request_hash'] != request_hash(prepared.tool, args)
                    or row['result_hash'] != captured[3]
                    or hashlib.sha256(canonical_json(row['result']).encode()).hexdigest() != captured[3]):
                raise GuardViolation('SQL replay differs from its original request/result')
            # The receipt query itself can suspend after the custody checks.
            # Revalidate the original binding's current task/tool authority in
            # this SAME ordered UOW before accepting any cached database rows.
            await self._scope(uow, outer, prepared, replay=True, binding=binding)

    async def read(self, action, declaration):
        try:
            outer = current_execution()
            prepared = action.prepared
            self._live(outer, prepared, action=action)
            actor = outer.ctx.deps.identity.principal
            binding, query = self.source._declarations[declaration.name]
            credentials = self.source._credentials
            owned = [None]
            active,pending=[None],[]
            async def recheck(uow):
                await self._scope(uow, outer, prepared, action=action, _owned_task=owned[0])

            @asynccontextmanager
            async def custody():
                try:
                    async with self.execution.units(scope_of(actor)) as uow:
                        await recheck(uow)
                        active[0]=uow
                        yield uow
                        await recheck(uow)
                        uow.before_commit(lambda:recheck(uow))
                finally:
                    active[0]=None

            def spawn_io(operation):
                # Called only by this helper's deadline, on the redeemed caller.
                # Register before the event loop can run the child; no inherited
                # context or second task can acquire this exact per-call grant.
                self._live(outer, prepared, action=action)
                if owned[0] is not None:
                    raise GuardViolation('SQL helper already owns its I/O task')
                owned[0] = asyncio.create_task(operation())
                return owned[0]

            secrets = credentials._resolver(actor, binding.credential.secret,
                revision=int(binding.credential_version), _custody=custody, _recheck=recheck)
            async def rows(principal, checked, name):
                return principal == actor and checked == binding and name == query.name
            async def no_metadata(*args):
                return False
            driver = self.source._drivers.get(binding.destination.driver)
            if driver is None:
                driver = PostgresDriver() if binding.destination.driver == 'postgresql' else MySQLDriver()
            helper = SqlHelper(binding=binding, secrets=secrets, driver=driver,
                authorize_rows=rows, authorize_metadata=no_metadata, queries=(query,), _spawn_io=spawn_io,
                _completed=self._completion(outer,action,binding,owned,active,pending))
            result=await helper.read(actor, query.name, dict(prepared.args))
            if result.ok and pending:
                self._capture_refs[prepared.call_key]=pending[0]
            return result
        except Exception:
            return SqlResult(False, 'rows_not_approved')
