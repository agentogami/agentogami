"""The scoped read repositories (work item 02.10; design section 8.1 L796-797: "Repositories require a
scope derived from the `Principal` for every query"; state-events.md L38).

A repository is built with a session and a `Scope`, and refuses to be built without one, so no query
can run unscoped. A tenant scope reads only its own client's and tenant's rows; `Scope.system(client_id)`
(the scanner's and the relay's) reads every tenant of its own client, never another client's. A row
outside the scope is `NotFound`, exactly like an id that does not exist, so the answer never confirms
that another tenant's row exists (contracts `NotFound`).

Reads only: each table's writer (runtime, compose) writes through the unit of work's session. The
reads that later items need (the message history for 02.31, the request lookup for 02.30, the spec
snapshot for 02.90) are added by those items, on this base.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, Select, Table, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentogami.contracts import TERMINAL_RUN_STATUSES, NotFound, Run, RunSegment, Scope
from agentogami.kernel.state import tables

_TERMINAL = sorted(status.value for status in TERMINAL_RUN_STATUSES)


def run_from_row(row) -> Run:
    """D272's two private storage fields never become public Run fields.

    Keep Run's extra-field refusal for every other key; do not project a broad
    allowlist that silently accepts unexpected schema or contract drift.
    """
    values = dict(row)
    values.pop('workspace_id', None)
    values.pop('workspace_owner_subject_id', None)
    return Run.model_validate(values)


def in_scope(table: Table, scope: Scope) -> tuple[ColumnElement[bool], ...]:
    """`scope`'s filter on `table`: its client, and its tenant unless it is a system scope. The repositories
    read with it, and a writer's guarded update (03.01's row writes) takes the same filter."""
    if scope.tenant_id is None:
        return (table.c.client_id == scope.client_id,)
    return (table.c.client_id == scope.client_id, table.c.tenant_id == scope.tenant_id)


def run_tree(run_id: str, scope: Scope) -> Select:
    """The ids of `run_id` and of every run under it in `scope` (its delegated children, theirs, ...; linked by
    `parent_run_id`), as a subquery for `IN`. `run_id` itself is always in it, so a run's own rows are read as before."""
    runs = tables.runs
    tree = select(literal(run_id, type_=runs.c.run_id.type).label("run_id")).cte("run_tree", recursive=True)
    tree = tree.union_all(select(runs.c.run_id).where(runs.c.parent_run_id == tree.c.run_id, *in_scope(runs, scope)))
    return select(tree.c.run_id)


class _ScopedRepository:
    """A repository bound to one session and one `Scope`; every query it builds filters on the scope."""

    def __init__(self, session: AsyncSession, scope: Scope) -> None:
        if not isinstance(scope, Scope):
            raise TypeError(
                f"a repository takes a Scope, not {type(scope).__name__}: every query is scoped "
                "(design section 8.1 L797)"
            )
        self._session = session
        self._scope = scope

    def _in_scope(self, table: Table) -> tuple[ColumnElement[bool], ...]:
        """The scope's filter on `table`: its client, and its tenant unless it is a system scope."""
        return in_scope(table, self._scope)


class RunRepository(_ScopedRepository):
    """Reads `runs` rows as the contract's `Run` records."""

    async def get(self, run_id: str) -> Run:
        """The run `run_id` in this scope. Raises `NotFound` if there is none, or it is another
        tenant's or client's."""
        runs = tables.runs
        found = await self._session.execute(select(runs).where(runs.c.run_id == run_id, *self._in_scope(runs)))
        row = found.mappings().first()
        if row is None:
            raise NotFound(f"no run {run_id!r}")
        return run_from_row(row)

    async def session_holder(self, session_id: str) -> Run | None:
        """The session's nonterminal run (at most one, I10), else its latest run, else ``None``.

        The unit of work reads it after a violation of the one-nonterminal-run index, to name the run
        that holds the session and its status (`Conflict` `session_busy`). If that run ended in
        between, the latest run is still the one that held the session.
        """
        runs = tables.runs
        found = await self._session.execute(
            select(runs)
            .where(runs.c.session_id == session_id, *self._in_scope(runs))
            .order_by(runs.c.status.in_(_TERMINAL), runs.c.created_at.desc(), runs.c.run_id.desc())
            .limit(1)
        )
        row = found.mappings().first()
        return None if row is None else run_from_row(row)


