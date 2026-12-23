"""The self-test runs under one host-made task per committed build, authorized by the client's build approval.

An evaluation runs its cases as runs of a source task (hosts/quality_starter.py: TaskStarter claims, the task's spend
limit and run count). The real designer cannot make that task: create_task needs the objective verbatim in the client's
message (capabilities/tasks/adapter.py:create_conditions) and asks for a card for more than one run. Under the
client confirms once, on the build card, which carries the self-test cap; so the host makes the task itself, at
evaluation admission, from trusted state only: one per build approval (its id is derived from that approval, so a
replay reuses it), owned by the workspace owner, scoped to the evaluation tools, linked to the designer's conversation,
with the card's cap as its spend limit. Nothing the model sends names or shapes it.

Rows as capabilities/tasks/adapter.py:create_transaction writes them (task, todos, conversation link); changes: the
task id, creation key and source come from the build approval, not a model's call.
"""
from __future__ import annotations

from sqlalchemy import select

from agentogami.capabilities.quality.evaluation import TRIALS
from agentogami.capabilities.quality.tables import evaluation_jobs
from agentogami.capabilities.tasks.adapter import fingerprint
from agentogami.capabilities.tasks.host_tasks import insert_host_task, move_host_task
from agentogami.hosts.task_schema import links, tasks, todos
from agentogami.kernel.state.repositories import in_scope

SELF_TEST_TOOLS = ('eval_run', 'run_agent_test')
OBJECTIVE = 'Self-test of the built agent'
# The runs one evaluation of the largest set may claim (100 client cases of up to 32 scripted turns, each turn once more
# for the invalid retry, one judge run per case, and the safety pack; W2: each of them in up to TRIALS trials when the judge
# failed it): a bound, not a budget. The spend limit, the card's self-test cap, is what ends a self-test early.
MAX_RUNS = TRIALS * (100 * (2 * 32 + 1) + 8 * 3)


SCHEMA = {'tasks': tasks, 'todos': todos, 'links': links}
# The states the end of an evaluation leaves its task in: done (completed), partial (incomplete: the cap was reached, the
# test world was lost, or P55 the run that admitted the self-test ended without completing) and stopped (cancelled, or
# superseded by another build). None counts toward the person's cap of
# active tasks (hosts/task_controls.py ACTIVE), so a finished self-test frees its place. Only done and partial are reopened:
# a stopped task is a closed job's, or the person's own stop.
ENDED_BY_EVALUATION = frozenset({'done', 'partial'})
_LIVE = frozenset({'open', 'active', 'waiting', 'verifying', 'paused'})


def _with_later_deadline(snapshot, run):
    """The ended task's scope snapshot with the deadline of the run admitting the later evaluation, when that is later.

    Live Stack 1 (2026-11-03, build 3 of ws_729ff0ee2ce8): the snapshot kept the FIRST admitting run's deadline (12:18:40 plus
    the run's hour, 13:18:40); the client's re-run, admitted at 16:55:09, reopened the task already past it, so the scanner
    closed the job at once (`quality_starter.evaluation_closed`: a passed task deadline) as `cancelled` with no case run, and
    ending it `stopped` closed the build's self-test for good. A reopen is a new evaluation, so it gets the new run's window,
    as the task's first one got its first run's; the spend limit and run count stay as they are, still counting every claim the
    earlier evaluations made. Only ever later: a deadline is never moved earlier, and allowed tools and limits are untouched.
    Ported with changes from hermes-agent@0a374d16 hermes_cli/kanban_db.py:reopen_review_task (a reopen clears the run's time
    state, claim_expires and worker_started_at, and keeps consecutive_failures): here the window is the new run's deadline and the
    counters are the task's claims. Unlike Hermes' unblock_task, which resets consecutive_failures, no counter is ever reset."""
    from agentogami.contracts import RunScope
    deadline = run.scope.deadline
    if RunScope.model_validate(snapshot).deadline >= deadline:
        return None
    return {**snapshot, 'deadline': run.scope.model_dump(mode='json')['deadline']}


def self_test_task_id(client_id, tenant_id, approval_id):
    """The one self-test task of a build approval: the same id on every admission and replay."""
    return 'task_' + fingerprint([client_id, tenant_id, 'self-test', approval_id])


def weekly_task_id(client_id, tenant_id, approval_id, slot):
    """The host task of one weekly check (one per build approval and weekly slot): its spend limit is the weekly cap."""
    return 'task_' + fingerprint([client_id, tenant_id, 'weekly-check', approval_id, slot])


async def weekly_slot_of(uow, claim):
    """The weekly slot of the claim's task when it is the host task the weekly start made for this claim's own source run and
    build approval (read from the task row, never from the claim alone), else None."""
    source = (await uow.session.execute(select(tasks.c.source_message).where(*in_scope(tasks, uow.scope),
        tasks.c.task_id == claim.request.task))).scalar_one_or_none()
    slot = (source or {}).get('weekly')
    if (not isinstance(slot, str) or source.get('origin') != 'self-test' or source.get('approval_id') != claim.approval_id
            or source.get('run_id') != claim.run_id
            or claim.request.task != weekly_task_id(claim.scope.client_id, claim.scope.tenant_id, claim.approval_id, slot)):
        return None
    return slot


async def weekly_ran(uow, run, approval_id, slot):
    """Whether the weekly self-test of `slot` was already admitted by another run (its task exists, made for that run): a
    week's weekly check runs once, whichever run asks again. The same run's replay of its own admission is not another."""
    source = (await uow.session.execute(select(tasks.c.source_message).where(*in_scope(tasks, uow.scope),
        tasks.c.task_id == weekly_task_id(run.client_id, run.tenant_id, approval_id, slot)))).scalar_one_or_none()
    return source is not None and source.get('run_id') != run.run_id


