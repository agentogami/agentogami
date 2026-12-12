"""The Operator area's list of changes: the ONE writer of `operator_audit` (migration 0069, `PRIVATE_TABLE_WRITERS`).

A row says who (the actor's subject id) did what (`ACTIONS`) to which target (a provider key's reference, or `routes`) and
when. Its detail holds at most the key's last four characters (`hint`), a `revision`, a `note` and a check's `outcome` (a code
of `OUTCOMES`); nothing else is accepted here, and the table's own CHECK refuses any other key, so a key's value has nowhere to
go. Rows are insert-only (a trigger refuses an UPDATE or a DELETE). The admin routes write a change's row in the same unit of
work as the change, so a change that fails leaves no row; what did not change is recorded as itself (migration 0071): a new key
the provider refused or could not confirm (`key_refused`, with the check's outcome and nothing of the key, not even its last
four characters) and a check of the key in use (`key_tested`, with its outcome).

Imported only by the admin routes (`hosts/admin_keys.py`): no brain tool, capability or served agent reaches it.
"""
from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import Column, DateTime, MetaData, Table, Text, func, select
from sqlalchemy.dialects.postgresql import JSONB, UUID

__all__ = ["ACTIONS", "CHANGES_SHOWN", "OUTCOMES", "newest", "operator_audit", "record", "set_by"]

# The newest changes the page shows (docs/REFERENCE-PARAMETERS.md, "Operator area: provider keys"): the console's list size.
CHANGES_SHOWN: Final = 50
ACTIONS: Final = frozenset({"key_set", "key_restored", "key_removed", "route_saved", "route_restored", "route_file", "key_refused",
                            "key_tested"})
# A check's outcome as a row keeps it: `accepted` (the free check passed), `answered` (the one test message was answered), or the
# probe's fixed code of the step that did not pass (`kernel/gateway/probe.py:ProbeStep.outcome`), or `person_required` (the write
# rule refused the operator: a token where only a Google admin may change a key); any other code is `other`.
OUTCOMES: Final = frozenset({"accepted", "answered", "unreachable", "key_refused", "billing", "not_found", "rate_limited", "refused",
                             "provider_error", "redirected", "unexpected_answer", "not_listed", "timed_out", "thinking_refused",
                             "context_too_small", "context_unknown", "person_required", "other"})
CLIENT_WIDE: Final = "*"

_metadata = MetaData()
operator_audit = Table(
    "operator_audit", _metadata,
    Column("client_id", Text, primary_key=True), Column("tenant_id", Text, nullable=False),
    Column("audit_id", UUID(as_uuid=False), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("actor", Text, nullable=False), Column("action", Text, nullable=False), Column("target", Text, nullable=False),
    Column("detail", JSONB, nullable=False))


async def record(uow: Any, *, client_id: str, actor: str, action: str, target: str, hint: str | None = None,
                 revision: int | None = None, note: str | None = None, outcome: str | None = None) -> None:
    """Add one row in `uow` (the caller's unit of work, which commits it with the change it records). `outcome` is kept only as a
    code of `OUTCOMES` (anything else is `other`), so no text a caller passes reaches the row through it."""
    if action not in ACTIONS:
        raise ValueError(f"not an operator action: {action!r}")
    detail: dict[str, Any] = {}
    if hint is not None:
        detail["hint"] = hint[-4:]
    if revision is not None:
        detail["revision"] = int(revision)
    if note is not None:
        detail["note"] = note
    if outcome is not None:
        detail["outcome"] = outcome if outcome in OUTCOMES else "other"
    await uow.session.execute(operator_audit.insert().values(  # writer-check: operator_audit
        client_id=client_id, tenant_id=CLIENT_WIDE, audit_id=str(uuid.uuid4()), actor=actor, action=action, target=target,
        detail=detail))


async def newest(uow: Any, *, client_id: str, actions: frozenset[str] = ACTIONS, limit: int = CHANGES_SHOWN) -> list[dict]:
    """The newest `limit` rows of `client_id` whose action is in `actions`, newest first."""
    rows = (await uow.session.execute(
        select(operator_audit.c.created_at, operator_audit.c.actor, operator_audit.c.action, operator_audit.c.target,
               operator_audit.c.detail)
        .where(operator_audit.c.client_id == client_id, operator_audit.c.action.in_(sorted(actions)))
        .order_by(operator_audit.c.created_at.desc(), operator_audit.c.audit_id.desc()).limit(limit))).all()
    return [{"at": row.created_at.isoformat(), "actor": row.actor, "action": row.action, "target": row.target,
             **{key: value for key, value in (row.detail or {}).items() if key in ("hint", "revision", "note", "outcome")}}
            for row in rows]


async def set_by(uow: Any, *, client_id: str, targets: list[str]) -> dict[str, dict]:
    """For each target, who put its current key in place and when: the newest `key_set` or `key_restored` row."""
    if not targets:
        return {}
    newest_first = (await uow.session.execute(
        select(operator_audit.c.target, operator_audit.c.actor, operator_audit.c.created_at)
        .where(operator_audit.c.client_id == client_id, operator_audit.c.target.in_(targets),
               operator_audit.c.action.in_(("key_set", "key_restored")))
        .order_by(operator_audit.c.created_at.desc()))).all()
    found: dict[str, dict] = {}
    for row in newest_first:
        found.setdefault(row.target, {"actor": row.actor, "at": row.created_at.isoformat()})
    return found
