"""03.30 session authority over existing policy rows and immutable runtime events.

Pattern from hermes-agent@0a374d167 tools/approval.py:approve_session (250-253)
and clear_session (286-297), narrowed by . The caller owns the transaction
and the client policy lock. No cache can extend authority beyond a durable ending.
"""
from __future__ import annotations

from sqlalchemy import select

from agentogami.contracts import ApprovalStatus, EffectClass, GrantEndReason, NotFound, PrincipalKind, SessionGrant
from agentogami.kernel.policy.grant_rows import end_grant, end_grants, insert_grant
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ApprovalRepository, in_scope

GRANT_EFFECTS = (EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE)


async def session_ended(uow, session_id):
    events = tables.outbox_events
    return (await uow.session.execute(select(events.c.event_id).where(
        *in_scope(events, uow.scope), events.c.session_id == session_id,
        events.c.type == "session.ended",
    ).limit(1))).first() is not None


async def human_session(uow, run):
    if run.parent_run_id is not None or run.principal.kind is not PrincipalKind.USER:
        return False
    events = tables.outbox_events
    admitted = (await uow.session.execute(select(events.c.payload).where(
        *in_scope(events, uow.scope), events.c.run_id == run.run_id,
        events.c.session_id == run.session_id, events.c.type == "run.admitted",
    ))).scalars().all()
    # The immutable envelope is bound from the scoped run by outbox.flush.
    # Display payloads are redacted; their duplicate session name is not authority.
    return (len(admitted) == 1 and admitted[0].get("origin") == "authenticated_human"
            and not await session_ended(uow, run.session_id))


async def live_grant(uow, session_id, tool):
    grants = tables.session_grants
    row = (await uow.session.execute(select(grants).where(
        *in_scope(grants, uow.scope), grants.c.session_id == session_id,
        grants.c.tool == tool, grants.c.ended_at.is_(None),
    ))).mappings().first()
    return None if row is None else SessionGrant.model_validate(dict(row))


class GrantFacts:
    """N3: what `human_session` and `live_grant` read for the rows of one approvals page, in three scoped IN reads
    instead of three reads per row. Read-only and valid for the unit that read it; `_issuable_existing` takes one in
    place of its own two reads, and decides with the same predicate."""

    def __init__(self, sessions, admitted, ended, live):
        self._sessions, self._admitted, self._ended, self._live = sessions, admitted, ended, live

    def human(self, run):
        if run.parent_run_id is not None or run.principal.kind is not PrincipalKind.USER:
            return False
        if run.session_id not in self._sessions:
            raise LookupError("grant facts were not read for this run")
        admitted = self._admitted.get((run.run_id, run.session_id), [])
        return (len(admitted) == 1 and admitted[0].get("origin") == "authenticated_human"
                and run.session_id not in self._ended)

    def live_grant(self, session_id, tool):
        if session_id not in self._sessions:
            raise LookupError("grant facts were not read for this session")
        return self._live.get((session_id, tool))


async def grant_facts(uow, runs):
    """The `GrantFacts` for the human runs among `runs` (a run that is a child, or not a person's, is never human)."""
    humans = [run for run in runs if run.parent_run_id is None and run.principal.kind is PrincipalKind.USER]
    sessions = frozenset(run.session_id for run in humans)
    admitted, ended, live = {}, set(), {}
    if humans:
        events, grants = tables.outbox_events, tables.session_grants
        for row in (await uow.session.execute(select(events.c.run_id, events.c.session_id, events.c.payload).where(
                *in_scope(events, uow.scope), events.c.run_id.in_([run.run_id for run in humans]),
                events.c.type == "run.admitted"))).all():
            admitted.setdefault((row.run_id, row.session_id), []).append(row.payload)
        ended = set((await uow.session.execute(select(events.c.session_id).where(
            *in_scope(events, uow.scope), events.c.session_id.in_(sorted(sessions)),
            events.c.type == "session.ended").distinct())).scalars())
        for row in (await uow.session.execute(select(grants).where(
                *in_scope(grants, uow.scope), grants.c.session_id.in_(sorted(sessions)),
                grants.c.ended_at.is_(None)))).mappings():
            live.setdefault((row["session_id"], row["tool"]), SessionGrant.model_validate(dict(row)))
    return GrantFacts(sessions, admitted, ended, live)


