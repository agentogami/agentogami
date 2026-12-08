"""The `session_grants` row writes (work item 03.01; spec 03 section 4.1: policy writes `session_grants`;
section 4.3 "Session grants"; state-events.md section 4, the single-writer map).

- `insert_grant(uow, *, session_id, tool, ...)`: a live grant of one tool for the rest of a session, in the
  caller's unit of work and tenancy;
- `end_grant(uow, grant_id, *, reason, ended_at)`: the live grant ends, with its time and reason. A grant
  that has already ended keeps its first ending, and the call returns ``None``.

`SessionGrantRepository` (`agentogami.kernel.state.repositories`) reads them back. Neither holds a business
rule: which tools a grant may cover, who may give one, and which event ends it are `decide` and admission's
(03.30). The table holds the rest: one live grant per session and tool in a tenant, and an end reason from
the closed list (`GrantEndReason`).

Only policy imports this module (`.importlinter`, `approval-rows-only-in-policy`). It imports SQLAlchemy, so
the package `agentogami.kernel.policy` does not import it.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import insert, update

from agentogami.contracts import GrantEndReason, SessionGrant
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import in_scope


# Pattern from hermes-agent@0a374d167 tools/approval.py:approve_session (L250-253: add the tool's key to the
# session's approved set, under the lock), with changes: a durable row per session and tool, in the caller's
# unit of work and tenancy, which records who gave it, under which policy revision and on which approval;
# a second live grant of one session and tool is refused by the table, not merged into a set.
async def insert_grant(
    uow: SqlUnitOfWork,
    *,
    session_id: str,
    tool: str,
    tool_version: str,
    policy_revision: int,
    granted_by: str,
    approval_id: str,
) -> SessionGrant:
    """Insert a live grant of `tool` for the session `session_id`, in `uow`'s transaction and tenancy, and
    return it as the contract's `SessionGrant`. It commits with `uow`.

    Raises `ValueError` for a system scope: a row belongs to one tenant. A live grant of the same session and
    tool raises `IntegrityError`, which fails the unit of work.
    """
    scope = uow.scope
    if scope.tenant_id is None:
        raise ValueError("a session_grants row belongs to one tenant: a system scope writes none")
    grants = tables.session_grants
    inserted = await uow.session.execute(
        insert(grants)
        .values(
            client_id=scope.client_id,
            tenant_id=scope.tenant_id,
            grant_id=uuid.uuid4().hex,
            session_id=session_id,
            tool=tool,
            tool_version=tool_version,
            policy_revision=policy_revision,
            granted_by=granted_by,
            approval_id=approval_id,
        )
        .returning(*grants.c)
    )
    return SessionGrant.model_validate(dict(inserted.mappings().one()))


# Pattern from hermes-agent@0a374d167 tools/approval.py:clear_session (L286-307: drop the session's approvals,
# so the next call asks again), with changes: one grant ends, with its time and reason, and its row stays,
# because the operations it authorized name it (`Operation.grant_id`); the update is conditional on the grant
# being live is on
# `pending`, so a second ending changes nothing.
async def end_grant(
    uow: SqlUnitOfWork, grant_id: str, *, reason: GrantEndReason, ended_at: datetime
) -> SessionGrant | None:
    """End the live grant `grant_id` at `ended_at` for `reason`, in `uow`'s transaction and scope, and return
    it; ``None`` if nothing changed: the grant has already ended (its first ending stays), or there is no such
    grant in this scope. A system scope may end its client's grants; a tenant scope only its own."""
    grants = tables.session_grants
    updated = await uow.session.execute(
        update(grants)
        .where(grants.c.grant_id == grant_id, grants.c.ended_at.is_(None), *in_scope(grants, uow.scope))
        .values(ended_at=ended_at, end_reason=GrantEndReason(reason).value)
        .returning(*grants.c)
    )
    row = updated.mappings().first()
    return None if row is None else SessionGrant.model_validate(dict(row))


async def end_grants(uow, *, reason, ended_at, session_id=None, client_wide=False):
    """End live grants under the exclusive client policy lock; never touch run rows."""
    grants = tables.session_grants
    query = update(grants).where(grants.c.client_id == uow.scope.client_id, grants.c.ended_at.is_(None))
    if not client_wide:
        query = query.where(*in_scope(grants, uow.scope))
    if session_id is not None:
        query = query.where(grants.c.session_id == session_id)
    await uow.session.execute(query.values(ended_at=ended_at, end_reason=GrantEndReason(reason).value))