class SegmentRepository(_ScopedRepository):
    """Reads `run_segments` rows as the contract's `RunSegment` records."""

    async def list_for_run(self, run_id: str) -> tuple[RunSegment, ...]:
        """The run's segments in this scope, by generation; none for another tenant's run."""
        segments = tables.run_segments
        found = await self._session.execute(
            select(segments)
            .where(segments.c.run_id == run_id, *self._in_scope(segments))
            .order_by(segments.c.generation)
        )
        return tuple(RunSegment.model_validate(dict(row)) for row in found.mappings())


# --- artifacts (02.12) ---
# Imported here rather than in the list at the top, so this block merges with other items' as a union.
from collections.abc import Awaitable, Callable, Iterable  # noqa: E402
from typing import TYPE_CHECKING  # noqa: E402

from sqlalchemy import Text, any_, bindparam  # noqa: E402
from sqlalchemy.dialects.postgresql import ARRAY  # noqa: E402

from agentogami.contracts import Artifact  # noqa: E402

if TYPE_CHECKING:  # the unit of work imports this module; the factory type is only named below
    from agentogami.kernel.state.uow import SqlUnitOfWorkFactory


class ArtifactRepository(_ScopedRepository):
    """Reads `artifacts` rows: which stored names a row in this scope holds, and one row by its ID
    (`get`, 02.75). The artifact store's sweep (`artifact_names`, below) asks it under
    `Scope.system(client_id)`, so a name held by any tenant of the client is kept."""

    async def named(self, names: Iterable[str]) -> frozenset[str]:
        """The names in `names` that a row in this scope holds. One bound array, whatever its length."""
        wanted = list(names)
        if not wanted:
            return frozenset()
        artifacts = tables.artifacts
        found = await self._session.execute(
            select(artifacts.c.name).where(
                artifacts.c.name == any_(bindparam("names", wanted, type_=ARRAY(Text))), *self._in_scope(artifacts)
            )
        )
        return frozenset(found.scalars())

    async def get(self, artifact_id: str) -> Artifact:
        """The row `artifact_id` in this scope (02.75: the reference a spill block names). Raises `NotFound`
        if there is none, or it is another tenant's or client's ("Another tenant's reference is not
        found")."""
        artifacts = tables.artifacts
        found = await self._session.execute(
            select(artifacts).where(artifacts.c.artifact_id == artifact_id, *self._in_scope(artifacts))
        )
        row = found.mappings().first()
        if row is None:
            raise NotFound(f"no artifact {artifact_id!r}")
        return Artifact.model_validate(dict(row))


def artifact_names(units: SqlUnitOfWorkFactory, client_id: str) -> Callable[[list[str]], Awaitable[set[str]]]:
    """The `referenced` callable of the artifact store (`agentogami.adapters.artifacts`; design section 4.5:
    the kernel never imports an adapter, so the host wires the two): `async (names) -> set`, the names
    among `names` that a row of `client_id` holds, in any of its tenants. It runs `ArtifactRepository.named`
    in a unit of work of its own under `Scope.system(client_id)`, one read per call."""
    system = Scope.system(client_id)  # checked here, once, not at the first sweep

    async def referenced(names: list[str]) -> set[str]:
        async with units(system) as uow:
            return set(await ArtifactRepository(uow.session, uow.scope).named(names))

    return referenced


# --- the tool-call index (02.54) ---
# Imported here, as the artifacts block does, so this block merges with other items' as a union.
from sqlalchemy import or_  # noqa: E402


class ToolCallIndexRepository(_ScopedRepository):
    """Reads `message_tool_calls` rows, the run's tool-call index (design section 8.1; state-events.md L52),
    for the gateway's ID normalization (design section 7.2 step 4) and for `read_artifact`'s producing tool
    (`tool_of`, 04.37). Runtime is the table's writer."""

    async def tool_of(self, run_id: str, tool_call_id: str) -> str | None:
        """The name of the tool the run's call `tool_call_id` called, in this scope; None when the index holds
        no such call (another tenant's run included)."""
        calls = tables.message_tool_calls
        found = await self._session.execute(
            select(calls.c.tool_name).where(
                calls.c.run_id == run_id, calls.c.tool_call_id == tool_call_id, *self._in_scope(calls)
            )
        )
        return found.scalars().first()

    async def taken(self, run_id: str, ids: Iterable[str]) -> frozenset[str]:
        """Of the IDs the run has stored, those a call of `ids` could collide with: each of `ids` itself and
        each `<id>_d<n>` (the suffixes `agentogami.kernel.gateway.call_ids` hands out). One query, whatever the
        length of `ids` and of the run's index; none for no IDs."""
        wanted = sorted(set(ids))
        if not wanted:
            return frozenset()
        calls = tables.message_tool_calls
        column = calls.c.tool_call_id
        found = await self._session.execute(
            select(column).where(
                calls.c.run_id == run_id,
                *self._in_scope(calls),
                or_(column.in_(wanted), *(column.startswith(f"{each}_d", autoescape=True) for each in wanted)),
            )
        )
        return frozenset(found.scalars())


