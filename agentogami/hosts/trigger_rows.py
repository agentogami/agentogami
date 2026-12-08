"""04.81: bounded private occurrence writer; no schedule/task/kernel writes.

Pattern from TaskStarter's existing task_starter_rows writer. The scheduler
holds the schedule lock; every transition binds the frozen scoped occurrence.
"""
from sqlalchemy import insert, update

from agentogami.contracts import GuardViolation
from agentogami.hosts.trigger_schema import occurrences
from agentogami.kernel.state.repositories import in_scope


async def insert_occurrence(uow, values):
    if (values['client_id'], values['tenant_id']) != (uow.scope.client_id, uow.scope.tenant_id):
        raise GuardViolation('occurrence scope differs')
    await uow.session.execute(insert(occurrences).values(**values))


def _exact(uow, claim):
    return (*in_scope(occurrences, uow.scope),
        occurrences.c.schedule_id == claim.schedule_id,
        occurrences.c.scheduled_for == claim.scheduled_for,
        occurrences.c.request_key == claim.request_key,
        occurrences.c.revision == claim.revision)


async def skip_occurrence(uow, occurrence):
    """W11b review: a pending occurrence past its grace under `skip` is recorded skipped (no run); the scheduler holds
    the schedule lock."""
    skipped = (await uow.session.execute(update(occurrences).where(
        *in_scope(occurrences, uow.scope), occurrences.c.occurrence_id == occurrence['occurrence_id'],
        occurrences.c.status == 'pending', occurrences.c.run_id.is_(None))
        .values(status='skipped').returning(occurrences.c.occurrence_id))).scalar_one_or_none()
    if skipped != occurrence['occurrence_id']:
        raise GuardViolation('trigger occurrence already changed')


async def bind_occurrence(uow, claim, run_id):
    bound = (await uow.session.execute(update(occurrences).where(
        *_exact(uow, claim), occurrences.c.status == 'pending', occurrences.c.run_id.is_(None))
        .values(status='admitted', run_id=run_id).returning(occurrences.c.run_id))).scalar_one_or_none()
    if bound != run_id:
        raise GuardViolation('trigger occurrence already changed')


async def set_delivery(uow, claim, run_id, status):
    if status not in {'failed', 'delivered'}:
        raise GuardViolation('invalid trigger delivery status')
    previous = ('pending', 'failed', 'delivered') if status == 'delivered' else ('pending', 'failed')
    changed = (await uow.session.execute(update(occurrences).where(*_exact(uow, claim),
        occurrences.c.status == 'admitted', occurrences.c.run_id == run_id,
        occurrences.c.delivery_status.in_(previous)).values(delivery_status=status)
        .returning(occurrences.c.run_id))).scalar_one_or_none()
    if changed != run_id:
        raise GuardViolation('trigger delivery state changed')
