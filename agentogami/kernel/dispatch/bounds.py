"""A read's bound, and the budget port dispatch admits paid reads through (work item 02.74; spec 02
dispatch-policy §5 row 02.74; design §7.3 steps 5–6 and the READ column, §9.4 L958).

- `run_bounded(awaitable, timeout_s, label=...)`: Hermes's `run_bounded_async`, ported. The awaitable
  runs in a task of its own, created in the caller's context (so a handler sees the call's
  `authorized_action()`). Past `timeout_s` the task is cancelled and abandoned, never awaited, and
  `TimeoutError` is raised; a done-callback retrieves the task's outcome, so nothing logs "never
  retrieved". A cancel of the caller (the run stopped) abandons the task too and propagates
  unchanged.
- `BudgetPort`: what dispatch asks of budget (`agentogami.kernel.budget.Budget`, 02.60–02.63): the scope
  keys of a run, `admit` and `settle` of an attempt, and `remaining`, whose `time_left_s` caps a read,
  whose `cost_left.currency` is the budget's currency and whose `cancel_requested` refuses a read (02.34).
  `refusal(decision)` reads budget's answer to an admission: the reason of a `Refused`, or `None` for an
  `Admitted`.

Dispatch takes budget as a port and imports neither budget nor state: `agentogami.api` imports dispatch
(its native `tool`), and what a client imports loads no SQLAlchemy (`.importlinter` contract
`api-loads-no-driver-or-sdk`). Compose (02.90) hands the capability the `Budget` and state's
unit-of-work factory.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from typing import Any, Protocol, TypeVar

from agentogami.contracts import BudgetScopeKey, Cost, Reservation, ReservationPurpose, RunFence, RunIdentity

T = TypeVar("T")


class TimeLeft(Protocol):
    """What dispatch reads of budget's `Remaining`."""

    @property
    def time_left_s(self) -> float: ...

    @property
    def cost_left(self) -> Cost: ...

    @property
    def cancel_requested(self) -> bool: ...


class BudgetPort(Protocol):
    """The part of budget's `Budget` dispatch uses (gateway-budget.md §4): `uow` is a unit of work
    from the unit-of-work factory compose hands dispatch with it."""

    def scope_keys(self, identity: RunIdentity) -> Sequence[BudgetScopeKey]: ...

    async def admit(
        self,
        uow: Any,
        attempt_id: str,
        scopes: Sequence[BudgetScopeKey],
        bound: Cost,
        purpose: ReservationPurpose,
        *,
        fence: RunFence,
        segment_id: str,
    ) -> object: ...

    async def settle(self, uow: Any, attempt_id: str, actual: Cost | None) -> object: ...

    async def remaining(self, uow: Any, run_id: str) -> TimeLeft: ...


def refusal(decision: object) -> str | None:
    """Budget's answer to an admission: `None` for `Admitted` (it holds a `Reservation`), else the
    reason of `Refused` as a string (a `LimitReason` value, or `cancelled`). Anything else raises
    `TypeError`: an answer dispatch cannot read admits nothing."""
    if isinstance(getattr(decision, "reservation", None), Reservation):
        return None
    reason = getattr(decision, "reason", None)
    if reason is None:
        raise TypeError(f"budget answered an admission with {type(decision).__name__}, neither Admitted nor Refused")
    return str(reason)


# Ported from hermes-agent@0a374d167 agent/deadline.py:_consume_abandoned (L192–198), unchanged.
def _consume_abandoned(task: asyncio.Future[Any]) -> None:
    """Observe an abandoned task's outcome so it never logs 'never retrieved'."""
    try:
        if not task.cancelled():
            task.exception()
    except Exception:
        pass


# Ported from hermes-agent@0a374d167 agent/deadline.py:_abandon (L201–204), unchanged.
def _abandon(task: asyncio.Future[Any]) -> None:
    """Cancel ``task`` and never await it; its outcome is consumed so it stays unobserved-safe."""
    task.cancel()
    task.add_done_callback(_consume_abandoned)


# Ported from hermes-agent@0a374d167 agent/deadline.py:run_bounded_async (L229–295), with changes:
# - the deadline is a loop timer (`call_later`), not a daemon `threading.Timer`, and there is no second
#   timer that dumps the threads' stacks when the loop is blocked: the host's watchdog reports a stalled
#   loop already (`agentogami/hosts/loop.py:start_loop_heartbeat`, rule 5), and an expiry a blocked
#   loop cannot process waits for the loop either way (Hermes's timer, too, only `call_soon_threadsafe`s
#   it);
# - a timeout is always given, there is no `on_abandon` cleanup or backend mark, and the result is the
#   value itself: on expiry it raises `TimeoutError` (dispatch's failed read, §7.3 READ column) instead of
#   returning a `BoundedResult`. The "timed out" WARNING is the failed read's (`capability.failed_read`).
async def run_bounded(awaitable: Awaitable[T], timeout_s: float, *, label: str,
                      retain_on_cancel: bool = False) -> T:
    """Bound the ordinary waiter; retain an admitted cancelled write's result.

    With `retain_on_cancel`, 03.13's detached receipt task keeps waiting past the
    bound after cooperative cancellation. The runtime waiter already returned;
    this is neither a resend nor evidence of a failed effect (design 7.7).
    """
    task = asyncio.ensure_future(awaitable)
    loop = asyncio.get_running_loop()
    deadline: asyncio.Future[None] = loop.create_future()

    def _mark_expired() -> None:
        if not deadline.done():
            deadline.set_result(None)

    timer = loop.call_later(timeout_s, _mark_expired)
    try:
        try:
            done, _ = await asyncio.wait({task, deadline}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            _abandon(task)  # the CALLER cancelled us; `task` must not run unobserved
            raise
        if task in done:
            if not deadline.done():
                deadline.cancel()
            return await task

        if retain_on_cancel:
            from agentogami.kernel.dispatch.cancellation import retaining_cancelled_outcome
            if retaining_cancelled_outcome():
                # 7.7: the bounded run waiter already left. This task owns only
                # the admitted result/receipt; cancelling an arbitrary to_thread
                # await would discard its return while the effect still executes.
                return await task
        _abandon(task)
        raise TimeoutError(f"{label} exceeded its time limit of {timeout_s:g}s and was cancelled")
    finally:
        timer.cancel()
