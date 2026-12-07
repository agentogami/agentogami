"""04.54 / design 8.1, 8.3: private PR pre-send journal, sole SQL writer.

These primitives carry no outbound permission. The private host PR service must
hold its current run/operation/policy/task fence, then COMMIT a successful claim
before any send. A duplicate claim is observation only, even after worker loss.
Core operation state and outcomes remain dispatch-owned.
"""
import json

from sqlalchemy import CheckConstraint, Column, MetaData, PrimaryKeyConstraint, Table, Text, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert

from agentogami.contracts import GuardViolation
from agentogami.kernel.dispatch.prepare import canonical_json
from agentogami.kernel.state.repositories import in_scope


phases = Table('pr_phases', MetaData(),
    *(Column(name, Text, nullable=False) for name in ('client_id', 'tenant_id', 'op_id', 'digest', 'step', 'state')),
    Column('request', JSONB, nullable=False), Column('receipt', JSONB(none_as_null=True)),
    PrimaryKeyConstraint('client_id', 'tenant_id', 'op_id', 'step', name='pk_pr_phases'),
    CheckConstraint("state IN ('begun','finished')", name='ck_pr_phase_state'),
    CheckConstraint("(state = 'begun') = (receipt IS NULL)", name='ck_pr_phase_receipt'),
    schema='cap_exec')


class PrPhases:
    async def _row(self, uow, op_id, step):
        if uow.scope.tenant_id is None:
            raise GuardViolation('PR phase requires tenant scope')
        return (await uow.session.execute(select(phases).where(*in_scope(phases, uow.scope),
            phases.c.op_id == op_id, phases.c.step == step).with_for_update())).mappings().first()

    async def claim(self, uow, op_id, digest, step, request):
        # Adapt reference@bc909070 agent_run_repo.py:reap_stale_run (774-815):
        # begun without a result stays unknown; never infer permission to replay.
        # Existing ExecutionJournal.begin supplies the commit-before-effect rule.
        request = json.loads(canonical_json(request))
        if uow.scope.tenant_id is None:
            raise GuardViolation('PR phase requires tenant scope')
        added = (await uow.session.execute(insert(phases).values(
            client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id, op_id=op_id,
            digest=digest, step=step, request=request, state='begun').on_conflict_do_nothing(
                index_elements=['client_id', 'tenant_id', 'op_id', 'step']).returning(phases.c.step))).first()
        row = await self._row(uow, op_id, step)
        if row['digest'] != digest or canonical_json(row['request']) != canonical_json(request):
            raise GuardViolation('PR phase differs from its immutable approved plan')
        return added is not None

    async def read(self, uow, op_id, digest, step):
        row = await self._row(uow, op_id, step)
        if row is None:
            return None
        if row['digest'] != digest:
            raise GuardViolation('PR phase differs from its immutable approved plan')
        return row['state'], row['receipt']

    async def finish(self, uow, op_id, digest, step, receipt):
        receipt = json.loads(canonical_json(receipt))
        row = await self._row(uow, op_id, step)
        if row is None or row['digest'] != digest or receipt is None:
            raise GuardViolation('PR phase has no matching committed intent')
        if row['state'] == 'finished':
            if canonical_json(row['receipt']) != canonical_json(receipt):
                raise GuardViolation('PR phase already has a different terminal receipt')
            return
        await uow.session.execute(update(phases).where(*in_scope(phases, uow.scope),
            phases.c.op_id == op_id, phases.c.step == step).values(state='finished', receipt=receipt))
