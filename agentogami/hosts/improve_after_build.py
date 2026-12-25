"""Once a version is built, the designer keeps testing and improving it by
itself, and the client switches to a better version with their own click.

The owner: "when you are improving, you can say: it's built and I'm improving it, so the person sees it and decides to wait or not",
and, approving this: the designer keeps testing and fixing on its own after a version is built (and after Go live); when a better
version is built the client sees "an improved version is ready" and switches with one click; nothing changes on the live agent
without that click.

What the host does, all of it decided from stored rows (nothing here is the model's word):

* **One turn of the platform after a build.** The scanner's pass (`continue_due`, beside the autopilot's wakes) finds the builds of
  the last `LOOKBACK_S` whose `brain.build_agent` operation succeeded under the client's own card approval (a session grant or a
  restore is no build card), and starts ONE designer run in the conversation that ran the build, once that conversation is idle:
  the autopilot's own path (`Runtime._start_host_continuation`), origin `unclassified`, with the platform's fixed text
  `BUILT_INPUT` (facts, no steps: the facts block states the version and what its test found). Its request key is `BUILT_KEY` +
  the build's approval id, so a replay, a crash or a second worker admits nothing new.
* **Bounded** (`due`): only while the build is the committed one and its card left "fixing by itself" on (the autopilot window,
  open); not when a self-test of that build is already admitted (the autopilot's wake follows its end); never after a message of
  the client in that conversation since the build (the client has taken over); and at most `IMPROVE_TURNS` such turns in one
  conversation since the client's last own message (each further build needs the client's click on its card anyway). The
  ordinary budget admission and the start gate apply: a refused start starts nothing.
* **The client's turn wins.** A conversation runs one turn at a time (`session_busy`); when the client writes while the
  platform's turn is working (`admitted` or `running`), that turn is cancelled (`stop_for_client`) and the client's message,
  which Studio queues on the busy answer, is admitted as soon as it ends. A turn waiting on a card the client may still approve
  is left as it is.
* **Nothing is approved, built or live without the client.** The turn's origin is `unclassified`, so no approval, purpose
  confirmation, task or session grant can come from it (invariant 1); a rebuild it asks for stops at the build card
  (`brain.build_agent`'s approval, the client's HTTP request), and Go live stays the client's click on the exact build
  (`golive.py`), so the version the client put live keeps serving until they switch (`live_fact.earlier_live`).
* **It may test and fix in its own workbench.** keeps the workbench to a turn a person started; this one turn is the
  owner's own exception (`improving_turn`): it may write and run code in the designer's workbench and try the draft or the built
  agent, as the client's turn may, with the same staff and own-workspace checks. the autopilot's wake is the same
  exception (every build has a self-test, so its wake is the turn after the build that actually runs); any other turn the host
  starts by itself keeps 's refusal.

Benchmark: as `hosts/autopilot.py` (hermes-agent@0a374d16 hermes_cli/goals.py:GoalManager.evaluate_after_turn: a continuation is an
ordinary turn counted against a bound; codex@a956835 codex-rs/ext/goal/src/runtime.rs:continue_if_idle: only an idle conversation is
continued, re-read right before the launch). Changes: the trigger is a succeeded build, decided from the operation rows, and the
client's message cancels the platform's turn instead of waiting behind it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, select

from agentogami.hosts.autopilot import BUILD_TOOL, WAKE_INPUT
from agentogami.hosts.improve_on_feedback import RAISED_INPUT
from agentogami.hosts.promised_test import UNTESTED_INPUT
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest

log = logging.getLogger(__name__)

# What the platform's turn says. It is a platform event, not the client's words: the run's origin says so too. Facts only
# (fluid-brain.md section 3): what is built, what is the client's, what a better version becomes.
BUILT_INPUT = ('[Platform event, not a message from the client] A version of the agent is built and usable: the client can try it '
               'and may take it live at any time with their own click. The platform facts block states the version and what its '
               'test found. This turn is yours to test the agent and improve it where you judge it worth it, or to end it when '
               'nothing is. A better version reaches the client as a new build card; the live agent stays the version the client '
               'put live until they switch to the new one. The client writes in the language of their own messages in this '
               'conversation.')
BUILT_KEY = 'improve-after-build:'
EVENT = 'improve_after_build'   # the transcript's event part for the platform's text (hosts/workspace_transcripts.py)
# PROPOSED (docs/REFERENCE-PARAMETERS.md): the platform's turns after a build in one conversation since the client's last own
# message. Each further one follows a build the client approved on its card; three rounds is the improvement loop's own measure
# (04.99 MAX_ROUNDS) and the measured repairs took two to three builds (scoreboard uc22: 3 builds to 19/20).
IMPROVE_TURNS = 3
# PROPOSED (docs/REFERENCE-PARAMETERS.md): how far back the pass looks for a succeeded build. A build whose conversation
# stayed busy or whose start was refused for a day is not continued any more; the client's next message continues it.
LOOKBACK_S = 86_400.0
# The platform's own inputs, which are never the client's words (Resume block, project record, language detection, transcript).
# The turn on a live agent's new raised or flagged answers (hosts/improve_on_feedback.py) is one of them.
# So is the turn on a build whose promised self-test could not start (hosts/promised_test.py): it may make the missing test.
PLATFORM_INPUTS = (WAKE_INPUT, BUILT_INPUT, RAISED_INPUT, UNTESTED_INPUT)
# The platform turns a client's message cancels (`stop_for_client`). The autopilot's wake is not one: a cancelled wake closes its
# window as 'stopped', and its own window rule already ends at the client's message.
_STOPPED_FOR_CLIENT = (BUILT_INPUT, RAISED_INPUT, UNTESTED_INPUT)
_CANCELLABLE = ('admitted', 'running')


def due(*, window_open: bool, self_tested: bool, started: bool, person_after_build: bool, chain: int) -> bool:
    """Whether a succeeded build's conversation gets the platform's turn: the build's window is open (its card left fixing by
    itself on and nothing closed it), no self-test of it is admitted (its end wakes the designer instead), no turn was started for
    it yet, the client did not speak since it, and the conversation's chain of such turns since the client's last message is under
    `IMPROVE_TURNS`."""
    return window_open and not self_tested and not started and not person_after_build and chain < IMPROVE_TURNS


def _aware(stamp):
    return stamp if stamp is None or stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


async def recent_builds(kernel, now) -> dict:
    """{workspace_id: its newest succeeded build of the last LOOKBACK_S whose card the client approved, with the run that ran it}. The
    newest build of a workspace is the only one that can still be the committed one."""
    from agentogami.contracts import Scope
    client = kernel.spec_ref.client_id
    ops, runs = tables.operations, tables.runs
    async with kernel.host.units(Scope.system(client)) as uow:
        builds = (await uow.session.execute(select(ops.c.tenant_id, ops.c.approval_id, ops.c.completed_at, runs.c.session_id,
                                                   runs.c.workspace_id, runs.c.principal, runs.c.status).join(runs, and_(
            runs.c.client_id == ops.c.client_id, runs.c.tenant_id == ops.c.tenant_id, runs.c.run_id == ops.c.run_id)).where(
            ops.c.client_id == client, ops.c.tool == BUILD_TOOL, ops.c.status == 'succeeded', ops.c.grant_id.is_(None),
            ops.c.approval_id.is_not(None), ops.c.completed_at >= now - timedelta(seconds=LOOKBACK_S)).order_by(
            ops.c.completed_at))).mappings().all()
    return {build['workspace_id']: dict(build) for build in builds}   # oldest first, so the newest one stays


async def continue_due(kernel, products, *, now=None) -> list[str]:
    """One pass (the scanner's): start the platform's turn for each recent build that is due. Returns the started run ids. A
    conversation that is busy is tried again at the next pass; one build's failure never stops the pass."""
    client = kernel.spec_ref.client_id
    started = []
    for build in (await recent_builds(kernel, now or datetime.now(timezone.utc))).values():
        try:
            run_id = await _continue_one(kernel, products, client, dict(build))
        except Exception:   # noqa: BLE001 - one build's failure never stops the pass; the next pass decides again
            log.warning('improve after build: approval %s not continued', build['approval_id'], exc_info=True)
            continue
        if run_id is not None:
            started.append(run_id)
    return started


async def _continue_one(kernel, products, client, build):
    from agentogami.contracts import Conflict, ConflictKind, PrincipalKind, Scope
    from agentogami.kernel.budget.hooks import StartRefused
    session, wid = build['session_id'], build['workspace_id']
    subject = (build['principal'] or {}).get('subject_id')
    if not session or not wid or not isinstance(subject, str):
        return None
    tenant, approval_id = build['tenant_id'], build['approval_id']
    async with kernel.host.units(Scope.system(client)) as uow:
        started, person_after, chain, busy, tested = await _rows(uow, client, tenant, subject, session, approval_id,
                                                                 _aware(build['completed_at']))
    if started or person_after or chain >= IMPROVE_TURNS or busy or tested:
        return None      # decided from the cheap rows first (a busy conversation is tried at the next pass); `due` again below
    current = await kernel.composer._authority.current(client, tenant, subject)
    if current is None or current.principal.kind is not PrincipalKind.USER or 'workspace.build' not in current.principal.scopes:
        return None
    principal = current.principal
    from agentogami.hosts.autopilot import committed_window
    found = await committed_window(kernel, products, principal, wid, strict=True)
    if found is None or found[1] != approval_id:
        return None      # no window (fixing by itself off on the card), or the build changed since: this build is not continued
    window, facts = found[0], found[3]
    if not due(window_open=window.open, self_tested=tested or bool(facts.evaluations), started=started, person_after_build=person_after,
               chain=chain):
        return None
    from agentogami.hosts.session_mode import selected_session_mode
    from agentogami.hosts.workspace_sessions import owned_workspace
    workspace = await owned_workspace(products, kernel.host.units, principal, session)
    if workspace is None:
        return None
    mode = await selected_session_mode(products, kernel.host.units, principal, wid, session)
    if mode is None or mode.get('selected_mode') != 'work':
        return None      # the client put the conversation in chat mode: nothing is done by itself there
    try:
        return await kernel.runtime._start_host_continuation(principal, session, BUILT_INPUT, BUILT_KEY + approval_id,
                                                             workspace=workspace)
    except Conflict as conflict:
        if conflict.kind is ConflictKind.SESSION_BUSY:
            return None      # a turn holds the conversation: tried again at the next pass
        raise
    except StartRefused:
        log.info('improve after build: approval %s refused by the start gate', approval_id)
        return None


async def _rows(uow, client, tenant, subject, session, approval_id, built_at):
    """(the turn for this build was admitted, a person's run of this conversation was admitted after the build, the platform's turns
    after a build in this conversation since the person's last own run, a turn of this conversation has not ended, a self-test
    under this build's approval was admitted)."""
    from agentogami.capabilities.quality.tables import evaluation_jobs
    from agentogami.contracts import TERMINAL_RUN_STATUSES
    requests, runs, events = tables.run_requests, tables.runs, tables.outbox_events
    conn = uow.session
    started = (await conn.execute(select(requests.c.run_id).where(requests.c.client_id == client, requests.c.tenant_id == tenant,
        requests.c.subject_id == subject, requests.c.request_key == request_key_digest(BUILT_KEY + approval_id)))).first() is not None
    person = (select(func.max(runs.c.created_at)).join(events, and_(events.c.client_id == runs.c.client_id,
        events.c.tenant_id == runs.c.tenant_id, events.c.run_id == runs.c.run_id)).where(
        runs.c.client_id == client, runs.c.tenant_id == tenant, runs.c.session_id == session, runs.c.parent_run_id.is_(None),
        events.c.type == 'run.admitted', events.c.payload['origin'].astext == 'authenticated_human'))
    last_person = _aware((await conn.execute(person)).scalar())
    person_after = last_person is not None and built_at is not None and last_person > built_at
    mine = [runs.c.client_id == client, runs.c.tenant_id == tenant, runs.c.session_id == session,
            runs.c.parent_run_id.is_(None), runs.c.input == BUILT_INPUT]
    if last_person is not None:
        mine.append(runs.c.created_at > last_person)
    chain = (await conn.execute(select(func.count()).select_from(runs).where(*mine))).scalar() or 0
    busy = (await conn.execute(select(runs.c.run_id).where(runs.c.client_id == client, runs.c.tenant_id == tenant,
        runs.c.session_id == session, runs.c.status.notin_(sorted(status.value for status in TERMINAL_RUN_STATUSES))).limit(1))).first()
    jobs = evaluation_jobs
    tested = (await conn.execute(select(jobs.c.evaluation_id).where(jobs.c.client_id == client, jobs.c.tenant_id == tenant,
        jobs.c.claim['approval_id'].astext == approval_id).limit(1))).first()
    return started, person_after, chain, busy is not None, tested is not None


async def _platform_turn(uow, run) -> bool:
    """Whether `run` is the platform's own turn (after a build, or the autopilot's wake when a self-test ends): a root run of a
    person's principal, admitted `unclassified` with a workspace attribution (only `Runtime._start_host_continuation` admits one so)
    whose input is exactly one of `PLATFORM_INPUTS`. A person who types the same words is still the person (`authenticated_human`);
    a task's or a trigger's start carries no workspace attribution."""
    from agentogami.contracts import PrincipalKind
    from agentogami.kernel.state.repositories import in_scope
    if run.parent_run_id is not None or run.principal.kind is not PrincipalKind.USER or run.input not in PLATFORM_INPUTS:
        return False
    events = tables.outbox_events
    admitted = (await uow.session.execute(select(events.c.payload).where(*in_scope(events, uow.scope),
        events.c.run_id == run.run_id, events.c.session_id == run.session_id, events.c.type == 'run.admitted'))).scalars().all()
    return (len(admitted) == 1 and admitted[0].get('origin') == 'unclassified'
            and isinstance(admitted[0].get('workspace'), dict))


async def improving_turn(uow, run) -> bool:
    """'s exception to for the workbench: the platform's turn after a build may use it, as a person's turn may. the autopilot's wake too, since every build has a self-test and its wake is the turn that follows it (live 2026-11-28)."""
    return await _platform_turn(uow, run)


async def improving_now(units, principal, workspace_id) -> bool:
    """Whether a platform turn of the designer (after a build, or the autopilot's wake) is working now on this person's workspace
    (`admitted` or `running`; one waiting on a card waits for the client): the review card's `improving`, Studio's
    "Built · improving"."""
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import in_scope
    runs = tables.runs
    async with units(scope_of(principal)) as uow:
        found = (await uow.session.execute(select(runs.c.run_id).where(*in_scope(runs, uow.scope),
            runs.c.workspace_id == workspace_id, runs.c.parent_run_id.is_(None),
            runs.c.principal['subject_id'].astext == principal.subject_id, runs.c.input.in_(PLATFORM_INPUTS),
            runs.c.status.in_(_CANCELLABLE)).limit(1))).first()
    return found is not None


async def stop_for_client(kernel, principal, session_id, active_run_id) -> bool:
    """The client's turn wins: when the run holding `session_id` is the platform's turn after a build, or on a live agent's new
    raised answers, and is working (`admitted` or `running`, never one waiting on a card), it is cancelled for the client's
    message. True when it was."""
    from agentogami.kernel.policy import scope_of
    async with kernel.host.units(scope_of(principal)) as uow:
        run = await uow.runs.get(active_run_id)
        if (run is None or run.session_id != session_id or run.principal.subject_id != principal.subject_id
                or run.status.value not in _CANCELLABLE or run.input not in _STOPPED_FOR_CLIENT):
            return False
        events = tables.outbox_events
        from agentogami.kernel.state.repositories import in_scope
        admitted = (await uow.session.execute(select(events.c.payload).where(*in_scope(events, uow.scope),
            events.c.run_id == run.run_id, events.c.type == 'run.admitted'))).scalars().all()
        if len(admitted) != 1 or admitted[0].get('origin') != 'unclassified':
            return False
    await kernel.runtime.cancel(active_run_id, principal)
    return True
