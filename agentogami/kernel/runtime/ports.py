"""The ports runtime takes by injection that `contracts` does not already name (runtime-hosts.md section 4,
"Ports injected by bootstrap"; design section 4.5: runtime never imports compose, policy's later items or the
hosts, which wire these).

- `RootScope`: policy's root scope and current policy revision (02.82 implements it: `policy.root.RootScopeBinding`;
  bootstrap binds it, 02.42; tests stub it).
- `AgentCheck`: compose's run-start kernel check of an assembled engine (02.32; `Composer.check`).
- `PollingTools`: the names of an assembled engine's polling tools (02.33, `Composer.polling_tools`).
- `ExecuteTools`: the names of its code-execution tools (H1-04, `Composer.execute_tools`).
- `RunEnd`: the kernel capability's own end of a run the SDK leaves without a result (02.33; `Composer.end_run`).

The other ports runtime takes are `contracts`' `PendingRejector` (dispatch's `reject_pending`, a no-op until
spec 03) and `AgentAssembler` (compose's `assemble`), budget's `Emit` (events' `emit`, injected so tests can
record the drafts, as budget takes it) and `Budget`, and events' `DeltaChannel`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from agentogami.contracts import AuthorizedAction, Principal, Run, RunDeps, RunScope, SpecRef, VerificationStatus
from agentogami.kernel.budget.children import ChildAdmission
from agentogami.kernel.state import SqlUnitOfWork


class RunSpecResolver(Protocol):
    """04.60: compose validates a same-client snapshot into its complete SpecRef."""

    async def __call__(self, uow: SqlUnitOfWork, client_id: str, spec_hash: str) -> SpecRef: ...


class VerificationStatusRead(Protocol):
    """04.90 / P04-8: trusted host read inside runtime's authorized result unit.

    The host resolves the run's pinned capability reader. No capability receives
    this unit of work, and runtime never imports capability tables.
    """

    async def __call__(self, uow: SqlUnitOfWork, run: Run) -> VerificationStatus: ...


class ChildAuthorization(Protocol):
    """Dispatch rechecks current authority and returns the pinned 04.61 ceiling."""

    async def __call__(self, uow: SqlUnitOfWork, parent: Run, deps: RunDeps,
                       action: AuthorizedAction, spec_ref: SpecRef) -> ChildAdmission: ...


class RootScope(Protocol):
    """policy -> runtime (runtime-hosts.md section 4: "`root_scope` and the current policy revision
    (policy)"; design section 7.1 step 3). Given the start's unit of work, the `Principal` and `now` (the
    runtime's clock) and start's mode (03.23), it returns the run's root `RunScope`, whose `deadline` is absolute (design section 5
    L420-423: it spans approval waits), and the current policy revision, which the run row records
    (`RunIdentity.policy_revision`).

    It reads through `uow`, inside the start transaction, so the scope and the revision are the ones the run
    is admitted under. It writes nothing: `policy_revisions` is policy's own table, written by 02.81 when a
    policy changes, not at a start. Policy is below runtime in `.importlinter`'s `kernel-layers`, so policy
    implements this structurally and never imports it; its result is a plain tuple for the same reason."""

    async def __call__(
        self, uow: SqlUnitOfWork, principal: Principal, now: datetime, *, mode: str = "work",
    ) -> tuple[RunScope, int]: ...


class AgentCheck(Protocol):
    """compose -> runtime: the run-start kernel check (spec 01 App. A row G12: "runtime re-runs the check at run
    start"; runtime-hosts.md section 5 row 02.32: `execute` "refuses an agent whose kernel capability is not
    outermost, by identity"). Given the `AssembledAgent.engine` runtime is about to drive, it returns `None` when
    the engine is one compose built and still holds the instances compose built it with (the kernel capability
    first, the model guard last, the governed model, instrumentation off), and raises `GovernanceBypass` (a run
    start that skips the governed path; `SpecRejected` is a spec refused at build) otherwise, an engine compose
    never built included.

    Runtime cannot import compose (`.importlinter`'s `kernel-layers`), so compose implements this structurally
    (`Composer.check`) and bootstrap wires it (02.42). Runtime calls it after `assemble` and before any model
    request; `Composer.check` runs 02.93's `check_composition` in it."""

    def __call__(self, engine: object) -> None: ...


class PollingTools(Protocol):
    """compose -> runtime: the names of the tools of an assembled engine that poll (`ToolSpec.polling`), read
    from the tool bindings when compose assembled it. Runtime marks a call of one of them `polling` for the
    no-progress guard (`ProgressCall.polling`), which never counts a repeat made only of polling calls; runtime
    cannot see a `ToolSpec` itself. Raises `GovernanceBypass` for an engine compose did not assemble (as `AgentCheck`).

    Compose implements it structurally (`Composer.polling_tools`) and bootstrap wires it (02.42)."""

    def __call__(self, engine: object) -> frozenset[str]: ...


class ExecuteTools(Protocol):
    """compose -> runtime: the names of the tools of an assembled engine that execute code (`ToolSpec.effect` is
    `EXECUTE`), read from the tool bindings when compose assembled it, as `PollingTools` reads the polling ones.
    Runtime marks a call of one of them `execute` for the no-progress guard (`ProgressCall.execute`), which drops
    the per-call ids of such a result before it compares (H1-04). Raises `GovernanceBypass` for an engine
    compose did not assemble.

    Compose implements it structurally (`Composer.execute_tools`) and bootstrap wires it."""

    def __call__(self, engine: object) -> frozenset[str]: ...


class RunEnd(Protocol):
    """compose -> runtime: what the kernel capability does at the end of a run (`after_run`: the run's kept
    results dropped, then its kept refusal raised again, G10), for a run the SDK ends without it. The SDK calls
    `after_run` only for a run that has a result (pydantic_ai 1.107.1 `agent/__init__.py` L1651-1676), so a segment
    runtime ends at a stop, mid-run, would never see a refusal a client hook swallowed (the 02.32 review's M8).

    Given the engine and its `AgentRun` (still open), it returns `None` when the run has no refusal, and raises the
    refusal (`GuardViolation`, `GovernanceBypass`) otherwise; `GovernanceBypass` for an engine compose did not
    assemble. Runtime calls it before it ends a stopped segment, so a refused run fails instead of ending stopped.
    Runtime cannot import dispatch or compose, so compose implements it (`Composer.end_run`) and bootstrap wires
    it (02.42)."""

    async def __call__(self, engine: object, run: object) -> None: ...
