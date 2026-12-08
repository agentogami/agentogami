"""Append-only policy revisions (work items 02.81, 03.09; design §8.1 L785;
spec 02 dispatch-policy §4 `policy_revisions` row, state-events.md L57, L66; 's "new policy revision").

- `policy_content(spec)` and `policy_hash(spec)`: the policy's canonical content and its sha256 (`content.py`,
  re-exported here).
- `record_revision(uow, client_id, spec, ...)`: the row for this content, written only if the content is new.
  Policy is the table's one writer (`kernel/state/writers.py`); compose calls this from `register`, in the unit
  that writes the spec snapshot, so both rows land or neither does.
- `revision_of(uow, client_id, spec)`: the row for this content, read only. 02.82's `root_scope` uses it for
  `RunIdentity.policy_revision`.
- `PolicyPublication.publish_revision(controls, author)`: this deployment operator's
  controls over the current policy, preserving roles/approvals. Only a duplicate of
  the current content is reused; lifting and re-engaging append new revisions.

A revision row belongs to the whole client, not to one tenant: its `tenant_id` is `CLIENT_WIDE_TENANT` and it is
found by `client_id` and the content hash only (state-events.md L66). It is never updated: a later record of the
same content through compose returns the first row, with its first author and time.

This module uses SQLAlchemy, so the package `agentogami.kernel.policy` does not import it (see `content.py`): a
caller imports `agentogami.kernel.policy.revisions`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agentogami.contracts import GrantEndReason, PolicyControlSpec, PolicyRevision, PolicySpec, Principal
from agentogami.kernel.policy.grant_rows import end_grants
from agentogami.kernel.policy.authority import CurrentAuthority
from agentogami.kernel.policy.content import policy_content, policy_hash
from agentogami.kernel.policy.tenancy import scope_of
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import advisory_key, bounded_xact_lock

__all__ = ["LOCK_PREFIX", "PolicyPublication", "PublicationDenied", "lock_name", "policy_content", "policy_hash",
           "record_revision", "revision_of", "current_revision"]

LOCK_PREFIX = "agentogami.policy_revisions:"  # the advisory lock's name is this plus the client id: one writer per client

# `CAST(... AS bigint)`: psycopg sends a small Python int as a smaller type, and the lock takes a bigint.
_LOCK = text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))")


def lock_name(client_id: str) -> str:
    """The name of the advisory lock that makes one revision writer per client (`state.advisory.advisory_key`
    hashes it), keyed as the outbox relay's is (`kernel/events/relay.py:lock_name`, L104-110)."""
    return LOCK_PREFIX + client_id


def _of_this_client(uow: SqlUnitOfWork, client_id: str) -> None:
    # Every query is scoped by the principal's client (design §8.1 L797): the unit's scope is that client's.
    if uow.scope.client_id != client_id:
        raise ValueError("the unit of work belongs to another client")


async def _by_hash(session: AsyncSession, client_id: str, content_hash: str) -> PolicyRevision | None:
    revisions = tables.policy_revisions
    found = await session.execute(
        select(revisions).where(revisions.c.client_id == client_id, revisions.c.content_hash == content_hash)
        .order_by(revisions.c.revision.asc()).limit(1)
    )
    row = found.mappings().first()
    return None if row is None else PolicyRevision.model_validate(dict(row))


async def revision_of(uow: SqlUnitOfWork, client_id: str, spec: PolicySpec) -> PolicyRevision | None:
    """The row for `spec`'s content in `client_id`, found by its hash, or ``None`` if none was recorded. It
    reads and writes nothing else; 02.82's `root_scope` uses it for `RunIdentity.policy_revision`. A client-wide
    row: the unit's tenant does not filter it (state-events.md L66). Raises `ValueError` if `uow` is another
    client's."""
    _of_this_client(uow, client_id)
    return await _by_hash(uow.session, client_id, policy_hash(spec))


