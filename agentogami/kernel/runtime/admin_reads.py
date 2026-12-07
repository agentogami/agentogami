"""05.21 admin metadata reads (product-ux 05.21; design sections 4.4, 8.1).

Like read_inspection, an operator reads every subject in its own client and
tenant. These projections deliberately exclude private payload columns and
never use reviewer decision eligibility or a system scope.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, select

from agentogami.contracts import NotFound, Principal, RunStatus, UsageSummary
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import in_scope


class _Metadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Unavailable(_Metadata):
    state: Literal["unavailable"] = "unavailable"
    data: None = None
    reason: str


class AdminApproval(_Metadata):
    approval_id: str
    op_id: str
    run_id: str
    tool: str
    status: Literal["pending"]
    revision: int
    created_at: datetime
    expires_at: datetime
    expired: bool


class AdminInbox(_Metadata):
    approvals: tuple[AdminApproval, ...]
    questions: Unavailable


class StatusCount(_Metadata):
    status: str
    count: int


class AdminBudgetScope(_Metadata):
    """Stored micro-unit amounts, per scope/period; never summed across scopes."""
    kind: str
    key: str
    period: str
    currency: str
    allowance: int
    settled: int
    held: int


class AdminTenant(_Metadata):
    tenant_id: str
    runs: tuple[StatusCount, ...]
    operations: tuple[StatusCount, ...]
    approvals: tuple[StatusCount, ...]
    pending_approvals: int
    expired_pending_approvals: int
    budget_scopes: tuple[AdminBudgetScope, ...]
    ledger: Unavailable
    residency: Unavailable
    admission: Unavailable
    workspaces: Unavailable


class AdminTenants(_Metadata):
    tenants: tuple[AdminTenant, ...]


class AdminWorkspaceRunUsage(_Metadata):
    run_id: str
    status: RunStatus
    usage: UsageSummary


class AdminWorkspaceUsage(_Metadata):
    source: Literal["kernel_root_budgets"] = "kernel_root_budgets"
    runs: tuple[AdminWorkspaceRunUsage, ...]


async def read_admin_workspace_usage(units: SqlUnitOfWorkFactory, actor: Principal,
                                   workspace_id: str, *, subject_id: str) -> AdminWorkspaceUsage | None:
    """Measured root budgets, once per attributed tree, without cross-scope sums.

    Reuse canonical workspace verification and inspection's one budget reader.
    Missing attribution/budget evidence never becomes a fabricated zero.
    """
    from agentogami.kernel.runtime.inspection import root_usage
    from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs

    _require_operator(actor)
    async with units(scope_of(actor)) as uow:
        roots = await associated_workspace_runs(uow, actor, workspace_id, subject_id=subject_id)
        if not roots:
            return None
        measured = []
        for run, _binding in roots:
            measured.append(AdminWorkspaceRunUsage(run_id=run.run_id, status=run.status,
                usage=await root_usage(uow, run)))
    return AdminWorkspaceUsage(runs=tuple(measured))


def _require_operator(actor: Principal) -> None:
    if OPERATOR_SCOPE not in actor.scopes:
        raise NotFound("no admin projection")



# (L111-153), with changes: identity-derived client AND tenant predicates on
# every joined table, immutable allowlisted metadata, and no synthetic wallet
# zero. The kernel's existing read_inspection supplies the operator semantics.
async def read_admin_inbox(units: SqlUnitOfWorkFactory, actor: Principal, now: datetime) -> AdminInbox:
    """Pending stored approvals, including expired pending rows marked at `now`.

    `expired` is diagnostic: this SELECT neither expires nor decides a row.
    Inclusion grants no permission to decide it. No args, description, note,
    reviewer rule, result, history, or workspace/session association is read.
    """
    _require_operator(actor)
    approvals, operations, runs = tables.approvals, tables.operations, tables.runs
    fields = tuple(name for name in AdminApproval.model_fields if name != "expired")
    async with units(scope_of(actor)) as uow:
        rows = (await uow.session.execute(
            select(*(approvals.c[name] for name in fields))
            .select_from(approvals.join(operations, approvals.c.op_id == operations.c.op_id).join(runs, and_(
                runs.c.run_id == operations.c.run_id, runs.c.run_id == approvals.c.run_id,
            )))
            .where(*in_scope(approvals, uow.scope), *in_scope(operations, uow.scope),
                   *in_scope(runs, uow.scope), approvals.c.status == "pending")
            .order_by(approvals.c.created_at, approvals.c.approval_id)
        )).mappings().all()
    return AdminInbox(
        approvals=tuple(AdminApproval(**row, expired=row["expires_at"] <= now) for row in rows),
        questions=Unavailable(reason="kernel question projection is not available"),
    )


async def read_admin_tenants(units: SqlUnitOfWorkFactory, actor: Principal, now: datetime) -> AdminTenants:
    """Measured rows for the authenticated tenant, across its subjects.

    This is not a client-wide tenant directory. Empty counts/budget rows mean
    the scoped query found none. Unsupported legacy health fields are unavailable.
    Stored pending approvals split into unexpired (> now) and expired (<= now);
    explicitly expired status rows remain in the separate status counts.
    """
    _require_operator(actor)
    counts = {}
    approvals, budgets = tables.approvals, tables.budget_scopes
    async with units(scope_of(actor)) as uow:
        for table in (tables.runs, tables.operations, approvals):
            rows = (await uow.session.execute(
                select(table.c.status, func.count().label("count"))
                .where(*in_scope(table, uow.scope)).group_by(table.c.status).order_by(table.c.status)
            )).mappings()
            counts[table.name] = tuple(StatusCount(**row) for row in rows)
        pending = (await uow.session.execute(
            select(
                func.count().filter(approvals.c.expires_at > now).label("active"),
                func.count().filter(approvals.c.expires_at <= now).label("expired"),
            ).where(*in_scope(approvals, uow.scope), approvals.c.status == "pending")
        )).one()
        budget_rows = (await uow.session.execute(
            select(*(budgets.c[name] for name in AdminBudgetScope.model_fields))
            .where(*in_scope(budgets, uow.scope))
            .order_by(budgets.c.kind, budgets.c.key, budgets.c.period)
        )).mappings().all()
    return AdminTenants(tenants=(AdminTenant(
        tenant_id=actor.tenant_id, **counts, pending_approvals=pending.active,
        expired_pending_approvals=pending.expired,
        budget_scopes=tuple(AdminBudgetScope(**row) for row in budget_rows),
        ledger=Unavailable(reason="legacy ledger has no kernel projection"),
        residency=Unavailable(reason="legacy residency has no kernel projection"),
        admission=Unavailable(reason="legacy admission health has no kernel projection"),
        workspaces=Unavailable(reason="trusted workspace to kernel association is not available"),
    ),))
