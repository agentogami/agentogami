"""04.56 trusted RPC consumer; sandbox JSON never carries host authority."""
import asyncio
import hashlib
import json
from dataclasses import replace

from pydantic import ValidationError
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition

from agentogami.capabilities.exec.rpc import CodeRequests
from agentogami.contracts import Allow, Ask, Deny, EffectClass, GuardViolation, PolicySpec
from agentogami.kernel.dispatch.code_bridge import current_execution, child_call
from agentogami.kernel.policy.consume import current_requester, PolicyRefusal
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state.repositories import OperationRepository

# NET-NEW wire framing bounds: one request <=64KiB, one result <=1MiB;
# independent of the tool's own result bound and the Hermes 50-call ceiling.
REQUEST_BYTES, RESULT_BYTES = 65_536, 1_048_576


class CodeSession:
    def __init__(self, outputs):
        self.outer = current_execution()
        self.outputs, self.active = outputs, outputs._live()
        self.kernel, self.ctx = self.outer.kernel, self.outer.ctx
        if self.ctx.tool_manager is None or self.kernel.admission is None:
            raise GuardViolation('run_code requires its actual composed tool manager')
        self.records = CodeRequests(outer=self.outer, units=outputs.units, prove=self.prove)
        self._prepared = {}  # exact actions observed in this live bridge, never reconstructed from sandbox JSON
        self._results = {}  # acknowledged hashes of actual dispatch outputs, not arbitrary stored tool results

    def bind_poll(self, task):
        self.outputs._live(expected=self.active)
        if not self.outer.active or self.outer.poll_task is not None:
            raise GuardViolation('run_code poll already has an owner')
        self.outer.poll_task = task

    async def quiesce(self):
        from sqlalchemy import select
        from agentogami.capabilities.exec.rpc import rpc
        from agentogami.kernel.state.repositories import in_scope
        await self.outer.wait_children()
        async with self.outputs.units(self.records.scope) as uow:
            await self.prove(uow)
            pending = (await uow.session.execute(select(rpc.c.sequence).where(
                *in_scope(rpc, self.records.scope), rpc.c.parent_op_id == self.records.parent,
                rpc.c.state != 'completed').limit(1))).first()
            if pending is not None:
                raise GuardViolation('run_code child outcome requires reconciliation')

    async def prove(self, uow):
        if not self.outer.active:
            raise GuardViolation('run_code invocation has ended')
        run = await self.outputs._proof(uow, self.active, nested=True)
        unresolved = await OperationRepository(uow.session, uow.scope).unresolved_writes(run.run_id)
        child = self.outer.child
        # A currently executing child may recheck its own admitted operation at
        # the workspace commit. Unrelated operations are never excluded.
        from agentogami.kernel.dispatch.prepare import op_id_for
        allowed = {self.outer.action.prepared.op_id}
        if child is not None:
            allowed.add(op_id_for((run.run_id, child.call_id)))
        if any(op_id not in allowed for op_id in unresolved):
            raise GuardViolation('run_code is blocked by an unresolved operation')
        return run

    async def read_sources(self, request, uow, run, task, path, file, content):
        """The evidence of the version of `path` this run_code's script last saw, from the
        bridge's own receipts of its ws_read, ws_write and ws_edit calls (each an actual child dispatch of this parent, its request
        and result unchanged): [] when the script never saw the file, which needs no read now; that receipt when it saw the
        current version; refused when it saw another version (`task_files.changed_since_seen`), as the model's own calls are."""
        from sqlalchemy import select
        from agentogami.capabilities.exec.rpc import rpc, request_hash
        from agentogami.capabilities.tasks.workspace import logical_path
        from agentogami.hosts.task_files import changed_since_seen
        from agentogami.kernel.dispatch.prepare import canonical_json
        from agentogami.kernel.state.repositories import in_scope
        await self.prove(uow)
        current = await self.records.row(uow, request['sequence'])
        if (current is None or current['tool_call_id'] != request['tool_call_id']
                or current['state'] != 'started' or current['request_hash'] != request['request_hash']):
            raise GuardViolation('workspace RPC write request changed')
        rows = (await uow.session.execute(select(rpc).where(*in_scope(rpc, uow.scope),
            rpc.c.parent_op_id == self.records.parent, rpc.c.run_id == run.run_id,
            rpc.c.generation == run.generation, rpc.c.sequence < request['sequence'],
            rpc.c.tool.in_(('ws_read', 'ws_write', 'ws_edit')), rpc.c.state == 'completed')
            .order_by(rpc.c.sequence))).mappings().all()
        seen = None
        for receipt in rows:
            args, result = receipt['args'], receipt['result']
            call_id = 'rpc-' + hashlib.sha256((self.records.parent + ':' + str(receipt['sequence'])).encode()).hexdigest()
            if (not isinstance(args, dict) or args.get('task') != task or receipt['tool_call_id'] != call_id
                    or receipt['request_hash'] != request_hash(receipt['tool'], args)
                    or self._results.get(call_id) != receipt['result_hash'] or call_id not in self._prepared
                    or any(self._prepared[call_id].args.get(key) != args.get(key) for key in ('task', 'path'))
                    or receipt['result_hash'] != hashlib.sha256(canonical_json(result).encode()).hexdigest()):
                continue   # only an actual child dispatch of this script, its request and result as they were
            # only the host's own result names a version (a refusal or a missing file names none)
            if not (isinstance(result, dict) and isinstance(result.get('path'), str) and isinstance(result.get('sha256'), str)):
                continue
            try:
                if logical_path(result['path']) != path:
                    continue
            except (TypeError, ValueError):
                continue
            seen = receipt
        if seen is None:
            return []
        if (seen['result']['sha256'], seen['result'].get('files_revision')) != (file['sha256'], file['files_revision']):
            raise changed_since_seen(seen['result'].get('files_revision'), file['files_revision'])
        return [{key: seen[key] for key in ('parent_op_id', 'tool_call_id', 'sequence', 'request_hash', 'result_hash')}]

    async def request(self, raw):
        if self.outer.poll_task is not asyncio.current_task() or not self.outer.active:
            raise GuardViolation('run_code request requires its owned poll task')
        if type(raw) is not bytes or len(raw) > REQUEST_BYTES:
            raise GuardViolation('run_code request byte limit')
        try:
            request = json.loads(raw.decode('utf-8'), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            sequence, tool, args = request['seq'], request['tool'], request['args']
            if (set(request) != {'seq', 'tool', 'args'} or type(sequence) is not int
                    or not 1 <= sequence <= 50 or not isinstance(tool, str) or len(tool) > 256
                    or not isinstance(args, dict)):
                raise ValueError
        except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
            raise GuardViolation('run_code request framing refused') from None
        if tool == 'ws_write' and args.get('files') is not None:
            # The bridge keeps the single form (its read evidence is per file, read_sources); a script loops at no cost
            return {'error': 'In run_code, ws_write takes one file per call (path and content): call it once for each file.'}
        from agentogami.capabilities.tasks.workbench import FILE_TOOLS
        if tool in FILE_TOOLS and args.get('task') is None and isinstance(self.outer.action.prepared.args.get('task'), str):
            # A file call of the script that leaves `task` out works on run_code's own task; recorded so, before it runs
            args = {**args, 'task': self.outer.action.prepared.args['task']}
        row, fresh = await self.records.begin(sequence, tool, args)
        # Current authority is checked even when replaying an already delivered
        # result. The script's claimed name never adds a tool to the registry.
        declaration = self.kernel.registry.resolve(tool)
        permitted = (declaration is not None and (declaration.effect is EffectClass.READ
            or tool in {'ws_write', 'ws_edit'} and declaration.effect is EffectClass.WRITE_IDEMPOTENT)
            and tool in self.ctx.available_tool_names)
        parent = self.outer.action.prepared
        if permitted and parent.preconditions.get('workbench') is True:
            # RF-19: code on the designer's workbench reaches only the workbench's own file tools on the workbench itself,
            # never web_fetch, a connector, the SQL kit or another task's files by proxy (capabilities/tasks/workbench.py).
            from agentogami.capabilities.tasks.workbench import BRIDGE_TOOLS
            permitted = tool in BRIDGE_TOOLS and args.get('task') == parent.args['task']
        if not fresh:
            async with self.outputs.units(self.records.scope) as uow:
                run = await self.prove(uow)
                if not permitted:
                    return {'error': 'Tool is not available in run_code'}
                prepared = self._prepared.get(row['tool_call_id'])
                if prepared is None:
                    return {'error': 'RPC response is unavailable for replay'}
                try:
                    current = await current_requester(self.kernel.admission.authority, run.principal, declaration)
                except PolicyRefusal:
                    return {'error': 'Current authority does not permit this tool'}
                revision = await current_revision(uow)
                if revision is None:
                    return {'error': 'Current policy is unavailable'}
                decision = _evaluate(self.ctx.deps.identity.model_copy(update={'principal': current.principal}),
                    prepared, scope=run.scope, tool=declaration, policy=PolicySpec.model_validate(revision.content),
                    conditional_default=self.kernel._conditional_approval_defaults.get(tool))
                if isinstance(decision, Ask):
                    return {'error': 'approval_required'}
                if not isinstance(decision, Allow):
                    return {'error': 'Current policy does not permit this tool'}
                sql_tools = getattr(self.kernel, '_sql_tools', None)
                if sql_tools is not None and sql_tools.handles(tool):
                    try:
                        await sql_tools.replay(uow, self.outer, prepared)
                    except Exception:
                        return {'error': 'rows_not_approved'}
            return row['result']
        else:
            async def verify(uow, principal, prepared, spec):
                await self.records.check(uow, row, principal, prepared, spec)
            async def decide(prepared, spec):
                async with self.outputs.units(self.records.scope) as uow:
                    await self.records.check(uow, row, self.ctx.deps.identity.principal, prepared, spec)
                    self._prepared[row['tool_call_id']] = prepared
                    run = await uow.runs.get(self.ctx.deps.identity.run_id)
                    try:
                        current = await current_requester(self.kernel.admission.authority, run.principal, spec)
                    except PolicyRefusal:
                        return Deny(reason='Current authority does not permit this tool')
                    revision = await current_revision(uow)
                    if revision is None:
                        return Deny(reason='Current policy is unavailable')
                    return _evaluate(self.ctx.deps.identity.model_copy(update={'principal': current.principal}),
                        prepared, scope=run.scope, tool=spec, policy=PolicySpec.model_validate(revision.content),
                        conditional_default=self.kernel._conditional_approval_defaults.get(tool))
            async def reads(uow, run, task, path, file, content):
                return await self.read_sources(row, uow, run, task, path, file, content)
            with child_call(self.outer, row['tool_call_id'], tool, verify, decide, allowed=permitted, reads=reads):
                try:
                    call = ToolCallPart(tool, args, row['tool_call_id'])
                    if not permitted:
                        async def never(_):
                            raise GuardViolation('unavailable RPC tool cannot execute')
                        context = replace(self.ctx, tool_call_id=row['tool_call_id'], tool_name=tool,
                            tool_call_approved=False, tool_call_metadata=None)
                        result = await self.kernel.wrap_tool_execute(context, call=call,
                            tool_def=ToolDefinition(name=tool), args=args, handler=never)
                    else:
                        validated = await self.ctx.tool_manager.validate_tool_call(call, wrap_validation_errors=False)
                        result = await self.ctx.tool_manager.execute_tool_call(validated, wrap_validation_errors=False)
                except (ValidationError, ModelRetry):
                    result = {'error': 'Invalid tool arguments'}
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
        if len(encoded) > RESULT_BYTES:
            result = {'error': 'Tool result exceeds the run_code response limit'}
        await self.records.finish(row, result)
        from agentogami.kernel.dispatch.prepare import canonical_json
        self._results[row['tool_call_id']] = hashlib.sha256(canonical_json(result).encode()).hexdigest()
        return result