async def current_revision(uow: SqlUnitOfWork) -> PolicyRevision | None:
    """03.06/03.09: effective content protected through admission COMMIT.

    Admission takes this shared transaction lock after its run/fence lock and
    before approval consumption, budget, resource intent and event locks. Readers
    may admit concurrently; publication/compose take the same key exclusively,
    without run/budget/event locks. Neither writer may acquire those locks while
    holding the policy lock. Authority readers must not publish policy or wait
    for a transaction needing this lock (including via another session).

    COMMIT/ROLLBACK, including cancellation, releases the lock with the unit.
    A publisher that wins first is visible after the wait; one that loses cannot
    acknowledge its stop before admission commits. clock_timestamp(), unlike
    transaction-start now(), includes publications committed during that wait.

    The wait is bounded (`state.advisory.bounded_xact_lock`, 's 2 s): reference run 9 hung for good when a reader
    queued behind a waiting EXCLUSIVE request while the SHARED holder waited, in Python, for that reader. Past the
    bound the store's lock timeout (SQLSTATE 55P03) rolls the caller's unit back; admission answers it as busy.
    """
    await bounded_xact_lock(uow.session, advisory_key(lock_name(uow.scope.client_id)), shared=True, lock="policy")
    return await _effective_revision(uow, func.clock_timestamp())


async def lock_exclusive(uow):
    """Session ending shares publication's boundary; caller must hold no run lock. The wait is bounded as
    `current_revision`'s is: an EXCLUSIVE request left waiting queues every later reader behind it."""
    await bounded_xact_lock(uow.session, advisory_key(lock_name(uow.scope.client_id)), lock="policy")


async def _effective_revision(uow: SqlUnitOfWork, effective_at) -> PolicyRevision | None:
    """Read at the caller's cutoff while it holds the client's policy lock."""
    revisions = tables.policy_revisions
    row = (await uow.session.execute(select(revisions).where(
        revisions.c.client_id == uow.scope.client_id, revisions.c.effective_at <= effective_at,
    ).order_by(revisions.c.revision.desc()).limit(1))).mappings().first()
    return None if row is None else PolicyRevision.model_validate(dict(row))



# its use at L433-434 (`SELECT pg_advisory_xact_lock(:lock_key)`, then read the live total, then insert, so two
# writers of one user never read the same total): the lock is a transaction's, taken before the read that the
# write depends on. The key is `state.advisory.advisory_key` of a per-client name,
# as the outbox relay's is; with changes: the relay holds a session-level try-lock across its network call,
# but this critical section is two statements, so the lock is the transaction's and the second writer waits.
async def record_revision(
    uow: SqlUnitOfWork, client_id: str, spec: PolicySpec, *, author: str, effective_at: datetime
) -> PolicyRevision:
    """The `policy_revisions` row for `spec`'s content in `client_id`; a new row (the next revision of the
    client) only if no row has this content hash. A row already there is returned as it is: its author and
    time stay the first record's.

    One writer per client at a time: the transaction first takes `pg_advisory_xact_lock` on the client's name,
    so a second writer waits until the first commits, then finds its row by hash (READ COMMITTED sees it) or
    takes the next number: two different policies at once get consecutive revisions and never a unique
    violation, and the same policy at once is one row. The lock is released at COMMIT or ROLLBACK, so a unit that
    fails after this call leaves no row. It is no row lock, so it is in no step of `state.lock_order`: call this
    from a unit that locks none of `runs`, `budget_scopes` or `event_sequences` (compose's register unit).

    `effective_at` is when this content takes effect (aware); `author` is who recorded it. Raises `ValueError`
    for a naive time, a blank author, or a `uow` of another client, before it writes.

    Its EXCLUSIVE wait is not bounded, on purpose: its unit holds no run, budget or
    event lock and never the workspace writer, and every SHARED holder's own waits are bounded (`current_revision`,
    `lock_exclusive`, the evaluation's build read), so the wait ends when the holder's unit ends; and
    while it waits, every later reader is refused busy after 2 s, never hung. Bounding it would only make a
    deployment's policy registration fail under ordinary load.
    """
    _of_this_client(uow, client_id)
    if not author.strip():
        raise ValueError("a policy revision has an author")
    if effective_at.tzinfo is None or effective_at.utcoffset() is None:
        raise ValueError("effective_at is a time with a zone")
    content_hash = policy_hash(spec)
    session = uow.session
    await session.execute(_LOCK, {"key": advisory_key(lock_name(client_id))})
    existing = await _by_hash(session, client_id, content_hash)
    if existing is not None:
        return existing
    return await _append_revision(uow, client_id, spec, author=author, effective_at=effective_at)


