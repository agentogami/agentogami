"""The `google_invites` row writes: the people the admin invited from the panel to sign in with Google (migration
0044; design section 8.1: one writer per table, here policy; state-events.md section 4, Client-wide rows).

- `list_invites(uow, client_id)`: every invited person of the client who is not removed, oldest first;
- `add_invite(uow, ...)`: one new row, or `None` when the email (or the account made from it) is already invited; the admin's re-adding
  of a removed person (`revive=True`, the default) clears the removal mark; open sign-up (`revive=False`) never does;
- `set_invite_admin(uow, ...)`: the person's admin flag, or `None` when there is no such person;
- `remove_invite(uow, ...)`: marks the row removed (`removed_at`), or `False` when there is no such live row. The row is KEPT: under
  open sign-up (B9) a removed person must stay blocked, and deleting the row would let the next sign-in make them again;
- `is_removed(uow, ...)`: whether the email's row carries the mark (open sign-up refuses such a person).

These are plain rows in the caller's unit of work. Which emails are allowed, who may change a person, the grant an invited person
gets and the check that an admin cannot remove themselves are the admin routes' and the host's registry's
(`hosts/admin_people.py`, `hosts/identity_registry.py`); the table holds an ASCII lowercase email, the account made from it
(never the email), and nothing secret. The rows are the client's, with the reserved tenant `*`, so a query filters by `client_id`
as `budget/caps.py` does.

The host's registry reads the rows once at start and is updated in-process after the unit COMMITS (a single process in v1), so
a caller changes the registry only after leaving the unit's `async with`. Only the admin routes (and the host's start-up read)
import this module.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWork, tables

__all__ = ["Invite", "add_invite", "is_removed", "live_invite", "list_invites", "remove_invite", "set_invite_admin"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Invite:
    """One row of `google_invites`."""

    email: str
    account: str
    admin: bool
    invited_by: str
    invited_at: datetime


def _invite(row) -> Invite:
    return Invite(email=row["email"], account=row["account"], admin=row["admin"], invited_by=row["invited_by"],
                  invited_at=row["invited_at"])


async def list_invites(uow: SqlUnitOfWork, client_id: str) -> list[Invite]:
    table = tables.google_invites
    rows = (await uow.session.execute(
        select(table).where(table.c.client_id == client_id, table.c.removed_at.is_(None)).order_by(table.c.invited_at, table.c.email))).mappings().all()
    return [_invite(row) for row in rows]


async def add_invite(uow: SqlUnitOfWork, *, client_id: str, email: str, account: str, admin: bool, invited_by: str,
                     invited_at: datetime, revive: bool = True) -> Invite | None:
    """Insert the person; `None` (nothing written) when the email or the account is already a live row of this client. A removed row
    of the same email is brought back (mark cleared, this admin and time) only with `revive` (the admin re-adding the person)."""
    table = tables.google_invites
    written = (await uow.session.execute(
        pg_insert(table).values(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, email=email, account=account,
                                admin=admin, invited_by=invited_by, invited_at=invited_at)
        .on_conflict_do_nothing().returning(*table.c))).mappings().first()
    if written is None and revive:
        written = (await uow.session.execute(
            update(table).where(table.c.client_id == client_id, table.c.email == email, table.c.removed_at.is_not(None))
            .values(admin=admin, invited_by=invited_by, invited_at=invited_at, removed_at=None).returning(*table.c))).mappings().first()
    if written is None:
        return None
    logger.info("google invite added: client=%s admin=%s by=%s", client_id, admin, invited_by)   # never the email
    return _invite(written)


async def set_invite_admin(uow: SqlUnitOfWork, *, client_id: str, email: str, admin: bool) -> Invite | None:
    table = tables.google_invites
    written = (await uow.session.execute(
        update(table).where(table.c.client_id == client_id, table.c.email == email, table.c.removed_at.is_(None))
        .values(admin=admin)
        .returning(*table.c))).mappings().first()
    if written is not None:
        logger.info("google invite changed: client=%s admin=%s", client_id, admin)
    return None if written is None else _invite(written)


async def remove_invite(uow: SqlUnitOfWork, *, client_id: str, email: str, now: datetime) -> bool:
    """Mark the person removed and keep the row (the module docstring). `False` when there is no live row for the email."""
    table = tables.google_invites
    result = await uow.session.execute(
        update(table).where(table.c.client_id == client_id, table.c.email == email, table.c.removed_at.is_(None)).values(removed_at=now))
    removed = result.rowcount == 1
    if removed:
        logger.info("google invite removed: client=%s", client_id)
    return removed


async def live_invite(uow: SqlUnitOfWork, *, client_id: str, email: str) -> Invite | None:
    """The email's row when it is live (not removed), else `None`: what open sign-up re-reads when its insert found a row already there."""
    table = tables.google_invites
    row = (await uow.session.execute(select(table).where(table.c.client_id == client_id, table.c.email == email,
                                                         table.c.removed_at.is_(None)))).mappings().first()
    return None if row is None else _invite(row)


async def is_removed(uow: SqlUnitOfWork, *, client_id: str, email: str) -> bool:
    table = tables.google_invites
    return (await uow.session.execute(
        select(table.c.email).where(table.c.client_id == client_id, table.c.email == email, table.c.removed_at.is_not(None)))).first() is not None
