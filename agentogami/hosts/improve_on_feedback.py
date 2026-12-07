"""A live agent's new raised or flagged answers wake its designer.

Before, an answer the client raised with the right answer, flagged, or imported as an unhappy rating waited in the review
set until the client next talked to the designer: the platform's own turns came only within a day of a build. Now the
scanner's pass starts ONE designer turn of the platform when such answers arrive, the same turn as 's in every other respect.

What the host does, all of it decided from stored rows (nothing here is the model's word):

* **The trigger.** Review-set items of a workspace (`feedback_rows.REVIEW_RATINGS`, still `new`: in no draft yet) created after
  the designer last looked at them: its last such turn, or the client's last own message in the build's conversation (that turn
  read the facts block, which says how many raised answers wait). With none, nothing starts.
* **Bounded** (`due`): at most one such turn per agent in `WAKE_PERIOD_S`; only while the agent is live (the client put a version
  live and has not stopped it, `live_fact`); only when the committed build's card left "fixing by itself" on (its approval bound
  the autopilot window, `autopilot.committed_window`: the client's off switch turns this off too); only in Work mode and in an
  idle conversation (a busy one is tried at the next pass). The ordinary budget admission and the start gate apply. The
  scanner looks at most every `quality_weekly_start.CHECK_EVERY_S` (`QualityEvaluationScan.wake_on_feedback`).
* **Where.** The conversation that ran the committed build, through the autopilot's own path
  (`Runtime._start_host_continuation`: origin `unclassified`), with the platform's fixed text `RAISED_INPUT` (facts, no steps).
  Its request key is `RAISED_KEY` + the newest new item's id, so a replay, a crash or a second worker admits nothing new.
* **The same platform turn as /.** `RAISED_INPUT` is one of `improve_after_build.PLATFORM_INPUTS`, so `_platform_turn`
  decides it the same way (a root run of a person's principal, one `run.admitted`, origin `unclassified`, a workspace attribution):
  the workbench exception, Studio's "Built · improving" badge, the Resume block, the project record and the language detection
  skip it like the others. A client message during it cancels it (`improve_after_build.stop_for_client`).
* **Nothing approved, built or live without the client.** The origin is `unclassified`: no approval, confirmation, task or grant
  comes from it (invariant 1); a rebuild stops at the build card, Go live and the switch stay the client's click.
  The raised answers become test cases through 's own path when a test set is next staged (every fourth held out).

Benchmark: as `hosts/improve_after_build.py` (hermes-agent@0a374d16 hermes_cli/goals.py:GoalManager.evaluate_after_turn: a
continuation is an ordinary turn counted against a bound; codex@a956835 codex-rs/ext/goal/src/runtime.rs:continue_if_idle: only an
idle conversation is continued, re-read right before the launch). Changes: the trigger is new review-set rows of a live agent and
the bound is one turn a day per agent.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import and_, func, select

from agentogami.kernel.state import tables

log = logging.getLogger(__name__)

# What the platform's turn says. A platform event, not the client's words (the run's origin says so too). Facts only
# (fluid-brain.md section 3; the owner's rule restated 2026-11-29): what arrived, where it shows, what a better version becomes.
RAISED_INPUT = ("[Platform event, not a message from the client] New answers of the live agent were raised by the client or rated "
                "unhappy since the designer last looked at them; they are in the agent's review set (review_feedback reads it, "
                "where that tool is offered). The platform facts block states the committed build and how many raised answers "
                "wait. An answer the client raised with the right answer becomes a case of the agent's test set when a test set "
                "is staged; every fourth is held out, so only its result is shown. The live agent stays the version the client "
                "put live; a better version reaches the client as a new build card, and the client switches to it with their own "
                "click. The client writes in the language of their own messages in this conversation.")
RAISED_KEY = 'improve-on-feedback:'
EVENT = 'improve_on_feedback'   # the transcript's event part for the platform's text (hosts/workspace_transcripts.py)
# PROPOSED (docs/REFERENCE-PARAMETERS.md): at most one such turn per agent in this period. 's LOOKBACK_S (a day) and
# the weekly check's cadence bound the platform's own turns in days; ratings arrive in bursts, and one turn reads them all.
WAKE_PERIOD_S = 86_400.0
_LIVE = frozenset({'requested', 'pending', 'starting', 'failed', 'local', 'live'})   # live_fact states of a version put live


def due(*, new_items: int, last_wake_at, now) -> bool:
    """Whether a live agent's designer gets the platform's turn: at least one review-set item arrived since the designer last
    looked, and no such turn of this agent started within `WAKE_PERIOD_S`."""
    if new_items < 1:
        return False
    return last_wake_at is None or (now - last_wake_at).total_seconds() >= WAKE_PERIOD_S


def _aware(stamp):
    return stamp if stamp is None or stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


async def wake_due(kernel, products, *, now=None) -> list[str]:
    """One pass (the scanner's): start the platform's turn for each workspace with new review-set items that is due. Returns the
    started run ids. One workspace's failure never stops the pass; the next pass decides again."""
    from agentogami.capabilities.quality.feedback_rows import REVIEW_RATINGS
    from agentogami.capabilities.quality.tables import feedback
    from agentogami.contracts import Scope
    client = kernel.spec_ref.client_id
    now = now or datetime.now(timezone.utc)
    async with kernel.host.units(Scope.system(client)) as uow:
        found = (await uow.session.execute(select(feedback.c.tenant_id, feedback.c.workspace_id,
                                                  feedback.c.workspace_owner_subject_id).where(
            feedback.c.client_id == client, feedback.c.workspace_id.is_not(None), feedback.c.rating.in_(REVIEW_RATINGS),
            feedback.c.state == 'new').distinct())).all()
    started = []
    for tenant, wid, subject in found:
        try:
            run_id = await _wake_one(kernel, products, client, tenant, wid, subject, now)
        except Exception:   # noqa: BLE001 - one workspace's failure never stops the pass; the next pass decides again
            log.warning('improve on feedback: workspace %s not woken', wid, exc_info=True)
            continue
        if run_id is not None:
            started.append(run_id)
    return started


async def _wake_one(kernel, products, client, tenant, wid, subject, now):
    from agentogami.contracts import Conflict, ConflictKind, PrincipalKind, Scope
    from agentogami.kernel.budget.hooks import StartRefused
    if not isinstance(subject, str):
        return None
    async with kernel.host.units(Scope.system(client)) as uow:
        last_wake = await _last_wake(uow, client, tenant, wid, subject)
    if not due(new_items=1, last_wake_at=last_wake, now=now):
        return None      # the cheap bound first: a turn of this agent already started within the period
    current = await kernel.composer._authority.current(client, tenant, subject)
    if current is None or current.principal.kind is not PrincipalKind.USER or 'workspace.build' not in current.principal.scopes:
        return None
    principal = current.principal
    if not await asyncio.to_thread(_put_live, products, principal, wid):
        return None      # not live: the client is still building it with the designer
    from agentogami.hosts.autopilot import committed_window
    found = await committed_window(kernel, products, principal, wid, strict=True)
    if found is None:
        return None      # no committed build, or its card turned "fixing by itself" off: the designer waits for the client
    async with kernel.host.units(Scope.system(client)) as uow:
        session = await _build_session(uow, client, tenant, found[1])
        if session is None:
            return None
        new_items, newest, busy = await _rows(uow, client, tenant, wid, session, last_wake)
    if busy or not due(new_items=new_items, last_wake_at=last_wake, now=now):
        return None      # a busy conversation is tried at the next pass
    from agentogami.hosts.session_mode import selected_session_mode
    from agentogami.hosts.workspace_sessions import owned_workspace
    workspace = await owned_workspace(products, kernel.host.units, principal, session)
    if workspace is None:
        return None
    mode = await selected_session_mode(products, kernel.host.units, principal, wid, session)
    if mode is None or mode.get('selected_mode') != 'work':
        return None      # the client put the conversation in chat mode: nothing is done by itself there
    try:
        return await kernel.runtime._start_host_continuation(principal, session, RAISED_INPUT, RAISED_KEY + newest,
                                                             workspace=workspace)
    except Conflict as conflict:
        if conflict.kind is ConflictKind.SESSION_BUSY:
            return None
        raise
    except StartRefused:
        log.info('improve on feedback: workspace %s refused by the start gate', wid)
        return None


async def _last_wake(uow, client, tenant, wid, subject):
    """When the newest such turn of this agent (any conversation of the workspace) was admitted, or None."""
    runs = tables.runs
    return _aware((await uow.session.execute(select(func.max(runs.c.created_at)).where(
        runs.c.client_id == client, runs.c.tenant_id == tenant, runs.c.workspace_id == wid, runs.c.parent_run_id.is_(None),
        runs.c.principal['subject_id'].astext == subject, runs.c.input == RAISED_INPUT))).scalar())


async def _build_session(uow, client, tenant, approval_id):
    """The conversation whose run executed the committed build (the build card's approval `approval_id`), or None."""
    from agentogami.hosts.autopilot import BUILD_TOOL
    ops, runs = tables.operations, tables.runs
    return (await uow.session.execute(select(runs.c.session_id).join(ops, and_(
        runs.c.client_id == ops.c.client_id, runs.c.tenant_id == ops.c.tenant_id, runs.c.run_id == ops.c.run_id)).where(
        ops.c.client_id == client, ops.c.tenant_id == tenant, ops.c.tool == BUILD_TOOL, ops.c.status == 'succeeded',
        ops.c.approval_id == approval_id).limit(1))).scalar()


async def _rows(uow, client, tenant, wid, session, last_wake):
    """(the review-set items still new that arrived since the designer last looked, the newest one's id, a turn of the
    conversation has not ended). The designer last looked at its last such turn or the client's last own message there."""
    from agentogami.capabilities.quality.feedback_rows import REVIEW_RATINGS
    from agentogami.capabilities.quality.tables import feedback
    from agentogami.contracts import TERMINAL_RUN_STATUSES
    runs, events = tables.runs, tables.outbox_events
    conn = uow.session
    person = _aware((await conn.execute(select(func.max(runs.c.created_at)).join(events, and_(
        events.c.client_id == runs.c.client_id, events.c.tenant_id == runs.c.tenant_id, events.c.run_id == runs.c.run_id)).where(
        runs.c.client_id == client, runs.c.tenant_id == tenant, runs.c.session_id == session, runs.c.parent_run_id.is_(None),
        events.c.type == 'run.admitted', events.c.payload['origin'].astext == 'authenticated_human'))).scalar())
    looked = max((stamp for stamp in (last_wake, person) if stamp is not None), default=None)
    fresh = [feedback.c.client_id == client, feedback.c.tenant_id == tenant, feedback.c.workspace_id == wid,
             feedback.c.rating.in_(REVIEW_RATINGS), feedback.c.state == 'new']
    if looked is not None:
        fresh.append(feedback.c.created_at > looked)
    items = (await conn.execute(select(feedback.c.feedback_id).where(*fresh).order_by(
        feedback.c.created_at.desc(), feedback.c.feedback_id.desc()))).scalars().all()
    busy = (await conn.execute(select(runs.c.run_id).where(runs.c.client_id == client, runs.c.tenant_id == tenant,
        runs.c.session_id == session, runs.c.status.notin_(sorted(status.value for status in TERMINAL_RUN_STATUSES))).limit(1))).first()
    return len(items), (items[0] if items else None), busy is not None


def _put_live(products, principal, wid) -> bool:
    """Whether the client put a version of this agent live and has not stopped it (`live_fact` of each built version: the Go live
    click or a serving record of their own; never the designer's word). A blocking store read: called in a thread."""
    from agentogami.contracts import SpecRef
    from agentogami.hosts.live_fact import live_fact
    try:
        store = products.owned(principal, wid)
        status = store.status(wid)
    except Exception:   # noqa: BLE001 - an unreadable workspace is not live
        return False
    refs = [status.get('spec_ref'), *((row or {}).get('spec_ref') for row in (status.get('build_keys') or {}).values())]
    for raw in refs:
        try:
            ref = SpecRef.model_validate(raw) if raw else None
            if ref is not None and live_fact(store, wid, principal, ref).state in _LIVE:
                return True
        except Exception:   # noqa: BLE001 - one unreadable record is not live; the others still decide
            continue
    return False
