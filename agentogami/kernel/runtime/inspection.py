"""The operator's view of one run (work items 02.34 and 02.45; design section 7.1 L585, runtime-hosts.md L44 and L71):
`read_inspection` is the one read behind `Runtime.inspect`, the body of `GET /api/runs/{run_id}/inspect` and of the
CLI's `agentogami inspect RUN_ID`, and returns a `RunInspection`.

`RunInspection` lives here, not in `agentogami.contracts`: no contract port returns it (runtime's port is the
`Runtime` class itself, and the host and the CLI import it from here).

The read is a function of the units of work and the actor, not of a `Runtime`: the CLI reads a run with an engine and
nothing else, no composer, model client, relay or lease (02.45), and the route and the CLI share one query instead of
two that could drift apart. `Runtime.inspect` calls it unchanged.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, select
from sqlalchemy.exc import NoResultFound

from agentogami.contracts import (
    BudgetScopeKind,
    Approval,
    Operation,
    Cost,
    Event,
    NotFound,
    Principal,
    Run,
    RunSegment,
    RunStatus,
    UsageSummary,
)
from agentogami.kernel.budget import RUN_PERIOD
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.compatibility import contract_origin_issue
from agentogami.kernel.runtime.execution import decode_history
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.erased import require_not_erased
from agentogami.kernel.state.repositories import APPROVAL_COLUMNS, in_scope

# The principal scope `inspect` requires (runtime-hosts.md L71: "operator scope"). No spec line spells the
# scope's string; this one is the operator's name in `Profile.OPERATOR` and in design section 8.5's operator.
OPERATOR_SCOPE = "operator"


class RunInspection(BaseModel):
    """One run as an operator sees it (design section 7.1 L585: "`inspect` shows the run, its segments, usage
    and events"): the `runs` row, its segments by generation, the run tree's root-run usage (settled and held,
    as `RunResult.usage`) and the run's events by seq. Frozen, and an unknown field is refused, as every
    contract record (`agentogami.contracts._Record`). Spec 03.15 adds operations, operation-attempt
    events and all approvals, each scoped to this run. Spec 05.47 adds a read-only explanation of contract and
    message-format compatibility with this worker; compatible history does not waive other resume conditions."""

    model_config = ConfigDict(frozen=True, extra="forbid", revalidate_instances="always")

    run: Run
    segments: tuple[RunSegment, ...]
    usage: UsageSummary
    events: tuple[Event, ...]
    resume_compatibility: str
    operations: tuple[Operation, ...] = ()
    attempts: tuple[Event, ...] = ()
    approvals: tuple[Approval, ...] = ()


async def root_usage(uow: SqlUnitOfWork, run: Run) -> UsageSummary:
    """The run tree's root-run budget row (`RUN_PERIOD`), settled and held, in the unit's client and tenant. The one
    usage reader: `Runtime.result` and `read_inspection` both read it here (the 02.34 review's M6)."""
    scopes = tables.budget_scopes
    row = (await uow.session.execute(
        select(scopes.c.settled, scopes.c.held, scopes.c.currency).where(
            scopes.c.client_id == uow.scope.client_id, scopes.c.tenant_id == uow.scope.tenant_id,
            scopes.c.kind == BudgetScopeKind.ROOT_RUN.value, scopes.c.key == run.root_run_id,
            scopes.c.period == RUN_PERIOD,
        )
    )).one()
    return UsageSummary(
        settled=Cost(amount=int(row.settled), currency=row.currency),
        held=Cost(amount=int(row.held), currency=row.currency),
    )


async def root_usage_rows(uow: SqlUnitOfWork, runs: list[Run]) -> dict:
    """The root-run budget rows of the trees of `runs`, by root run ID, from one read (N3); a tree with no row is left out."""
    scopes = tables.budget_scopes
    keys = sorted({run.root_run_id for run in runs})
    if not keys:
        return {}
    return {row.key: row for row in (await uow.session.execute(
        select(scopes.c.key, scopes.c.settled, scopes.c.held, scopes.c.currency).where(
            scopes.c.client_id == uow.scope.client_id, scopes.c.tenant_id == uow.scope.tenant_id,
            scopes.c.kind == BudgetScopeKind.ROOT_RUN.value, scopes.c.key.in_(keys),
            scopes.c.period == RUN_PERIOD,
        )
    )).all()}


def usage_of(rows: dict, run: Run) -> UsageSummary:
    """`root_usage`'s answer for `run` from rows read by `root_usage_rows`; `NoResultFound`, as `root_usage`'s, without one."""
    row = rows.get(run.root_run_id)
    if row is None:
        raise NoResultFound("No row was found when one was required")
    return UsageSummary(
        settled=Cost(amount=int(row.settled), currency=row.currency),
        held=Cost(amount=int(row.held), currency=row.currency),
    )


# Pattern from hermes-agent@0a374d167 hermes_cli/kanban.py:_cmd_show (L479-487: one connection reads the task,
# its events and its runs) and gateway/platforms/api_server_runs.py:_handle_get_run (L1057-1061, through
# `_load_owned_run` L1036-1054: a run the caller may not see is a 404), with changes: the caller is an operator
# of the run's client and tenant (any subject's run), the runs are the run's segments, the usage is the root-run
# budget row (as `result`) and the events are the outbox rows (as `EventStream` reads them).
async def read_inspection(units: SqlUnitOfWorkFactory, actor: Principal, run_id: str) -> RunInspection:
    """The run `run_id`, its segments, usage and events, for an operator (design section 7.1 L585;
    runtime-hosts.md L71: `GET /api/runs/{run_id}/inspect`, operator scope; work item 02.45: `agentogami inspect`).

    `actor` must hold `OPERATOR_SCOPE`; it then sees any subject's run in its client and tenant. An actor
    without the scope, a run of another client or tenant and a run that is not there are the same `NotFound`,
    never a hint that the run exists. One read-only unit in the actor's client and tenant: the `runs`
    row, its `run_segments` by generation, the root-run budget row of its tree (`usage`, as `result`) and its
    `outbox_events` by seq (every one: the stream pages them, 02.21; this view does not). `StateUnavailable`
    without the store."""
    if OPERATOR_SCOPE not in actor.scopes:
        raise NotFound(f"no run {run_id!r}")
    outbox = tables.outbox_events
    async with units(scope_of(actor)) as uow:
        await require_not_erased(uow, run_id)  # S5: the receipt wins before any `runs` decode
        run = await uow.runs.get(run_id)
        compatibility = await _resume_compatibility(uow, run)
        segments = await uow.segments.list_for_run(run_id)
        usage = await root_usage(uow, run)
        rows = await uow.session.execute(
            select(*(outbox.c[name] for name in tuple(Event.model_fields)))
            .where(
                outbox.c.client_id == uow.scope.client_id, outbox.c.tenant_id == uow.scope.tenant_id,
                outbox.c.run_id == run_id,
            )
            .order_by(outbox.c.seq)
        )
        events = tuple(Event.model_validate(dict(row)) for row in rows.mappings())
        ops, approvals = tables.operations, tables.approvals
        operations = tuple(Operation.model_validate(dict(row)) for row in (await uow.session.execute(
            select(ops).where(ops.c.run_id == run_id, *in_scope(ops, uow.scope))
            .order_by(ops.c.created_at, ops.c.op_id))).mappings())
        decisions = tuple(Approval.model_validate(dict(row)) for row in (await uow.session.execute(
            select(*APPROVAL_COLUMNS).where(approvals.c.run_id == run_id, *in_scope(approvals, uow.scope))
            .order_by(approvals.c.created_at, approvals.c.approval_id))).mappings())
    return RunInspection(run=run, segments=segments, usage=usage, events=events, operations=operations,
        attempts=tuple(event for event in events if event.type.value == "operation.attempt"), approvals=decisions,
        resume_compatibility=compatibility)


async def _resume_compatibility(uow: SqlUnitOfWork, run: Run) -> str:
    """05.47 / design section 12.6: inspect the exact history boundaries used by lifecycle._request_resume.

    Pattern from hermes-agent@0a374d167 cron/scheduler.py:CronTickYielded (L196-229: explain why a worker yields)
    and codex@a956835d codex-rs/rollout/src/recorder.rs:reject_unknown_thread_history_mode (L1223-1235: the actual
    decoder decides readability). Adapted to a SELECT-only diagnosis, never a persisted event or changed stop
    reason. Do not include stored versions or decoder errors: either can contain private content.
    """
    issue = contract_origin_issue(run.contracts_version)
    if issue is not None:
        return f"Resume blocked: run {issue}."
    runs, messages = tables.runs, tables.messages
    # Keep lifecycle._history's join, filters and ordering: only message-bearing completed runs contribute.
    prior = (await uow.session.execute(
        select(messages.c.payload, runs.c.contracts_version)
        .select_from(messages.join(runs, and_(
            runs.c.run_id == messages.c.run_id, runs.c.client_id == messages.c.client_id,
            runs.c.tenant_id == messages.c.tenant_id,
        )))
        .where(
            runs.c.client_id == uow.scope.client_id, runs.c.tenant_id == uow.scope.tenant_id,
            runs.c.session_id == run.session_id, runs.c.run_id != run.run_id,
            runs.c.status == RunStatus.COMPLETED.value,
        )
        .order_by(runs.c.created_at, runs.c.run_id, messages.c.idx)
    )).all()
    for row in prior:
        issue = contract_origin_issue(row.contracts_version)
        if issue is not None:
            return f"Resume blocked: contributing session history {issue}."
    try:
        decode_history([row.payload for row in prior])
    except ValueError:
        return "Resume blocked: contributing session history message format is unreadable by this worker."
    # As lifecycle._own_messages: own rows are scoped by run/client/tenant, not by messages.session_id.
    own = (await uow.session.execute(
        select(messages.c.payload).where(
            messages.c.run_id == run.run_id, messages.c.client_id == uow.scope.client_id,
            messages.c.tenant_id == uow.scope.tenant_id,
        ).order_by(messages.c.idx)
    )).scalars().all()
    try:
        decode_history(own)
    except ValueError:
        return "Resume blocked: run message format is unreadable by this worker."
    return "Compatible contract origin and readable message history."


__all__ = ["OPERATOR_SCOPE", "RunInspection", "read_inspection", "root_usage"]
