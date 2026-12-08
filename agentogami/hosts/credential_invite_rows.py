"""05.56 / migration 0036: the private host writer of `cap_credentials.invites`.

A link row changes in exactly two ways: it is used (`used_at`, in the transaction that saves the helper's value) or it is
revoked (`revoked_at`). Its owner, ref, need and expiry never change, and nothing here reads or writes a secret. Every
query uses the unit of work's scope; the single-writer scan (tests/kernel/state/single_writer_scan.py) pins this file
to those two updates and the one constructor.
"""
from sqlalchemy import func, insert, select, update

from agentogami.hosts.credential_schema import invites
from agentogami.kernel.state.repositories import in_scope


async def insert_invite(uow, values):
    await uow.session.execute(insert(invites).values(**values))


async def get(uow, invite_id):
    row = (await uow.session.execute(select(invites).where(*in_scope(invites, uow.scope),
        invites.c.invite_id == invite_id))).mappings().first()
    return None if row is None else dict(row)


async def listing(uow, owner_subject_id, ref):
    rows = (await uow.session.execute(select(invites).where(*in_scope(invites, uow.scope),
        invites.c.owner_subject_id == owner_subject_id, invites.c.ref == ref)
        .order_by(invites.c.created_at.desc()))).mappings().all()
    return [dict(row) for row in rows]


async def count_live(uow, owner_subject_id, now):
    return (await uow.session.execute(select(func.count()).select_from(invites).where(*in_scope(invites, uow.scope),
        invites.c.owner_subject_id == owner_subject_id, invites.c.used_at.is_(None), invites.c.revoked_at.is_(None),
        invites.c.expires_at > now))).scalar_one()


async def consume(uow, invite_id, now):
    """Mark a LIVE link used. False when it is not live (used, revoked, expired or unknown): the caller rolls back."""
    spent = (await uow.session.execute(update(invites).where(*in_scope(invites, uow.scope),
        invites.c.invite_id == invite_id, invites.c.used_at.is_(None), invites.c.revoked_at.is_(None),
        invites.c.expires_at > now).values(used_at=now).returning(invites.c.invite_id))).scalar_one_or_none()
    return spent is not None


async def revoke(uow, owner_subject_id, invite_id, now):
    """Withdraw one of the owner's unused links. False when there is none to withdraw (also: it was already used)."""
    withdrawn = (await uow.session.execute(update(invites).where(*in_scope(invites, uow.scope),
        invites.c.invite_id == invite_id, invites.c.owner_subject_id == owner_subject_id, invites.c.used_at.is_(None),
        invites.c.revoked_at.is_(None)).values(revoked_at=now).returning(invites.c.invite_id))).scalar_one_or_none()
    return withdrawn is not None
