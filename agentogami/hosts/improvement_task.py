"""One host-made improvement task per committed build, authorized by the client's build approval.

The improvement loop's critic runs as runs of a task (hosts/quality_critic_run.py: TaskStarter claims, the task's spend
limit and run count), and the loop's rounds are counted on it. The real designer could not make that task (create_task
needs the client's words and a card for more than one run; the build's self-test task holds evaluation claims, which no
other claim may follow), so the loop never started. Under the client confirms once, on the build card, so the host
makes the improvement task itself, beside the self-test task and like it (hosts/self_test_task.py): at the self-test's
admission, from trusted state only, one per build approval (its id is derived from that approval, so a replay reuses it),
owned by the workspace owner, scoped to the improvement tools, linked to the designer's conversation, with the card's
self-test cap as its spend limit and the loop's rounds as its run count. Nothing the model sends names or shapes it.

The task has no work of its own: no initial run is ever started for it (the task scan skips it, as it skips the self-test
task), and its first claim is the critic's (hosts/task_starter.py). It is closed when the build changes: the next build's
self-test admission stops the earlier builds' improvement tasks of the same conversation, and the improvement host refuses
one that is not the committed build's (hosts/brain_improvement.py).
"""
from __future__ import annotations

from sqlalchemy import and_, func, select

from agentogami.capabilities.quality.findings import MAX_VERDICT_FLAGS
from agentogami.capabilities.quality.improvement import MAX_ROUNDS
from agentogami.capabilities.tasks.adapter import fingerprint
from agentogami.capabilities.tasks.host_tasks import insert_host_task, move_host_task
from agentogami.hosts.self_test_task import SCHEMA
from agentogami.hosts.task_schema import links, tasks
from agentogami.kernel.state.repositories import in_scope

ORIGIN = 'improvement'
IMPROVEMENT_TOOLS = ('improvement_step', 'ask_critic', 'edit_candidate')
OBJECTIVE = 'Improvement of the built agent'
# review 1 (2): the claims the case writer may make on a build's improvement task, on top of the loop's rounds, so it never
# takes one of them; its claims are not counted as rounds (`improvement_fact`). two, its request and one more at a later
# staging after a failure that passes; a task made with one (before ) gives the writer no second try
WRITER_CLAIMS = 2
# The claims 's second looks may make on a build's improvement task, on top of the rounds and the writer's:
# one per verdict flag one diagnosis keeps (findings.MAX_VERDICT_FLAGS), tagged and not counted as rounds, so a diagnosis never
# takes the claims the brain's ask_critic and the autopilot's rounds need. A task made before (fewer `max_runs`) has none.
LOOK_CLAIMS = MAX_VERDICT_FLAGS
# The states an improvement task may be in while its build is the committed one; it is never `done` by itself.
LIVE = frozenset({'open', 'active', 'waiting', 'verifying', 'paused'})


def improvement_task_id(client_id, tenant_id, approval_id):
    """The one improvement task of a build approval: the same id on every admission and replay."""
    return 'task_' + fingerprint([client_id, tenant_id, ORIGIN, approval_id])


async def improvement_task(uow, run, approval_id, *, spend_limit, max_runs=MAX_ROUNDS + WRITER_CLAIMS + LOOK_CLAIMS):
    """The task id of this build approval's improvement task, made on `uow` the first time (owner, scope, link, limits).
    The earlier builds' improvement tasks of the same conversation are stopped (the build changed)."""
    task_id = improvement_task_id(run.client_id, run.tenant_id, approval_id)
    found = (await uow.session.execute(select(tasks.c.task_id).where(
        *in_scope(tasks, uow.scope), tasks.c.task_id == task_id).with_for_update())).first()
    if found is not None:
        return task_id
    earlier = (await uow.session.execute(select(tasks.c.task_id).join(links, (links.c.client_id == tasks.c.client_id)
        & (links.c.tenant_id == tasks.c.tenant_id) & (links.c.task_id == tasks.c.task_id)).where(
        *in_scope(tasks, uow.scope), links.c.kind == 'conversation', links.c.target == run.session_id,
        tasks.c.source_message['origin'].astext == ORIGIN, tasks.c.state.in_(sorted(LIVE))))).scalars().all()
    for stale in earlier:
        await move_host_task(uow.session, SCHEMA, client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id,
            task_id=stale, state='stopped', waiting_reason='superseded', from_states=LIVE)
    scope = run.scope.model_dump(mode='json')
    scope['allowed_tools'] = sorted(set(scope['allowed_tools']) & set(IMPROVEMENT_TOOLS))
    source = {'run_id': run.run_id, 'origin': ORIGIN, 'approval_id': approval_id}
    common = {'client_id': run.client_id, 'tenant_id': run.tenant_id, 'revision': 0}
    # The rows go through the tasks capability's own writer (the single-writer map: cap_tasks is capabilities/tasks').
    await insert_host_task(uow.session, SCHEMA, common=common,
        task=dict(task_id=task_id, owner_subject_id=run.principal.subject_id,
            principal=run.principal.model_dump(mode='json'), members=[], repository=None, base_revision=None,
            objective=OBJECTIVE, source_message=source, constraints=[], done_criteria=[], state='open',
            waiting_reason=None, scope_snapshot=scope, spend_limit=spend_limit, max_runs=max_runs, auto_resume=False,
            auto_resume_operation=None, execution_scope_operation=None, resume_cap=0,
            task_session_id='task_session_' + task_id, creation_key=ORIGIN + ':' + approval_id,
            fingerprint=fingerprint({'source': source, 'scope': scope, 'spend_limit': spend_limit,
                                     'max_runs': max_runs})),
        link=dict(link_id=fingerprint([task_id, 'conversation', run.session_id]), task_id=task_id,
                  kind='conversation', target=run.session_id))
    return task_id