async def self_test_task(uow, run, approval_id, *, spend_limit, max_runs, weekly=None):
    """The task id of this build approval's self-test, made on `uow` the first time (owner, scope, link, limits). With `weekly`
    (a slot), the weekly check's own task of that slot instead, whose spend limit is the weekly cap."""
    task_id = (self_test_task_id(run.client_id, run.tenant_id, approval_id) if weekly is None
               else weekly_task_id(run.client_id, run.tenant_id, approval_id, weekly))
    found = (await uow.session.execute(select(tasks.c.task_id, tasks.c.state, tasks.c.scope_snapshot).where(
        *in_scope(tasks, uow.scope), tasks.c.task_id == task_id).with_for_update())).mappings().first()
    if found is not None:
        if found['state'] in ENDED_BY_EVALUATION:
            # A later evaluation of the same build (one cap for the build's self-test: the claims it already made stay
            # counted against the task's spend limit and run count) reopens the task the last one ended (H2).
            await move_host_task(uow.session, SCHEMA, client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id,
                task_id=task_id, state='open', from_states=ENDED_BY_EVALUATION,
                scope_snapshot=_with_later_deadline(found['scope_snapshot'], run))
        return task_id
    scope = run.scope.model_dump(mode='json')
    scope['allowed_tools'] = sorted(set(scope['allowed_tools']) & set(SELF_TEST_TOOLS))
    source = {'run_id': run.run_id, 'origin': 'self-test', 'approval_id': approval_id,
              **({} if weekly is None else {'weekly': weekly})}
    common = {'client_id': run.client_id, 'tenant_id': run.tenant_id, 'revision': 0}
    # The rows go through the tasks capability's own writer (the single-writer map: cap_tasks is capabilities/tasks').
    await insert_host_task(uow.session, SCHEMA, common=common,
        task=dict(task_id=task_id, owner_subject_id=run.principal.subject_id,
            principal=run.principal.model_dump(mode='json'), members=[], repository=None, base_revision=None,
            objective=OBJECTIVE, source_message=source, constraints=[], done_criteria=[], state='open',
            waiting_reason=None, scope_snapshot=scope, spend_limit=spend_limit, max_runs=max_runs, auto_resume=False,
            auto_resume_operation=None, execution_scope_operation=None, resume_cap=0,
            task_session_id='task_session_' + task_id,
            creation_key='self-test:' + approval_id if weekly is None else 'weekly-check:' + approval_id + ':' + weekly,
            fingerprint=fingerprint({'source': source, 'scope': scope, 'spend_limit': spend_limit,
                                     'max_runs': max_runs})),
        link=dict(link_id=fingerprint([task_id, 'conversation', run.session_id]), task_id=task_id,
                  kind='conversation', target=run.session_id))
    return task_id


async def end_self_test_task(uow, claim, report):
    """The evaluation `claim` reached its terminal `report` (completed, or incomplete: cap_reached, cancelled, world_lost,
    superseded or source_ended): end the build approval's host-made self-test task in the same unit, unless another
    evaluation of the build is still open on it (H2). A request that named a task of its own (not the self-test task) is none
    of the host's to end."""
    task_id = self_test_task_id(claim.scope.client_id, claim.scope.tenant_id, claim.approval_id)
    if claim.request.task != task_id:
        if await weekly_slot_of(uow, claim) is None:
            return False
        task_id = claim.request.task   # A weekly check's own task ends with its one evaluation
    jobs = evaluation_jobs
    others = (await uow.session.execute(select(jobs.c.op_id).where(
        jobs.c.client_id == claim.scope.client_id, jobs.c.tenant_id == claim.scope.tenant_id,
        jobs.c.workspace_id == claim.scope.workspace_id, jobs.c.phase.in_(['admitted', 'running']),
        jobs.c.op_id != claim.op_id, jobs.c.claim['request']['task'].astext == task_id))).first()
    if others is not None:
        return False
    reason = report.report.get('incomplete_reason')
    # P55: `source_ended` (the brain's run was cancelled or failed after it admitted the self-test) leaves the task `partial`, not
    # `stopped`: the person only pressed Stop, and a stopped task is never reopened, so the build could not be self-tested again
    # until it was rebuilt. DECISION-NEEDED: should a self-test whose source run ended be re-runnable (partial, as here) or
    # closed for good (stopped, as a cancelled task)?
    state, waiting = (('done', None) if report.phase == 'completed' else
                      ('stopped', 'cancelled') if reason in ('cancelled', 'superseded') else
                      ('stopped', 'weekly_off') if reason == 'weekly_off' else ('partial', None))   
    if state != 'stopped' and reason != 'source_ended':
        # RF-21: a self-test of a build whose approval bound the autopilot window leaves the durable wake mark, in this same
        # unit as the report, so a crash before the wake loses nothing (hosts/autopilot.py wake_due reads and clears it). A
        # self-test whose source run the person stopped (P55 source_ended) wakes nothing: that is the client's stop.
        # review finding 3: only while the window this evaluation finds is open, or it is the one that closes it
        # D-893: with no window open for it, the mark asks for the turn that reports the result instead. The weekly check has its
        # own notice (hosts/quality_weekly.py), so it asks for none.
        from agentogami.hosts.autopilot import mark_wanted, report_mark, wake_mark
        if await mark_wanted(uow, claim, report):
            waiting = wake_mark(report.evaluation_id)
        elif await weekly_slot_of(uow, claim) is None:
            waiting = report_mark(report.evaluation_id)
    return await move_host_task(uow.session, SCHEMA, client_id=claim.scope.client_id, tenant_id=claim.scope.tenant_id,
        task_id=task_id, state=state, waiting_reason=waiting, from_states=_LIVE)
