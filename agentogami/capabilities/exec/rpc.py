"""04.56 / design8.1: sole writer for durable cap_exec.rpc requests.

Ported from hermes-agent@0a374d167 tools/code_execution_rpc.py:_handle_rpc_request
with changes: reference-style run locking, budget counting and immutable replay rows
replace a process-local list. A started request never grants resend permission.
"""
import hashlib

from sqlalchemy import Column, Integer, MetaData, Table, Text, insert, select, update
from sqlalchemy.dialects.postgresql import JSONB

from agentogami.contracts import EffectClass, GuardViolation, RunFence
from agentogami.kernel.dispatch.prepare import canonical_json
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.repositories import OperationRepository, in_scope

rpc = Table('rpc', MetaData(),
    *(Column(name, Text, nullable=False) for name in (
        'client_id', 'tenant_id', 'run_id', 'parent_op_id', 'tool_call_id', 'tool', 'request_hash', 'state')),
    Column('sequence', Integer, nullable=False), Column('generation', Integer, nullable=False),
    Column('args', JSONB, nullable=False), Column('result', JSONB(none_as_null=True)),
    Column('result_hash', Text), schema='cap_exec')

_REQUEST_FIELDS = ('client_id', 'tenant_id', 'run_id', 'parent_op_id', 'tool_call_id',
    'sequence', 'generation', 'tool', 'args', 'request_hash')


def request_hash(tool, args):
    return hashlib.sha256(canonical_json({'tool': tool, 'args': args}).encode('utf-8')).hexdigest()


async def interrupted_child(uow, run, operation):
    """Authenticate private durable linkage for UNKNOWN recording, never resend.

    reference@bc909070 agent_run_repo.py:reap_stale_run marks interrupted work unknown
    without replay. Unlike a live child ticket, this proof grants no execution.
    The caller holds the recovered run fence; this module owns the RPC records.
    """
    from agentogami.kernel.dispatch.prepare import action_digest, op_id_for
    row = (await uow.session.execute(select(rpc).where(*in_scope(rpc, uow.scope),
        rpc.c.run_id == run.run_id, rpc.c.tool_call_id == operation.tool_call_id))).mappings().one_or_none()
    if row is None:
        return False
    parent = await OperationRepository(uow.session, uow.scope).get(row['parent_op_id'])
    call_id = 'rpc-' + hashlib.sha256((parent.op_id + ':' + str(row['sequence'])).encode()).hexdigest()
    child = operation.model_dump(mode='json')
    outer = parent.model_dump(mode='json')
    if (row['state'] != 'started' or row['generation'] != operation.generation
            or operation.generation != parent.generation or not operation.generation < run.generation
            or (operation.client_id, operation.tenant_id) != (run.client_id, run.tenant_id)
            or (parent.client_id, parent.tenant_id) != (run.client_id, run.tenant_id)
            or operation.run_id != run.run_id or parent.run_id != run.run_id
            or parent.tool != 'run_code' or parent.tool_version != '1' or parent.effect is not EffectClass.EXECUTE
            or operation.tool not in {'ws_write', 'ws_edit'} or operation.tool_version != '1'
            or operation.effect is not EffectClass.WRITE_IDEMPOTENT
            or row['tool_call_id'] != call_id or row['tool'] != operation.tool
            or canonical_json(row['args']) != canonical_json(child['args'])
            or row['request_hash'] != request_hash(row['tool'], row['args'])
            or operation.op_id != op_id_for((run.run_id, call_id))
            or parent.op_id != op_id_for((run.run_id, parent.tool_call_id))
            or child['args'].get('task') != outer['args'].get('task')
            or parent.resource_key != 'exec:task:' + str(outer['args'].get('task'))
            or any(op.digest != action_digest(run.principal, tool=op.tool, version=op.tool_version,
                args=stored['args'], resource=op.resource_key, preconditions=stored['preconditions'])
                for op, stored in ((operation, child), (parent, outer)))):
        raise GuardViolation('interrupted run_code child differs from its durable request')
    # Workspace keys are content fingerprints, not op_ids. The existing outcome
    # writer authenticates that original immutable key and its admitted attempt.
    return True


