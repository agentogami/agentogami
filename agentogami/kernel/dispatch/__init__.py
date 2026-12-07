"""Dispatch (design §4.3, §4.6 L361–363, §7.3, I3; spec 02 dispatch-policy): every tool call in a
kernel run reaches it.

- `ToolRegistry`: the `ToolSpec` of each tool dispatch knows (`registry.py`);
- `KernelToolCapability`: the outermost `wrap_tool_execute`, the decision point, and its READ path
  (`capability.py`); `authorized_action()`: the `AuthorizedAction` of the call running now;
- a read's bound (`run_bounded`, Hermes's `run_bounded_async`) and `BudgetPort`, what dispatch asks
  of budget to bound a read by the run's time left and to admit and settle a paid read (`bounds.py`,
  02.74);
- `prepare`: a read's canonical args, digest and `op_id`; `prepare_write` adds the declared
  resource, preconditions and reviewer description (`prepare.py`, 03.02);
- `replay_check`: the read-only operation lookup in authenticated tenancy (`replay.py`, 03.02);
- `GuardToolset`: the verification point, which runs nothing without the call's dispatch token
  (`guard.py`);
- `DispatchObserver`: what the tool census sees; production leaves it unset (`observer.py`);
- `tool(spec)`: declares a native tool, `async def f(action, ctx) -> ToolOutcome`, which
  `agentogami.api` re-exports; `sdk_tool(binding)`: the SDK tool that runs it with its
  `AuthorizedAction` (`native.py`);
- what a result too large for the model becomes, its `<persisted-output>` block or its start and end,
  and a step's budget for results (`spill.py`, 02.75; the capability's step 8 and `after_node_run`);
- `NoPendingApprovals`: runtime's `PendingRejector` until spec 03, a no-op (`pending.py`, 02.42).

Not imported here: `artifacts.py` (it imports SQLAlchemy), `artifact_spill.py`, the spill writer compose
builds, `audit_unit.py` and `operation_lookup.py` (they reach the database), `read_artifact.py`,
the kernel's own tool that reads a spilled result back (04.37; it reads state's repositories). (`legacy.py`, the 02.72
legacy tool adapter, was deleted in 05.74.)

Dispatch imports `agentogami.contracts` and `agentogami.kernel.policy`, which sits below it, and never a
kernel component beside or above it (design §4.5). Budget, beside it, comes in as a port: compose
(02.90) hands `KernelToolCapability` the `Budget` and state's unit-of-work factory.
"""

from agentogami.kernel.dispatch.capability import KernelToolCapability, authorized_action, denial
from agentogami.kernel.dispatch.guard import GuardToolset
from agentogami.kernel.dispatch.native import sdk_tool, tool
from agentogami.kernel.dispatch.observer import DispatchObserver
from agentogami.kernel.dispatch.pending import NoPendingApprovals
from agentogami.kernel.dispatch.prepare import prepare
from agentogami.kernel.dispatch.replay import replay_check
from agentogami.kernel.dispatch.registry import ToolRegistry

__all__ = [
    "DispatchObserver",
    "GuardToolset",
    "KernelToolCapability",
    "NoPendingApprovals",
    "ToolRegistry",
    "authorized_action",
    "denial",
    "prepare",
    "replay_check",
    "sdk_tool",
    "tool",
]
