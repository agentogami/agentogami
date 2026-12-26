"""04.99 (1)-(6): the improvement loop's trusted host. It reads stored facts and marks build tasks; it writes nothing else.

The loop has no table of its own. The rounds of one improvement task are the candidates whose `request.task`
names it (04.99 host editor, ordered by their admission time) and each round's stored 04.98 report card against
the committed build; `improvement.next_step` decides from those rows alone, so a restarted host resumes at the same
step and never repeats an approved change (the editor's op_id replay returns the existing candidate).

`begin_round` is the only caller of `mark_build_task`. The marker is written from host state, for a candidate that
is a current candidate of the committed build, BEFORE the model is started for the round (an unmarked build task
would complete as an ordinary task, review_0498_0493_whole 04.93 condition). The marker is immutable and binds one
candidate, so each candidate that is taken to the client gets its own build task.

Nothing here edits a case, a set, a fixture, a threshold or the live agent; the critic's findings reach the
candidate only through the typed editor, chosen by the brain.
"""
import asyncio
from dataclasses import dataclass

from sqlalchemy import and_, or_, select

from agentogami.capabilities.quality.candidate_rows import _record
from agentogami.capabilities.quality.improvement import MAX_ROUNDS, Round, counted, next_step, pins_of
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.store import _scope
from agentogami.capabilities.quality.tables import candidates, evaluation_jobs, evaluation_reports
from agentogami.contracts import GuardViolation, SpecRef
from agentogami.hosts.quality_target import candidate_of, proof_of
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.tables import operations


def ref_of(record) -> SpecRef:
    return SpecRef(client_id=record.scope.client_id, name=record.spec.name, version=record.spec.version,
                   spec_hash=record.spec_hash)


@dataclass(frozen=True)
class RoundPlan:
    """What the round's model run is given: the task, the marked candidate and the pins it must keep."""
    task_id: str
    workspace_id: str
    candidate: SpecRef
    objective: str


async def task_candidates(conn, scope, task_id):
    """The candidates edited under `task_id`, oldest admission first. A row that cannot be read is an error."""
    joined = candidates.outerjoin(operations, and_(operations.c.client_id == candidates.c.client_id,
        operations.c.tenant_id == candidates.c.tenant_id, operations.c.op_id == candidates.c.op_id))
    rows = (await conn.execute(select(candidates, operations.c.created_at).select_from(joined).where(
        *_scope(candidates, scope), candidates.c.payload['request']['task'].astext == task_id)
        .order_by(operations.c.created_at.asc().nulls_last(), candidates.c.candidate_id))).mappings().all()
    return [_record(row) for row in rows]


async def latest_evaluation(conn, scope, *refs):
    """The newest COMPLETED evaluation id of exactly this agent version in this scope, or None. `refs`: its SpecRef, or each one it was
    committed as (`committed_build.deployments_of`)."""
    rows = (await conn.execute(select(evaluation_jobs.c.evaluation_id, evaluation_reports.c.report)
        .join(evaluation_reports, and_(evaluation_reports.c.client_id == evaluation_jobs.c.client_id,
              evaluation_reports.c.tenant_id == evaluation_jobs.c.tenant_id,
              evaluation_reports.c.op_id == evaluation_jobs.c.op_id))
        .where(*_scope(evaluation_jobs, scope), evaluation_jobs.c.phase == 'completed',
               evaluation_reports.c.phase == 'completed',
               or_(*(evaluation_jobs.c.claim.contains({'request': {'agent_version': ref.model_dump(mode='json')}}) for ref in refs))))).mappings().all()
    ranked = sorted(((row['report'].get('completed_at') or '', row['evaluation_id']) for row in rows))
    return ranked[-1][1] if ranked else None


async def tested_set(conn, scope, *refs):
    """The set (its sha256) the newest stored self-test of exactly this agent version ran on, finished or with questions left ungraded,
    or None: whether the version was tested on the current questions, which `latest_evaluation` (a full result only) does not say."""
    rows = (await conn.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.report).where(
        *_scope(evaluation_reports, scope),
        or_(*(evaluation_reports.c.report.contains({'pins': {'agent_spec_ref': ref.model_dump(mode='json')}}) for ref in refs))))).all()
    newest = max(((row.report.get('completed_at') or '', row.evaluation_id, row.report['pins'].get('set_sha256')) for row in rows),
                 default=None)
    return None if newest is None else newest[2]