class CodeRequests:
    def __init__(self, *, outer, units, prove):
        self.outer, self.units, self.prove = outer, units, prove
        self.identity = outer.ctx.deps.identity
        self.scope = scope_of(self.identity.principal)
        self.parent = outer.action.prepared.op_id

    async def row(self, uow, sequence):
        return (await uow.session.execute(select(rpc).where(*in_scope(rpc, self.scope),
            rpc.c.parent_op_id == self.parent, rpc.c.sequence == sequence))).mappings().first()

    async def begin(self, sequence, tool, args):
        async with self.units(self.scope) as uow:
            # Run/policy/control locks precede the shared budget count, which
            # precedes the parent operation/task proof. A failed proof rolls
            # back the count and request together; it never grants execution.
            run = await self.outer.kernel.admission.fence(uow,
                RunFence(run_id=self.identity.run_id, generation=self.identity.generation))
            from agentogami.kernel.policy.revisions import current_revision
            await current_revision(uow)
            await self.outer.kernel.budget._check_admission(uow, run)
            prior = await self.row(uow, sequence)
            digest = request_hash(tool, args)
            if prior is not None:
                if (prior['run_id'] != self.identity.run_id or prior['request_hash'] != digest
                        or prior['generation'] != self.identity.generation
                        or prior['tool_call_id'] != 'rpc-' + hashlib.sha256((self.parent + ':' + str(sequence)).encode()).hexdigest()
                        or prior['tool'] != tool or prior['args'] != args):
                    raise GuardViolation('run_code sequence arguments changed')
                if prior['state'] != 'completed':
                    raise GuardViolation('run_code child outcome requires reconciliation')
                if prior['result_hash'] != hashlib.sha256(canonical_json(prior['result']).encode()).hexdigest():
                    raise GuardViolation('run_code stored result changed')
                await self.prove(uow)
                return prior, False
            from agentogami.kernel.budget import Refused
            counted = await self.outer.kernel.budget.count_tool_calls(uow, self.identity.run_id, 1)
            if isinstance(counted, Refused):
                self.outer.ctx.deps.stop.set(str(counted.reason))
                raise counted.stop()
            await self.prove(uow)
            call_id = 'rpc-' + hashlib.sha256((self.parent + ':' + str(sequence)).encode()).hexdigest()
            row = dict(client_id=self.scope.client_id, tenant_id=self.scope.tenant_id,
                run_id=self.identity.run_id, parent_op_id=self.parent, sequence=sequence,
                tool_call_id=call_id, tool=tool, args=args, request_hash=digest,
                generation=self.identity.generation, state='started', result=None, result_hash=None)
            await uow.session.execute(insert(rpc).values(**row))
        return row, True

    async def finish(self, row, result):
        async with self.units(self.scope) as uow:
            await self.prove(uow)
            changed = await uow.session.execute(update(rpc).where(*in_scope(rpc, self.scope),
                *(rpc.c[key] == row[key] for key in _REQUEST_FIELDS),
                rpc.c.state == 'started').values(state='completed', result=result,
                    result_hash=hashlib.sha256(canonical_json(result).encode()).hexdigest()))
            if changed.rowcount != 1:
                raise GuardViolation('run_code result lost its request ownership')

    async def check(self, uow, row, principal, prepared, tool):
        from agentogami.kernel.dispatch.prepare import action_digest, op_id_for
        await self.prove(uow)
        current = await self.row(uow, row['sequence'])
        stored = prepared.model_dump(mode='json')
        if (current is None or any(current[key] != row[key] for key in _REQUEST_FIELDS)
                or row['request_hash'] != request_hash(row['tool'], row['args'])
                or current['state'] != 'started' or current['generation'] != self.identity.generation
                or principal != self.identity.principal
                or prepared.call_key != (self.identity.run_id, row['tool_call_id'])
                or tool.name != row['tool'] or stored['args'] != row['args']
                or prepared.op_id != op_id_for(prepared.call_key)
                or prepared.tool != tool.name or prepared.tool_version != tool.version or prepared.effect != tool.effect
                or prepared.digest != action_digest(principal, tool=tool.name, version=tool.version,
                    args=stored['args'], resource=prepared.resource_key, preconditions=stored['preconditions'])):
            raise GuardViolation('run_code child differs from its durable request')
