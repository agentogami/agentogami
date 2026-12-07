"""The `operations` row write (work item 03.01; spec 03 section 4.1: dispatch writes `operations`;
state-events.md section 4, the single-writer map; design section 8.1 L786).

`insert_operation(uow, prepared, *, status, ...)` writes a `PreparedAction` as an `operations` row in the
caller's unit of work and tenancy, and returns it as the contract's `Operation`; `OperationRepository`
(`agentogami.kernel.state.repositories`) reads it back. It holds no business rule: which status a call
starts in, and when it moves, are the write path's (03.02-03.06). The table holds the rest: one operation
per call key, one live write per resource key in a tenant, a write's key not empty, an approval or a grant
but not both, and an admitted operation's idempotency key, generation and admission time.

Only dispatch imports this module (`.importlinter`, `operation-rows-only-in-dispatch`): another component
reaches `operations` through dispatch's own functions, never through these rows. It imports SQLAlchemy, so
the package `agentogami.kernel.dispatch` does not import it (the client surface `agentogami.api` loads no
database driver).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import insert, update

from agentogami.contracts import Operation, OperationStatus, PreparedAction
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import in_scope



# (L18-43: one row from the caller's fields, in the caller's session) and agentogami's own
# `kernel/dispatch/artifacts.py:insert_artifact` (02.12: the unit's tenancy, `RETURNING` read back as the
# contract's record), with changes: the row is the prepared action's, so its ID and call key are the
# action's own (`prepare`, 03.02), not new ones.
async def insert_operation(
    uow: SqlUnitOfWork,
    prepared: PreparedAction,
    *,
    status: OperationStatus,
    approval_id: str | None = None,
    grant_id: str | None = None,
    idempotency_key: str | None = None,
    generation: int | None = None,
    admitted_at: datetime | None = None,
    reason: str | None = None,
) -> Operation:
    """Insert the `operations` row of `prepared` with `status`, in `uow`'s transaction and tenancy, and
    return it as the contract's `Operation`. It commits with `uow`.

    Raises `TypeError` for anything but a `PreparedAction`, and `ValueError` for a system scope: a row
    belongs to one tenant. A row the table refuses (a second operation of one call key, a second live
    write to one resource key) raises `IntegrityError`, and fields the `Operation` record refuses raise
    `ValidationError`; either fails the unit of work, which rolls the row back.
    """
    if not isinstance(prepared, PreparedAction):
        raise TypeError(f"an operations row takes a PreparedAction, not {type(prepared).__name__}")
    scope = uow.scope
    if scope.tenant_id is None:
        raise ValueError("an operations row belongs to one tenant: a system scope writes none")
    action = prepared.model_dump(mode="json")
    run_id, tool_call_id = prepared.call_key
    operations = tables.operations
    inserted = await uow.session.execute(
        insert(operations)
        .values(
            client_id=scope.client_id,
            tenant_id=scope.tenant_id,
            op_id=prepared.op_id,
            run_id=run_id,
            tool_call_id=tool_call_id,
            tool=prepared.tool,
            tool_version=prepared.tool_version,
            effect=prepared.effect.value,
            args=action["args"],
            resource_key=prepared.resource_key,
            preconditions=action["preconditions"],
            description=prepared.description,
            digest=prepared.digest,
            idempotency_key=idempotency_key,
            status=OperationStatus(status).value,
            approval_id=approval_id,
            grant_id=grant_id,
            generation=generation,
            admitted_at=admitted_at,
            reason=reason,
        )
        .returning(*operations.c)
    )
    return Operation.model_validate(dict(inserted.mappings().one()))


async def transition_operation(uow: SqlUnitOfWork, op_id: str, expected: tuple[OperationStatus, ...],
                               **values: object) -> Operation | None:
    """03.06 conditional transition, in the caller's scoped admission/outcome UOW."""
    table = tables.operations
    row = (await uow.session.execute(update(table).where(
        table.c.op_id == op_id, table.c.status.in_([status.value for status in expected]),
        *in_scope(table, uow.scope),
    ).values(**values).returning(*table.c))).mappings().first()
    return None if row is None else Operation.model_validate(dict(row))


async def reprepare_operation(uow: SqlUnitOfWork, op_id: str, *, expected_digest: str, preconditions: object,
                              description: str, digest: str) -> Operation | None:
    """An operation still awaiting its approval, at exactly the digest its caller read,
    takes the preconditions, description and digest its tool's own preparation computed again (its args, call key,
    resource and identity stay). In the caller's scoped unit; ``None`` when the row moved on (another refresh, a
    decision) or is not this scope's."""
    table = tables.operations
    row = (await uow.session.execute(update(table).where(
        table.c.op_id == op_id, table.c.status == OperationStatus.AWAITING_APPROVAL.value,
        table.c.digest == expected_digest, *in_scope(table, uow.scope),
    ).values(preconditions=preconditions, description=description, digest=digest).returning(*table.c))).mappings().first()
    return None if row is None else Operation.model_validate(dict(row))