async def _append_revision(uow: SqlUnitOfWork, client_id: str, spec: PolicySpec, *,
                           author: str, effective_at: datetime) -> PolicyRevision:
    """Append while the caller holds this client's policy lock; compose keeps hash deduplication."""
    session = uow.session
    revisions = tables.policy_revisions
    revision = (
        await session.execute(
            select(func.coalesce(func.max(revisions.c.revision), 0) + 1).where(revisions.c.client_id == client_id)
        )
    ).scalar_one()
    written = await session.execute(
        insert(revisions)
        .values(
            client_id=client_id,
            tenant_id=CLIENT_WIDE_TENANT,
            revision=revision,
            content_hash=policy_hash(spec),
            content=policy_content(spec),
            author=author,
            effective_at=effective_at,
        )
        .returning(*revisions.c)
    )
    await end_grants(uow, reason=GrantEndReason.POLICY_REVISION,
                     ended_at=func.clock_timestamp(), client_wide=True)
    return PolicyRevision.model_validate(dict(written.mappings().one()))


class PublicationDenied(Exception):
    """The authenticated/current identity is not this deployment's operator."""


class PolicyPublication:
    """03.09 operator control publication (design section 7.4 L704-709, section 8.1).

    Pattern from hermes-agent@0a374d167 agent/estop.py:engage (64-74): a
    durable operator engagement checked without a cache. Adaptation: append-only
    Postgres content, client isolation and no interruption of admitted calls.
    ToolPolicyService.set_policy (88-127): validate the policy and its owner,
    preserve system defaults and commit before returning. We replace only controls,
    never approval/role rules; history stays immutable and publication is serialized.
    """

    def __init__(self, units: SqlUnitOfWorkFactory, authority: CurrentAuthority, *, client_id: str,
                 clock: Callable[[], datetime]) -> None:
        self.units, self.authority, self.client_id, self.clock = units, authority, client_id, clock

    async def publish_revision(self, controls: tuple[PolicyControlSpec, ...], author: Principal) -> PolicyRevision:
        """Publish the operator's `controls` as a new revision (the class docstring). The EXCLUSIVE wait is not
        bounded, for the reason `record_revision` gives (no other lock held; every SHARED holder's waits are
        bounded, so the wait ends with the holder's unit): an operator's stop must not fail under load.
        tests/hosts/test_policy_lock_hang.py proves the cycle of reference run 9 ends with this waiter unbounded."""
        controls = PolicySpec(controls=controls).controls
        if author.client_id != self.client_id or "operator" not in author.scopes:
            raise PublicationDenied()
        async with self.units(scope_of(author)) as uow:
            await uow.session.execute(_LOCK, {"key": advisory_key(lock_name(author.client_id))})
            # Recheck after the lock wait: a stale token's former scopes grant nothing.
            try:
                current = await self.authority.current(author.client_id, author.tenant_id, author.subject_id)
            except Exception:
                raise PublicationDenied() from None
            if current is None or (
                current.principal.client_id, current.principal.tenant_id, current.principal.subject_id,
                current.principal.kind,
            ) != (author.client_id, author.tenant_id, author.subject_id, author.kind) or (
                "operator" not in current.principal.scopes
            ):
                raise PublicationDenied()
            # Immediate operator controls use the database's clock, as selection
            # does. One cutoff also makes deduplication consistent with the write;
            # record_revision retains its explicit future-effective semantics.
            now = (await uow.session.execute(select(func.clock_timestamp()))).scalar_one()
            latest = await _effective_revision(uow, now)
            if latest is None:
                raise PublicationDenied()  # register the deployment policy before publishing controls
            policy = PolicySpec.model_validate({**latest.content, "controls": controls})
            if latest.content_hash == policy_hash(policy):
                return latest
            return await _append_revision(uow, author.client_id, policy,
                                          author=author.subject_id, effective_at=now)