async def rest_improvement_task(uow, task_id):
    """After a critic run, a host-made improvement task waits again (`open`), so it holds no place in the person's cap
    of active tasks (H2). Any other task is left as it is."""
    origin = (await uow.session.execute(select(tasks.c.source_message['origin'].astext).where(
        *in_scope(tasks, uow.scope), tasks.c.task_id == task_id))).scalar()
    if origin != ORIGIN:
        return False
    return await move_host_task(uow.session, SCHEMA, client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id,
        task_id=task_id, state='open', from_states=frozenset({'active'}))


def is_improvement_task(task) -> bool:
    """Whether a task row is a build approval's host-made improvement task: its origin, and its id the one the host derives
    from its approval (`task_controls.host_build_task`), so a task the model made never passes whatever its source says."""
    from agentogami.hosts.task_controls import host_build_task
    return (task.get('source_message') or {}).get('origin') == ORIGIN and host_build_task(task)


async def renew_improvement_window(uow, task, *, now, window_s, room) -> bool:
    """The improvement task's time window, renewed at each of its claims (the critic's, a round's).

    The task's scope snapshot kept the deadline of the run whose self-test admission made it (that run's hour), and its claims
    and the task scan read it: on Stack 1 (2026-11-03, read-only) all 56 improvement tasks that were not superseded were
    `paused` / `limits` with no claim, one hour after they were made, so no critic run could start later. The task has no work
    of its own and lives while its build is the committed one: each claim gives it `now` + `window_s` (the deployment's
    run deadline, the same length its first run's window had) when that is later, never earlier. A task the host paused for
    `limits` while its runs and spend still have `room` was paused for that deadline alone, and is opened again; a pause for its
    runs or spend, the person's own pause and any other state are left as they are. True when the row changed (revision + 1:
    the caller reads it again under its lock). Ported with changes from hermes-agent@0a374d16 hermes_cli/kanban_db.py:
    unblock_task, which puts a task back to work but RESETS consecutive_failures (keeping only its block counters against an
    unblock/re-block loop): here no counter is reset, every claim still counts against max_runs and spend_limit, so a renewal
    can never become an unbounded loop (round-10 review)."""
    from datetime import timedelta
    from agentogami.capabilities.tasks.mutations import LIMITS_PAUSE
    from agentogami.contracts import RunScope
    if not is_improvement_task(task) or task['state'] not in LIVE:
        return False
    current = RunScope.model_validate(task['scope_snapshot'])
    later = now + timedelta(seconds=window_s)
    expired_pause = task['state'] == 'paused' and task['waiting_reason'] == LIMITS_PAUSE and room
    if current.deadline >= later and not expired_pause:
        return False
    snapshot = (task['scope_snapshot'] if current.deadline >= later
                else current.model_copy(update={'deadline': later}).model_dump(mode='json'))
    return await move_host_task(uow.session, SCHEMA, client_id=task['client_id'], tenant_id=task['tenant_id'],
        task_id=task['task_id'], state='open' if expired_pause else task['state'],
        waiting_reason=None if expired_pause else task['waiting_reason'], from_states=frozenset({task['state']}),
        scope_snapshot=snapshot)


async def improvement_fact(conn, scope, task_id):
    """(task id, rounds used, rounds allowed) of a host-made improvement task, or None when it does not exist: its rounds
    are its claims (each critic run is one), its allowance its run count."""
    from agentogami.hosts.task_start_schema import starts
    row = (await conn.execute(select(tasks.c.max_runs, tasks.c.state, tasks.c.source_message).where(
        *in_scope(tasks, scope), tasks.c.task_id == task_id))).mappings().first()
    if row is None or (row['source_message'] or {}).get('origin') != ORIGIN or row['state'] not in LIVE:
        return None
    from agentogami.hosts.quality_critic_run import LOOK_TAG, WRITER_TAG
    from agentogami.hosts.quality_starter import CRITIC_WAKE_PREFIX
    from sqlalchemy import or_
    used = (await conn.execute(select(starts.c.seq).where(*in_scope(starts, scope), starts.c.task_id == task_id,
        starts.c.status != 'retired', or_(starts.c.wake_key.is_(None), and_(
            starts.c.wake_key.not_like(CRITIC_WAKE_PREFIX + WRITER_TAG + '%'),
            starts.c.wake_key.not_like(CRITIC_WAKE_PREFIX + LOOK_TAG + '%')))))).all()
    # The case writer's claim is not a round (nor a second look's); the task shows the loop's rounds only
    allowed = min(row['max_runs'], MAX_ROUNDS)   # Also a task made with fewer writer claims (before )
    return task_id, len(used), allowed


