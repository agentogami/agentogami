"""runtime (design section 4.3 L312, section 7.1; spec 02 runtime-hosts.md, work items 02.30-02.35): the run
lifecycle. 02.30 builds `Runtime.start`; claim, fence and renew (02.31, with the worker's `RunLease` and its
renewal loop, `LeaseKeeper`), execute (02.32), the stopping rule (02.33), cancel and inspect (02.34), and
recover and resume (02.35) extend the same class. `inspect` returns a `RunInspection` (`inspection`) to an actor
with `OPERATOR_SCOPE`.

runtime writes `run_requests`, `runs`, `run_segments`, `messages` and `message_tool_calls` (the single-writer
map, state-events.md section 4). In `.importlinter`'s `kernel-layers` it may import policy, budget, events,
state and contracts, never compose, gateway, dispatch, context or the hosts: it receives built agents and
every other port by injection (`ports`).
"""

from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE, RunInspection
from agentogami.kernel.runtime.lease import LeaseKeeper, RunLease
from agentogami.kernel.runtime.lifecycle import Runtime, request_fingerprint
from agentogami.kernel.runtime.ports import AgentCheck, ExecuteTools, PollingTools, RootScope, RunEnd
from agentogami.kernel.runtime.stop import RunStop

__all__ = [
    "OPERATOR_SCOPE", "AgentCheck", "ExecuteTools", "LeaseKeeper", "PollingTools", "RootScope", "RunEnd", "RunInspection", "RunLease",
    "RunStop", "Runtime", "request_fingerprint",
]