# --- reservations (02.56) ---
# Imported here, as the blocks above do, so this block merges with other items' as a union.
from collections.abc import Mapping  # noqa: E402
from typing import Any  # noqa: E402

from agentogami.contracts import Reservation  # noqa: E402


class ReservationRepository(_ScopedRepository):
    """Reads `reservations` rows, the attempt records, as the contract's `Reservation` records (design section 8.1;
    state-events.md L54): the model census reads a run's attempts here (A1, 02.56). Budget is the table's writer."""

    async def list_for_run(self, run_id: str) -> tuple[Reservation, ...]:
        """The run's reservations in this scope, in the order they were admitted (each admission commits its own
        unit, design section 7.2 step 2); none for another tenant's run."""
        reservations = tables.reservations
        found = await self._session.execute(
            select(reservations)
            .where(reservations.c.run_id == run_id, *self._in_scope(reservations))
            .order_by(reservations.c.created_at, reservations.c.attempt_id)
        )
        return tuple(reservation_from_row(row) for row in found.mappings())


def reservation_from_row(row: Mapping[str, Any]) -> Reservation:
    """A `reservations` row as the contract's `Reservation`: its money columns become `Cost`s in the row's one
    currency, and the contract checks the row's own rules again (one root-run key, unique keys, settled exactly when
    it has an actual, a hold never above its bound). The one place a row is read this way: budget's
    `scopes.reservation_record` calls it (budget is a layer above state, `.importlinter`'s `kernel-layers`
    contract), as does the census through `ReservationRepository`, so they cannot drift."""
    currency = row["currency"]
    record: dict[str, Any] = {name: value for name, value in row.items() if name != "currency"}
    for name in ("bound", "held", "actual"):
        amount = row[name]
        record[name] = None if amount is None else {"amount": amount, "currency": currency}
    return Reservation.model_validate(record)


# --- migration 0002 (03.01): operations, approvals, session grants ---
# Imported here, as the blocks above do, so this block merges with other items' as a union. Reads only: dispatch
# writes `operations` (`kernel/dispatch/operation_rows.py`) and policy writes `approvals` and `session_grants`
# (`kernel/policy/approval_rows.py`, `grant_rows.py`). Pattern
# backend/app/repositories/mcp_approval_repo.py:MCPApprovalRepository (`get_any` L82-96: one row by its id, None
# for another user's; `get_active_for_conversation` L61-80: the pending ones), with changes: a row out of scope
# is `NotFound`, and the pending list is the scope's, soonest expiry first.
from agentogami.contracts import Approval, ApprovalStatus, Operation, SessionGrant  # noqa: E402

# The `Approval` record's columns of an `approvals` row: the row also holds the request's and the decision's
# details (`run_id`, `tool`, `note`, `status_reason`, `decided_at`, `consumed_at`), which the record leaves out.
APPROVAL_COLUMNS = tuple(tables.approvals.c[name] for name in Approval.model_fields)


