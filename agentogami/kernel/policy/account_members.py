"""The `account_members` row writes: the people the owner of an account invited into it (migration 0065; design section 8.1:
one writer per table, here policy).

- `invite(uow, ...)`: a pending invitation (`expires_at` 14 days on), or the same row renewed when the address was invited before
  (pending, expired, cancelled or removed: a new revision, pending again). Refused (`MembershipRefused`, nothing written) for a live
  member of this account (`member`), when the account already holds `MAX_MEMBERS` people, members plus pending invitations, the owner
  not counted (`cap`), or when `INVITES_PER_DAY` other addresses were invited in the last `INVITE_WINDOW_S` (`day_limit`). The two
  counts are read under the account's advisory lock, so two invitations at once cannot both pass the cap.
- `accept(uow, ...)`: the person's Join of a pending invitation that has not expired, under the email's advisory lock; the same
  membership again when it is already this account's (a double Join); `None` when there is no such invitation (expired, cancelled,
  removed, another account's or another client's: an old invitation is never revived); `MembershipRefused("elsewhere")` when the
  person is a live member of another account. The partial unique index `uq_account_members_one_account` is the database's own
  backstop for one account at a time.
- `set_role(uow, ...)`: the owner's change of a pending invitation's or a live member's role (`ROLES`: `member` or `builder`,
  migration 0067), under the account's advisory lock, a new revision; `None` when there is no such row that is pending or live (a
  removed row is history and an expired invitation is renewed by inviting again). `invite` stores the role it is given (`member`
  by default) and a renewal takes the new one; `accept` keeps the invitation's.
- `remove(uow, ...)`: the owner's cancellation or removal, or the person's own leave: `removed_at` and `removed_by`, a new revision.
  The row is KEPT (it is the history of who was in the account; the person's chats stay with the account). `None` when there is no
  such row that is not already removed.
- `list_memberships(uow, client_id)`: every live accepted membership of the client (the registry's start-up read);
  `invitations_for(uow, ...)`: an address's pending invitations, oldest first; `team_of(uow, ...)`: one account's members and pending
  invitations.

These are plain rows in the caller's unit of work. Who may invite (the account's owner, on a plan that can go live), whom (never a
file person, an admin or the owner) and what a member may do are the host's (`hosts/identity_registry.py`, the team routes); the
table holds an ASCII lowercase email, the member id made from it (never the email in a key), and nothing secret. Only the team
routes write through this module and the host's registry reads it (`tests/kernel/policy/test_account_members_authority.py`); a
caller changes the registry only after the unit COMMITS. Logs name the client and the account, never the email.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.advisory import advisory_key, bounded_xact_lock

__all__ = ["INVITES_PER_DAY", "INVITE_WINDOW_S", "MAX_MEMBERS", "PENDING_INVITE_S", "ROLES", "Membership", "MembershipRefused",
           "accept", "invitations_for", "invite", "list_memberships", "remove", "set_role", "team_of"]

logger = logging.getLogger(__name__)

PENDING_INVITE_S = 14 * 86_400   # PROPOSED (docs/REFERENCE-PARAMETERS.md, "Team invites"): a pending invitation's life
MAX_MEMBERS = 10                 # PROPOSED (owner's decision 3, 2026-11-30): members plus pending invitations, the owner not counted
INVITES_PER_DAY = 20             # PROPOSED (owner's decision 3, 2026-11-30): other addresses invited in the window
INVITE_WINDOW_S = 86_400         # PROPOSED: the day of INVITES_PER_DAY, a rolling 24 hours
# The roles a row can give (the CHECK of migration 0067); the first is the default (PROPOSED, docs/REFERENCE-PARAMETERS.md "Team
# invites"): the smallest grant. The account's owner is never a row.
ROLES = ("member", "builder")
_LOCK = "agentogami.account_members:"


@dataclass(frozen=True)
class Membership:
    """One row of `account_members`. `account` is the team account (the row's tenant)."""

    client_id: str
    account: str
    email: str
    member: str
    invited_by: str
    invited_at: datetime
    expires_at: datetime
    accepted_at: datetime | None
    removed_at: datetime | None
    removed_by: str | None
    revision: int
    role: str = "member"   # migration 0067; a row read by code from before it is a member

    @property
    def accepted(self) -> bool:
        """A live member: joined and not removed."""
        return self.accepted_at is not None and self.removed_at is None

    def pending(self, now: datetime) -> bool:
        """An invitation that can still be accepted at `now`."""
        return self.accepted_at is None and self.removed_at is None and self.expires_at > now


class MembershipRefused(ValueError):
    """A write the rows refuse; `code` is one of `member`, `cap`, `day_limit`, `elsewhere`. Raised before anything is written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _membership(row) -> Membership:
    return Membership(client_id=row["client_id"], account=row["tenant_id"], email=row["email"], member=row["member"],
                      invited_by=row["invited_by"], invited_at=row["invited_at"], expires_at=row["expires_at"],
                      accepted_at=row["accepted_at"], removed_at=row["removed_at"], removed_by=row["removed_by"],
                      revision=row["revision"], role=row["role"])


def _checked(role: str) -> str:
    if role not in ROLES:   # the CHECK refuses it too; refused here first, before any lock or write
        raise ValueError(f"role must be one of {ROLES}")
    return role


async def _lock(uow: SqlUnitOfWork, *parts: str) -> None:
    # Bounded ('s wait): past it the unit rolls back with `LockBusy`, and the route may answer "try again".
    await bounded_xact_lock(uow.session, advisory_key(_LOCK + json.dumps(parts)), lock="account_members")


def _live():
    table = tables.account_members
    return (table.c.accepted_at.is_not(None)) & (table.c.removed_at.is_(None))


def _seat(now: datetime):
    """A row that takes a seat: a live member, or a pending invitation that has not expired."""
    table = tables.account_members
    return table.c.removed_at.is_(None) & (table.c.accepted_at.is_not(None) | (table.c.expires_at > now))


async def invite(uow: SqlUnitOfWork, *, client_id: str, account: str, email: str, member: str, invited_by: str,
                 now: datetime, role: str = ROLES[0]) -> Membership:
    """A pending invitation of `email` into `account` with `role`, or the same row renewed (the module docstring)."""
    _checked(role)
    table = tables.account_members
    await _lock(uow, "account", client_id, account)
    mine = (table.c.client_id == client_id) & (table.c.tenant_id == account)
    existing = (await uow.session.execute(select(table).where(mine, table.c.email == email))).mappings().first()
    if existing is not None and existing["accepted_at"] is not None and existing["removed_at"] is None:
        raise MembershipRefused("member")
    others = mine & (table.c.email != email)
    seats = (await uow.session.execute(select(func.count()).select_from(table).where(others, _seat(now)))).scalar_one()
    if seats >= MAX_MEMBERS:
        raise MembershipRefused("cap")
    recent = (await uow.session.execute(select(func.count()).select_from(table).where(
        others, table.c.invited_at > now - timedelta(seconds=INVITE_WINDOW_S)))).scalar_one()
    if recent >= INVITES_PER_DAY:
        raise MembershipRefused("day_limit")
    fields = {"member": member, "invited_by": invited_by, "invited_at": now, "expires_at": now + timedelta(seconds=PENDING_INVITE_S),
              "role": role}
    if existing is None:
        written = (await uow.session.execute(
            pg_insert(table).values(client_id=client_id, tenant_id=account, email=email, **fields).returning(*table.c))).mappings().one()
    else:
        # Never over a live membership: a Join that committed while this waited on the row's lock is re-read by Postgres here, and
        # the renewal then updates nothing (review of #288, finding 1): it is refused as `member`, and the membership stands.
        written = (await uow.session.execute(
            update(table).where(mine, table.c.email == email, ~_live())
            .values(**fields, accepted_at=None, removed_at=None, removed_by=None, revision=table.c.revision + 1)
            .returning(*table.c))).mappings().first()
        if written is None:
            raise MembershipRefused("member")
    logger.info("account member invited: client=%s account=%s by=%s revision=%d", client_id, account, invited_by, written["revision"])
    return _membership(written)


async def accept(uow: SqlUnitOfWork, *, client_id: str, account: str, email: str, now: datetime) -> Membership | None:
    """The person's Join of their pending invitation into `account` (the module docstring)."""
    table = tables.account_members
    await _lock(uow, "email", client_id, email)
    live = (await uow.session.execute(
        select(table).where(table.c.client_id == client_id, table.c.email == email, _live()))).mappings().first()
    if live is not None:
        if live["tenant_id"] == account:
            return _membership(live)   # a second Join of the same invitation: already this account's
        raise MembershipRefused("elsewhere")
    written = (await uow.session.execute(
        update(table).where(table.c.client_id == client_id, table.c.tenant_id == account, table.c.email == email,
                            table.c.accepted_at.is_(None), table.c.removed_at.is_(None), table.c.expires_at > now)
        .values(accepted_at=now, revision=table.c.revision + 1).returning(*table.c))).mappings().first()
    if written is None:
        return None
    logger.info("account member joined: client=%s account=%s", client_id, account)
    return _membership(written)


async def set_role(uow: SqlUnitOfWork, *, client_id: str, account: str, email: str, role: str, now: datetime) -> Membership | None:
    """The owner's change of the role of `email`'s pending invitation or live membership in `account` (the module docstring)."""
    _checked(role)
    table = tables.account_members
    await _lock(uow, "account", client_id, account)
    written = (await uow.session.execute(
        update(table).where(table.c.client_id == client_id, table.c.tenant_id == account, table.c.email == email, _seat(now))
        .values(role=role, revision=table.c.revision + 1).returning(*table.c))).mappings().first()
    if written is None:
        return None
    logger.info("account member role set: client=%s account=%s role=%s revision=%d", client_id, account, role, written["revision"])
    return _membership(written)


async def remove(uow: SqlUnitOfWork, *, client_id: str, account: str, email: str, by: str, now: datetime) -> Membership | None:
    """Cancel the invitation or end the membership (the owner's, or the person's own leave); the row is kept."""
    table = tables.account_members
    written = (await uow.session.execute(
        update(table).where(table.c.client_id == client_id, table.c.tenant_id == account, table.c.email == email,
                            table.c.removed_at.is_(None))
        .values(removed_at=now, removed_by=by, revision=table.c.revision + 1).returning(*table.c))).mappings().first()
    if written is None:
        return None
    logger.info("account member removed: client=%s account=%s by=%s was_member=%s", client_id, account, by,
                written["accepted_at"] is not None)
    return _membership(written)


async def list_memberships(uow: SqlUnitOfWork, client_id: str) -> list[Membership]:
    """Every live accepted membership of the client, oldest Join first."""
    table = tables.account_members
    rows = (await uow.session.execute(select(table).where(table.c.client_id == client_id, _live())
                                      .order_by(table.c.accepted_at, table.c.email))).mappings().all()
    return [_membership(row) for row in rows]


async def invitations_for(uow: SqlUnitOfWork, *, client_id: str, email: str, now: datetime) -> list[Membership]:
    """The address's invitations that can still be accepted, oldest first."""
    table = tables.account_members
    rows = (await uow.session.execute(
        select(table).where(table.c.client_id == client_id, table.c.email == email, table.c.accepted_at.is_(None),
                            table.c.removed_at.is_(None), table.c.expires_at > now)
        .order_by(table.c.invited_at, table.c.tenant_id))).mappings().all()
    return [_membership(row) for row in rows]


async def team_of(uow: SqlUnitOfWork, *, client_id: str, account: str, now: datetime) -> list[Membership]:
    """One account's live members and pending invitations, oldest invitation first."""
    table = tables.account_members
    rows = (await uow.session.execute(
        select(table).where(table.c.client_id == client_id, table.c.tenant_id == account, _seat(now))
        .order_by(table.c.invited_at, table.c.email))).mappings().all()
    return [_membership(row) for row in rows]
