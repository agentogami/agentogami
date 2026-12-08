"""04.39 / serialize first-message ownership before run-row locks.

The committed first run or attachment owns the conversation. Upload
conversion holds only its separate dedup lock; admission takes this lock after
request reservation and before runs, budgets and events (design 7.1, 9.1).
"""

import json
import re

from sqlalchemy import exists, select

from agentogami.contracts import NotFound, Principal, Scope
from agentogami.kernel.events.attachment_limits import MAX_ATTACHMENTS, MAX_ATTACHMENTS_ELEVATED  # noqa: F401 (re-exported)
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.advisory import advisory_key, bounded_xact_lock


def attachment_refs_checked(refs) -> tuple[str, ...]:
    """'s ordered, explicit existing artifact IDs; never infer recent uploads."""
    if not isinstance(refs, (tuple, list)) or len(refs) > MAX_ATTACHMENTS_ELEVATED:
        raise ValueError(f"attachment_refs must contain at most {MAX_ATTACHMENTS_ELEVATED} artifact references")
    if any(not isinstance(ref, str) or re.fullmatch(r"[0-9a-f]{32}", ref) is None for ref in refs):
        raise ValueError("attachment_refs must be canonical artifact references")
    return tuple(refs)


async def authorize_attachment_refs(uow: SqlUnitOfWork, principal: Principal, session_id: str, refs) -> None:
    """Admission/restart scoped association check; foreign and missing are identical."""
    refs = attachment_refs_checked(refs)
    if not refs:
        return
    source = tables.attachment_sources
    found = set((await uow.session.execute(select(source.c.artifact_id).where(
        source.c.client_id == principal.client_id, source.c.tenant_id == principal.tenant_id,
        source.c.owner == principal.subject_id, source.c.session_id == session_id,
        source.c.artifact_id.in_(refs),
    ))).scalars())
    if found != set(refs):
        raise NotFound("unknown attachment reference")



# _quota_lock_key and capture (L430-476), with changes: namespaced scoped lock,
# 's two-second acquisition bound; restore the caller's timeout immediately.
async def bounded_transaction_lock(uow: SqlUnitOfWork, namespace: str, *parts: str) -> None:
    """Live uc08/uc01 (N1): a wait past the bound is the typed `LockBusy` (`state.advisory.bounded_xact_lock`), never the
    raw lock timeout, which a route answered 500. The failed acquisition aborts the transaction: never catch it and go on
    in the same UOW; __aexit__ rolls back all admission, and a caller may run the whole unit again."""
    key = advisory_key(json.dumps([namespace, uow.scope.client_id, uow.scope.tenant_id, *parts],
                                 ensure_ascii=True, separators=(",", ":")))
    await bounded_xact_lock(uow.session, key, lock=namespace)


async def check_conversation_owner(uow: SqlUnitOfWork, principal: Principal, session_id: str) -> None:
    """Take the ownership lock; unknown sessions are available, foreign ones hidden.

    No run row lock or unbounded history fetch. Both ordinary and fresh starts,
    including starts without attachments, must call this before locking any run.
    """
    if (uow.scope.client_id, uow.scope.tenant_id) != (principal.client_id, principal.tenant_id):
        raise NotFound("no owned session")
    await bounded_transaction_lock(uow, "conversation-owner-v1", session_id)
    runs, sources = tables.runs, tables.attachment_sources
    # reference chat.py:_assert_conversation_owner and stored_content_service.py:get_owned:
    # every owner coordinate participates; no operator bypass for continuing a session.
    for table, owner in ((runs, runs.c.principal["subject_id"].astext), (sources, sources.c.owner)):
        foreign = select(table).where(
            table.c.client_id == principal.client_id, table.c.tenant_id == principal.tenant_id,
            table.c.session_id == session_id, owner.is_distinct_from(principal.subject_id),
        )
        if (await uow.session.execute(select(exists(foreign)))).scalar_one():
            raise NotFound("no owned session")
    await _refuse_erased_session(uow, session_id)


async def _refuse_erased_session(uow: SqlUnitOfWork, session_id: str) -> None:
    """/ S6.2 F5: no upload, start or fresh continuation into a conversation a workspace erasure removed.

    The runtime purge keeps only `erased_runs.session_digest`. Once every run of the session is gone, a new
    upload or start would create an unfrozen dispatch row (a permanent wedge of the dispatch purge) or a stray
    conversation under an erased id. While another workspace's or an unattributed run still holds the session
    (keep_shared) it is a live conversation and continues as before. Same answer as a foreign session:
    `NotFound`, which confirms nothing."""
    from agentogami.kernel.state.session_digest import session_digest
    runs, erased = tables.runs, tables.erased_runs
    scope = Scope(client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id)
    held = select(exists(select(runs.c.run_id).where(
        runs.c.client_id == scope.client_id, runs.c.tenant_id == scope.tenant_id, runs.c.session_id == session_id)))
    gone = select(exists(select(erased.c.run_id).where(
        erased.c.client_id == scope.client_id, erased.c.tenant_id == scope.tenant_id,
        erased.c.session_digest == session_digest(scope, session_id))))
    if (await uow.session.execute(gone)).scalar_one() and not (await uow.session.execute(held)).scalar_one():
        raise NotFound("no owned session")