class OperationRepository(_ScopedRepository):
    """Reads `operations` rows as the contract's `Operation` records (spec 03 section 4.1)."""

    async def has_unresolved_writes(self, run_id: str) -> bool:
        """03.12/I7: read under the caller's run lock; READ has no external effect.

        In the run's tree, the run and every run under it (a delegated child, its children, ...; `parent_run_id`):
        a child records its writes under its own run id, in a session of its own, and an unknown outcome there stops the
        run above it as one of its own does (design 7.1's stopping rule, invariant 6)."""
        ops = tables.operations
        return (await self._session.execute(select(ops.c.op_id).where(
            ops.c.run_id.in_(run_tree(run_id, self._scope)), ops.c.effect != "read",
            ops.c.status.in_(("admitted", "unknown")), *self._in_scope(ops),
        ).limit(1))).first() is not None

    async def unresolved_writes(self, run_id: str) -> tuple[str, ...]:
        """03.13/7.7: truthful scoped IDs, including a cancelled thread still running."""
        ops = tables.operations
        return tuple((await self._session.execute(select(ops.c.op_id).where(
            ops.c.run_id == run_id, ops.c.effect != "read",
            ops.c.status.in_(("admitted", "unknown")), *self._in_scope(ops),
        ).order_by(ops.c.op_id))).scalars())

    async def resource_holder(self, resource_key: str | None, op_id: str) -> str | None:
        """The status (`admitted` or `unknown`) of another operation that holds this resource in this scope, or None. A resource
        has one live holder at most (`uq_operations_live_resource_key`)."""
        if resource_key is None:
            return None
        ops = tables.operations
        return (await self._session.execute(select(ops.c.status).where(
            ops.c.resource_key == resource_key, ops.c.op_id != op_id,
            ops.c.status.in_(("admitted", "unknown")), *self._in_scope(ops),
        ).limit(1))).scalar_one_or_none()

    async def get(self, op_id: str) -> Operation:
        """The operation `op_id` in this scope. Raises `NotFound` if there is none, or it is another
        tenant's or client's."""
        operations = tables.operations
        found = await self._session.execute(
            select(operations).where(operations.c.op_id == op_id, *self._in_scope(operations))
        )
        row = found.mappings().first()
        if row is None:
            raise NotFound(f"no operation {op_id!r}")
        return Operation.model_validate(dict(row))

    async def by_call(self, run_id: str, tool_call_id: str) -> Operation | None:
        """The exact logical call in this repository's scope, or None for an absent call (03.02;
        design section 7.5). An operation from another tenant/client is absent in this scope.
        """
        operations = tables.operations
        found = await self._session.execute(select(operations).where(
            operations.c.run_id == run_id, operations.c.tool_call_id == tool_call_id, *self._in_scope(operations),
        ))
        row = found.mappings().first()
        return None if row is None else Operation.model_validate(dict(row))


class ApprovalRepository(_ScopedRepository):
    """Reads `approvals` rows as the contract's `Approval` records (spec 03 section 4.1)."""

    async def get(self, approval_id: str) -> Approval:
        """The approval `approval_id` in this scope. Raises `NotFound` if there is none, or it is another
        tenant's or client's."""
        approvals = tables.approvals
        found = await self._session.execute(
            select(*APPROVAL_COLUMNS).where(approvals.c.approval_id == approval_id, *self._in_scope(approvals))
        )
        row = found.mappings().first()
        if row is None:
            raise NotFound(f"no approval {approval_id!r}")
        return Approval.model_validate(dict(row))

    async def list_pending(self, *, run_id: str | None = None) -> tuple[Approval, ...]:
        """The `pending` approvals in this scope, soonest expiry first (then by ID); only run `run_id`'s
        when it is given. Whether one has expired by now is its caller's to judge."""
        approvals = tables.approvals
        where = [approvals.c.status == ApprovalStatus.PENDING.value, *self._in_scope(approvals)]
        if run_id is not None:
            where.append(approvals.c.run_id == run_id)
        found = await self._session.execute(
            select(*APPROVAL_COLUMNS).where(*where).order_by(approvals.c.expires_at, approvals.c.approval_id)
        )
        return tuple(Approval.model_validate(dict(row)) for row in found.mappings())

    async def declined_in_run(self, run_id: str, digest: str, *, spoken_by: str) -> bool:
        """Whether run `run_id` holds a declined card for exactly this call. A card that `spoken_by` declined with a note of
        their own does not count: the note is their next message, and the model may answer it with the call."""
        approvals = tables.approvals
        found = await self._session.execute(select(approvals.c.decided_by, approvals.c.note).where(
            approvals.c.run_id == run_id, approvals.c.digest == digest,
            approvals.c.status == ApprovalStatus.DENIED.value, *self._in_scope(approvals)))
        return any(by != spoken_by or not (note or "").strip() for by, note in found)


class SessionGrantRepository(_ScopedRepository):
    """Reads `session_grants` rows as the contract's `SessionGrant` records (spec 03 section 4.1)."""

    async def get(self, grant_id: str) -> SessionGrant:
        """The grant `grant_id` in this scope, live or ended. Raises `NotFound` if there is none, or it is
        another tenant's or client's."""
        grants = tables.session_grants
        found = await self._session.execute(select(grants).where(grants.c.grant_id == grant_id, *self._in_scope(grants)))
        row = found.mappings().first()
        if row is None:
            raise NotFound(f"no session grant {grant_id!r}")
        return SessionGrant.model_validate(dict(row))