async def look_room(conn, scope, task_id) -> int:
    """How many second looks the build's improvement task may still pay for: its own LOOK_CLAIMS (none on a task made
    before them, whose `max_runs` holds only the rounds and the writer's) less the looks it made."""
    from sqlalchemy import func
    from agentogami.hosts.quality_critic_run import LOOK_TAG
    from agentogami.hosts.quality_starter import CRITIC_WAKE_PREFIX
    from agentogami.hosts.task_start_schema import starts
    max_runs = (await conn.execute(select(tasks.c.max_runs).where(*in_scope(tasks, scope), tasks.c.task_id == task_id))).scalar()
    if max_runs is None:
        return 0
    used = (await conn.execute(select(func.count()).select_from(starts).where(*in_scope(starts, scope),
        starts.c.task_id == task_id, starts.c.status != 'retired',
        starts.c.wake_key.like(CRITIC_WAKE_PREFIX + LOOK_TAG + '%')))).scalar_one()
    return max(0, min(LOOK_CLAIMS, max_runs - MAX_ROUNDS - WRITER_CLAIMS) - used)


async def committed_improvement_task(kernel, products, principal, workspace_id, *, authority):
    """The id of the committed build's improvement task (derived from the build card's approval), or None when there is no
    committed build or its approval cannot be proven. The task itself exists once that build's self-test was admitted."""
    import asyncio
    from agentogami.contracts import GuardViolation, NotFound
    from agentogami.hosts.build_approval import build_approval, committed_build_keys
    from agentogami.kernel.policy import scope_of
    try:
        found = await asyncio.to_thread(committed_build_keys, products, principal, workspace_id,
                                        client_root=kernel.client.root)
        if found is None:
            return None
        async with kernel.host.units(scope_of(principal)) as uow:
            approval = await build_approval(uow, principal, workspace_id, found[2], authority=authority)
    except (GuardViolation, NotFound, ValueError):
        return None
    return improvement_task_id(principal.client_id, principal.tenant_id, approval.approval_id)


async def active_work(uow, task_ids):
    """(kind, when its oldest run began) of the runs that have not ended among those the given tasks started (a claim's whole run tree, a
    child included: the proof `task_accounting.quiescent_usage` refuses a next start on), or None when every one has ended. Read from the
    recorded rows, so the Improve panel shows what a second start would be refused for (`TaskAccountingActive`). The kind is the tag
    of the claim, which only the engine writes: the platform's own critic after a self-test and its second looks are `diagnosis`,
    its case writer `test_questions`, everything else an improvement round. A round is named before those."""
    from agentogami.hosts.quality_critic_run import DIAGNOSIS_TAG, LOOK_TAG, WRITER_TAG
    from agentogami.hosts.quality_starter import CRITIC_WAKE_PREFIX
    from agentogami.hosts.task_accounting import TERMINAL
    from agentogami.hosts.task_start_schema import starts
    from agentogami.kernel.state import tables
    if not task_ids:
        return None
    claimed, run = tables.runs.alias('claimed'), tables.runs
    rows = (await uow.session.execute(select(starts.c.wake_key, func.min(run.c.created_at)).join(claimed, and_(
        *in_scope(claimed, uow.scope), claimed.c.run_id == starts.c.run_id)).join(run, and_(
        *in_scope(run, uow.scope), run.c.root_run_id == claimed.c.root_run_id)).where(*in_scope(starts, uow.scope),
        starts.c.task_id.in_(sorted(task_ids)), run.c.status.not_in(sorted(TERMINAL))).group_by(starts.c.wake_key))).all()
    tagged = (((CRITIC_WAKE_PREFIX + DIAGNOSIS_TAG, CRITIC_WAKE_PREFIX + LOOK_TAG), 'diagnosis'),
              ((CRITIC_WAKE_PREFIX + WRITER_TAG,), 'test_questions'))
    begun = {}
    for wake, started in rows:
        kind = next((name for prefixes, name in tagged if (wake or '').startswith(prefixes)), 'improvement')
        begun[kind] = min(started, begun.get(kind, started))
    return next(((kind, begun[kind]) for kind in ('improvement', 'diagnosis', 'test_questions') if kind in begun), None)
