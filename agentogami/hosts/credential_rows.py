"""04.86 / design 8.1: the exact private host writer of cap_credentials.sealed.

Only already sealed bytes reach this module; every query uses the UOW's scope.
Human writes have current host authority, never a fabricated capability fence.
"""
from sqlalchemy import JSON, delete, insert, select, update
from agentogami.contracts import GuardViolation, NotFound
from agentogami.hosts.credential_schema import sealed
from agentogami.kernel.state.repositories import in_scope


async def owned(uow, ref, actor, *, lock=False):
    query = select(sealed).where(*in_scope(sealed, uow.scope), sealed.c.ref == ref)
    if lock:
        query = query.with_for_update()
    row = (await uow.session.execute(query)).mappings().first()
    if row is None:
        return None
    if row["owner_subject_id"] != actor.subject_id:
        raise NotFound("no owned credential")
    return dict(row)


async def listing(uow, actor):
    rows = (await uow.session.execute(select(sealed).where(*in_scope(sealed, uow.scope),
        sealed.c.owner_subject_id == actor.subject_id).order_by(sealed.c.ref))).mappings().all()
    return [dict(row) for row in rows]


async def insert_sealed(uow, values):
    await uow.session.execute(insert(sealed).values(**values))


async def replace(uow, row, *, kind, key_id, nonce, ciphertext, destination, entered_by, entered_at):
    changed = (await uow.session.execute(update(sealed).where(*in_scope(sealed, uow.scope),
        sealed.c.ref == row["ref"], sealed.c.owner_subject_id == row["owner_subject_id"],
        sealed.c.revision == row["revision"]).values(revision=row["revision"] + 1,
        kind=kind, key_id=key_id, nonce=nonce, ciphertext=ciphertext, destination=destination,
        entered_by=entered_by, entered_at=entered_at, verified_read_only_at=None, last_test=None, last_tested_at=None, probe_generation=0,
        success_proof=None,
        # A new value or destination is a new thing the owner has not yet vouched for as theirs alone.
        dedicated=False).returning(sealed.c.revision))).scalar_one_or_none()
    if changed is None:
        raise GuardViolation("credential revision changed")


async def mark_dedicated(uow, row, dedicated, expected_mark):
    """The owner's word that this database belongs only to this client. The credential itself is unchanged, so the
    revision, the test and every pinned query stay as they were. The update applies only at the count of marks the owner saw
    (`dedicated_mark`), and moves it on: a stale request, replayed after a later mark or unmark, finds the count moved and
    changes nothing (an A-B-A of the flag would not show in the flag itself)."""
    changed = (await uow.session.execute(update(sealed).where(*in_scope(sealed, uow.scope),
        sealed.c.ref == row["ref"], sealed.c.owner_subject_id == row["owner_subject_id"],
        sealed.c.revision == row["revision"], sealed.c.dedicated_mark == expected_mark)
        .values(dedicated=dedicated, dedicated_mark=expected_mark + 1).returning(sealed.c.revision))).scalar_one_or_none()
    if changed is None:
        raise GuardViolation("credential revision changed")


async def begin_probe(uow, row):
    generation = (await uow.session.execute(update(sealed).where(*in_scope(sealed, uow.scope),
        sealed.c.ref == row["ref"], sealed.c.owner_subject_id == row["owner_subject_id"],
        sealed.c.revision == row["revision"], sealed.c.probe_generation == row["probe_generation"])
        .values(probe_generation=row["probe_generation"] + 1, verified_read_only_at=None, last_test="testing", success_proof=None)
        .returning(sealed.c.probe_generation))).scalar_one_or_none()
    if generation is None:
        raise GuardViolation("credential probe changed")
    return {**row, "probe_generation": generation, "verified_read_only_at": None, "last_test": "testing", "success_proof": None}


async def tested(uow, row, *, tested_at, verified_at, outcome, success_proof=None):
    generation = (await uow.session.execute(update(sealed).where(*in_scope(sealed, uow.scope),
        sealed.c.ref == row["ref"], sealed.c.owner_subject_id == row["owner_subject_id"],
        sealed.c.revision == row["revision"],
        sealed.c.destination == (JSON.NULL if row["destination"] is None else row["destination"]),
        sealed.c.probe_generation == row["probe_generation"]).values(
        verified_read_only_at=verified_at, last_test=outcome, last_tested_at=tested_at,
        success_proof=success_proof if outcome == 'ok' else None)
        .returning(sealed.c.probe_generation))).scalar_one_or_none()
    return generation is not None


async def delete_pasted(uow, row):
    """The owner's own Use or Delete click on a key they pasted into a chat ends its pending row (kind `pasted`). Only that
    kind, only at the revision read, and only the owner's: anything else changes nothing and raises."""
    deleted = (await uow.session.execute(delete(sealed).where(*in_scope(sealed, uow.scope),
        sealed.c.ref == row["ref"], sealed.c.owner_subject_id == row["owner_subject_id"],
        sealed.c.revision == row["revision"], sealed.c.kind == "pasted").returning(sealed.c.ref))).scalar_one_or_none()
    if deleted is None:
        raise GuardViolation("credential revision changed")
