"""The model requests of an operator step that is not a run (A2-07, (9); design I2: "every model request is admitted
and recorded before it is sent"; section 9.3).

`agentogami knowledge load` re-embeds a client's exported knowledge as the operator, with no run. Its paid requests used to
go out with no reservation and no record. `OperatorAttempts` is the budget component's door for such a step: each request
is admitted through `Budget.admit`, the one brake the runs use, and recorded as a `reservations` row before it is sent.
It holds the bound on the deployment's day row, on the operator principal's day row (the operator `cli` of the tenant: its own
budget scope) and on a root-run row of the step's own, which carries the step's cap. `settle` records the usage the route
reports; unknown usage keeps the hold. A refused request writes nothing and is `LimitReached`.

The step has no run: a synthetic `Run` (never stored) answers the brake's fence, `Budget.settle` needs none for an attempt
that is not a child's, and no event is queued, because an event belongs to a run's stream. The reservation row is the
record. A hold left by an unknown usage is tiny (an embedding batch) and ends with its UTC day; `agentogami holds` lists the
holds of runs and so does not list it.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from uuid import uuid4

from agentogami.contracts import (
    Cost,
    EventDraft,
    Limits,
    Principal,
    ReservationPurpose,
    Run,
    RunFence,
    RunIdentity,
    RunScope,
    RunStatus,
    Scope,
)
from agentogami.kernel.budget.brake import Budget, Refused
from agentogami.kernel.budget.scopes import PeriodAllowances, open_root_scope
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory

__all__ = ["OperatorAttempts"]

_FAR = datetime(9999, 1, 1, tzinfo=timezone.utc)   # the synthetic run neither expires nor reaches a deadline
_SEGMENT = "operator-step"
OPERATOR_RUN_PREFIX = "operator:"


def operator_run_prefix(step: str) -> str:
    """`operator:<step>:`, how every attempt of one operator step's run id starts (`OperatorAttempts`): the typed marker a reader
    (the billing sweep) uses to tell a step's attempts from a run's."""
    if not step or ":" in step:
        raise ValueError("an operator step is a name without ':'")
    return f"{OPERATOR_RUN_PREFIX}{step}:"


def operator_step(run_id: str | None) -> str | None:
    """The step of an operator attempt's run id, or None for a run's."""
    if not isinstance(run_id, str) or not run_id.startswith(OPERATOR_RUN_PREFIX):
        return None
    step, colon, _ = run_id[len(OPERATOR_RUN_PREFIX):].partition(":")
    return step if colon and step else None


class OperatorAttempts:
    """One operator step's admitted, recorded model requests: `admit` before each request, `settle` after it.

    `principal` is the operator of the client and tenant the step works for; `allowances` are the deployment's day
    allowances (`compose.period_allowances`); `limit` is the step's own cap, the agent's per-run cap, on its root-run row;
    `step` names it in the attempts' run id (`operator:<step>:<random>`). The root-run row is opened by the first `admit`."""

    def __init__(self, units: SqlUnitOfWorkFactory, principal: Principal, *, allowances: PeriodAllowances, limit: Cost,
                 step: str, clock: Callable[[], datetime] | None = None) -> None:
        self._units, self._principal, self._limit = units, principal, limit
        self._run_id = f"{operator_run_prefix(step)}{uuid4().hex[:12]}"
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._opened = False
        # Counts nothing and holds for no time: an embedding is no model request (`Budget.admit`, W5 F3), the step makes no
        # tool call, and the synthetic run accrues no active time, so the active-time limit only has to be above zero.
        self._limits = Limits(model_requests=0, tool_calls=0, active_time_s=1.0, policy_denials=0, spend=limit.amount)
        self._budget = Budget(emit=self._no_event, fence=self._fence, clock=self._clock, allowances=allowances)

    @staticmethod
    def _no_event(uow: SqlUnitOfWork, draft: EventDraft) -> None:
        return None   # an event belongs to a run's stream; this step has none

    async def _fence(self, uow: SqlUnitOfWork, fence: RunFence) -> Run:
        scope = RunScope(allowed_tools=frozenset(), limits=self._limits, depth=0, deadline=_FAR)
        principal = self._principal
        return Run(
            client_id=principal.client_id, tenant_id=principal.tenant_id, created_at=self._clock(),
            run_id=self._run_id, session_id=self._run_id, root_run_id=self._run_id, parent_run_id=None,
            status=RunStatus.RUNNING, limit_reason=None, stop_reason=None, spec_hash="operator", core_release="operator",
            principal=principal, scope=scope, deadline=_FAR, policy_revision=0, input="operator step", result=None,
            active_time_s=0.0, active_since=None, cancel_requested=False, generation=0, lease_owner="operator",
            lease_expires_at=_FAR, revision=0, resume_requested=False, policy_denials=0,
        )

    def _identity(self) -> RunIdentity:
        return RunIdentity(principal=self._principal, acting_as=None, session_id=self._run_id, run_id=self._run_id,
                           segment_id=_SEGMENT, root_run_id=self._run_id, parent_run_id=None, policy_revision=0, generation=0)

    def _scope(self) -> Scope:
        return Scope(client_id=self._principal.client_id, tenant_id=self._principal.tenant_id)

    async def admit(self, bound: Cost, *, model: str) -> str:
        """Hold `bound` for one embedding request of `model` and return the attempt's id, which rides on the request.
        `LimitReached` when the deployment's day, the operator's day or the step's cap is spent; nothing is recorded then."""
        attempt_id = uuid4().hex
        async with self._units(self._scope()) as uow:
            if not self._opened:
                await open_root_scope(uow, self._run_id, self._limits, self._limit.currency)
            decision = await self._budget.admit(
                uow, attempt_id, self._budget.scope_keys(self._identity()), bound, ReservationPurpose.MAIN,
                fence=RunFence(run_id=self._run_id, generation=0), segment_id=_SEGMENT, role="embedding", model=model)
        self._opened = True
        if isinstance(decision, Refused):
            raise decision.stop()
        return attempt_id

    async def settle(self, attempt_id: str, actual: Cost | None, *, usage: Mapping[str, int] | None = None,
                     settled_zero: str | None = None) -> None:
        """Record the usage of the attempt (`Budget.settle`): its hold becomes spend. `actual` None keeps the hold. `settled_zero` says
        why an attempt settled at 0."""
        async with self._units(self._scope()) as uow:
            await self._budget.settle(uow, attempt_id, actual, usage=usage, settled_zero=settled_zero)