async def newest_retest(conn, scope, committed):
    """fix 3 (live uc22 turn 6): the newest finished evaluation of a candidate made from the committed build `committed` (a
    SpecRef as JSON), when it finished after every report of that build: {evaluation_id, task, candidate (SpecRef)}, else None.
    A round's retest is pinned to the candidate's own spec ref, so a read of the build's reports alone never sees it."""
    made = (await conn.execute(select(candidates.c.payload).where(*_scope(candidates, scope)))).scalars().all()
    refs = {}
    for payload in made:
        if (payload.get('request') or {}).get('base') != committed:
            continue   # a candidate of an earlier build is not what the brain works on now
        spec = payload.get('spec') or {}
        ref = {'client_id': scope.client_id, 'name': spec.get('name'), 'version': spec.get('version'),
               'spec_hash': payload.get('spec_hash')}
        refs[tuple(sorted(ref.items()))] = (ref, (payload.get('request') or {}).get('task'))
    if not refs:
        return None
    rows = (await conn.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.report).where(
        *_scope(evaluation_reports, scope)))).all()
    newest, build_last = None, ''
    for row in rows:
        pinned = (row.report.get('pins') or {}).get('agent_spec_ref')
        done = row.report.get('completed_at') or ''
        if pinned == committed:
            build_last = max(build_last, done)
            continue
        found = refs.get(tuple(sorted(pinned.items()))) if isinstance(pinned, dict) else None
        if found is not None and (newest is None or (done, row.evaluation_id) > newest[0]):
            newest = ((done, row.evaluation_id), found)
    if newest is None or newest[0][0] <= build_last:
        return None
    (_, evaluation_id), (ref, task) = newest
    return {'evaluation_id': evaluation_id, 'task': task, 'candidate': SpecRef.model_validate(ref)}


class QualityImprovement:
    def __init__(self, evaluation, *, units):
        self.evaluation, self.units = evaluation, units

    def _scope(self, actor, workspace_id):
        return QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
                            subject_id=actor.subject_id)

    async def baseline_pins(self, actor, workspace_id, baseline_evaluation_id):
        """The pins of the baseline evaluation of the committed build: what every round must keep (T04.99f)."""
        card = await self.evaluation.report_card(actor, workspace_id, baseline_evaluation_id)
        return pins_of(card)

    async def rounds(self, actor, workspace_id, task_id):
        await self.evaluation._human(actor, workspace_id)
        scope = self._scope(actor, workspace_id)
        async with self.units(scope_of(actor)) as uow:
            records = await task_candidates(uow.session, scope, task_id)
            found = [(record, await latest_evaluation(uow.session, scope, ref_of(record))) for record in records]
        result = []
        for record, evaluation_id in found:
            card = None if evaluation_id is None else await self.evaluation.report_card(actor, workspace_id, evaluation_id)
            result.append(Round(candidate_id=record.candidate_id, operations=record.request.operations, card=card))
        return tuple(result)

    async def step(self, actor, workspace_id, task_id, baseline_evaluation_id):
        """The loop's next step from stored rows only (resumable; no in-memory state)."""
        pins = await self.baseline_pins(actor, workspace_id, baseline_evaluation_id)
        return next_step(await self.rounds(actor, workspace_id, task_id), pins)

    async def begin_round(self, actor, workspace_id, task_id, baseline_evaluation_id, candidate, start_model):
        """Mark the task as the build task of `candidate`, THEN start the model for the round.

        `candidate` must be a current candidate of the committed build in this workspace (the same fence that
        admits its evaluation), one of the task's first MAX_ROUNDS candidates, and the loop must not have stopped
        unless this candidate is its best result. `start_model(plan)` is the host's starter of the round's model
        run; it is never called when the marker could not be written, and the marker exists when it is called.
        """
        await self.evaluation._human(actor, workspace_id)
        scope = self._scope(actor, workspace_id)
        every = await self.rounds(actor, workspace_id, task_id)
        inside = [item.candidate_id for item in counted(every)]
        step = next_step(every, await self.baseline_pins(actor, workspace_id, baseline_evaluation_id))
        async with self.units(scope_of(actor)) as uow:
            named = [record.candidate_id for record in await task_candidates(uow.session, scope, task_id)
                     if ref_of(record) == candidate]
        if not named or named[0] not in inside:
            raise GuardViolation('the round candidate is not one of the first ' + str(MAX_ROUNDS) + ' rounds of this task')
        if step.kind == 'stop' and step.best != named[0]:
            raise GuardViolation('the improvement loop already stopped (' + str(step.stop) + ')')
        proof = await asyncio.to_thread(self.evaluation._build_proof, actor, workspace_id)
        if proof is None:
            raise GuardViolation('an improvement round needs a committed build')
        async with self.units(scope_of(actor)) as uow:
            found = await candidate_of(uow.session, scope, candidate, proof[0], proof_of(proof[1]))
        if found is None:
            raise GuardViolation('the round candidate is not a current candidate of the committed build')
        await self.evaluation.mark_build_task(actor, task_id, workspace_id, candidate)
        plan = RoundPlan(task_id=task_id, workspace_id=workspace_id, candidate=candidate,
            objective='Raise this agent version\'s result on the pinned set without breaking a passing case: '
                      'evaluate the candidate and bring the client its report card and exact spec for approval.')
        return await start_model(plan)