async def _issuable_existing(uow, run, operation, approval, actor, revision, facts=None):
    """05.14 shared read predicate; the tuple preserves issue's single grant read."""
    if (operation.effect not in GRANT_EFFECTS or actor.kind is not PrincipalKind.USER
            or operation.status.value != "awaiting_approval" or run.cancel_requested
            or approval.policy_revision != revision.revision
            or not (facts.human(run) if facts is not None else await human_session(uow, run))):
        return False, None
    existing = (facts.live_grant(run.session_id, operation.tool) if facts is not None
                else await live_grant(uow, run.session_id, operation.tool))
    if existing is not None:
        # Repeated approvals never silently replace the recorded giver/binding.
        if (existing.tool_version != operation.tool_version or existing.policy_revision != revision.revision
                or existing.granted_by != actor.subject_id):
            return False, None
    return True, existing


async def can_issue(uow, run, operation, approval, actor, revision, facts=None):
    """05.14 advisory read only. decide/issue recheck in their locked transaction (never with `facts`)."""
    allowed, _ = await _issuable_existing(uow, run, operation, approval, actor, revision, facts)
    return allowed


async def issue(uow, run, operation, approval, actor, revision):
    allowed, existing = await _issuable_existing(uow, run, operation, approval, actor, revision)
    if not allowed:
        return None
    if existing is not None:
        return existing
    return await insert_grant(uow, session_id=run.session_id, tool=operation.tool,
        tool_version=operation.tool_version, policy_revision=revision.revision,
        granted_by=actor.subject_id, approval_id=approval.approval_id)


async def usable(uow, run, tool, revision, authority, clock, required, *, expected_id=None):
    """Check under admission's shared policy lock; commit any ending with the caller.

    A missing grant returns the current Ask, never an admitted operation. The caller
    commits that result before asking, so an authority/version ending is durable.
    """
    grant, reason = await _validate_current(uow, run, tool, revision, authority, required, expected_id=expected_id)
    if grant is None:
        return None
    if reason is not None:
        await end_grant(uow, grant.grant_id, reason=reason, ended_at=clock())
        return None
    return grant.grant_id


async def _validate_current(uow, run, tool, revision, authority, required, *, expected_id=None):
    """Read-only check under the caller's shared policy lock.

    Task namespace mutation reuses the same current-authority check without
    becoming a policy writer. Only usable() may persist an ending here.
    """
    if tool.effect not in GRANT_EFFECTS:
        return None, None
    grant = await live_grant(uow, run.session_id, tool.name)
    if grant is None or (expected_id is not None and grant.grant_id != expected_id):
        return None, None
    if not await human_session(uow, run):
        return None, None  # Child/automatic work cannot end its parent's otherwise valid grant.
    reason = None
    if grant.tool_version != tool.version:
        reason = GrantEndReason.TOOL_VERSION
    elif grant.policy_revision != revision.revision:
        reason = GrantEndReason.POLICY_REVISION
    else:
        try:
            approval = await ApprovalRepository(uow.session, uow.scope).get(grant.approval_id)
        except NotFound:
            approval = None
        try:
            giver = None if authority is None else await authority.current(run.client_id, run.tenant_id, grant.granted_by)
        except Exception:
            giver = None
        if (approval is None or approval.status not in (ApprovalStatus.APPROVED, ApprovalStatus.CONSUMED)
                or approval.decided_by != grant.granted_by or approval.tool_version != tool.version
                or approval.policy_revision != grant.policy_revision
                or approval.requested_by != run.principal.subject_id
                or (required is not None and required.reviewers != approval.reviewers)
                or giver is None or giver.principal.kind is not PrincipalKind.USER
                or (giver.principal.client_id, giver.principal.tenant_id, giver.principal.subject_id)
                   != (run.client_id, run.tenant_id, grant.granted_by)
                or approval.reviewers.count != 1 or approval.reviewers.subject_id is not None
                or not (approval.reviewers.roles & giver.roles)
                or (approval.reviewers.not_requester and grant.granted_by == run.principal.subject_id)):
            reason = GrantEndReason.AUTHORITY_LOST
    return grant, reason


async def end_session(uow, session_id, now):
    """Policy's sole grant writer; runtime writes the session tombstone in this unit."""
    await end_grants(uow, reason=GrantEndReason.SESSION_ENDED, ended_at=now, session_id=session_id)
