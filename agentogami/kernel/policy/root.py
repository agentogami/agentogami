"""The root scope port: what runtime calls at `start` to get a run's `RunScope` and policy revision (work item
02.82; design §7.1 step 3, §5 L411-423, §9.1 L918; spec 02 dispatch-policy §4 `policy.root_scope` row;
runtime-hosts.md §4 "Ports injected by bootstrap").

`RootScopeBinding` joins the pure `root_scope` (`scoping.py`) to the deployment's policy: bootstrap builds it
once from the registered spec's `policy:` section, the agent's `ToolSpec`s, the root run's `Limits` and the
deadline's length (02.42 binds it, compose and 02.92 compute those; none of that is here). Its call has the
shape of runtime's `RootScope` port, `(uow, principal, now, *, mode="work") -> (RunScope, policy_revision)`, which it
satisfies structurally: policy sits below runtime in the kernel layers (design §4.5) and never imports it.

It validates the registered policy and reads current controls through the start's own unit of work.
04.82 / brain-growth section 4.6: the shared policy lock protects new admission through COMMIT;
operator publication takes the same lock exclusively. Starts never write policy revisions.

This module uses SQLAlchemy (through `revisions.py`), so the package `agentogami.kernel.policy` does not import
it, as it does not import `revisions.py`: the client surface `agentogami.api` reaches the package through dispatch
and must load no database driver (`.importlinter`, `api-loads-no-driver-or-sdk`; `__init__.py`). A caller
imports `agentogami.kernel.policy.root`.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from agentogami.contracts import GuardViolation, Limits, PolicySpec, Principal, RunScope, ToolSpec
from agentogami.kernel.policy.revisions import current_revision, revision_of
from agentogami.kernel.policy.scoping import checked_capability_of, checked_tools, root_scope
from agentogami.kernel.state import SqlUnitOfWork

__all__ = ["RootScopeBinding"]


@dataclass(frozen=True, eq=False)
class RootScopeBinding:
    """Runtime's `RootScope` port for one deployment: `policy` is the registered spec's `policy:` section (its
    content hash finds the revision), `tools` the agent's `ToolSpec`s, `limits` the root run's limits, and
    `deadline_s` the length of the run's deadline in seconds, counted from admission (a positive, finite
    number; it spans approval waits, design §9.1 L918). `capability_of` maps a tool name to the capability that
    contributed it: compose records it, and a tool from `tools.modules` has no entry. It is empty by
    default, and Chat mode reads it (`scoping.CHAT_DROPS`). Runtime passes the start's validated mode
    (03.23); the resulting scope is stored once and recovery uses that stored scope.

    Built once, at bootstrap: `deadline_s` is checked and `tools` read and copied into a tuple there (a bare
    string, a non-`ToolSpec` item or two tools of one name raise), and `capability_of` is checked and copied
    into a read-only mapping (a key naming no tool raises), so a list or dict the host keeps and changes later
    changes nothing. The binding cannot be changed after that.

    `spend_source` is the host's way to let the operator replace the root run's spend limit without a restart. When set, it
    is awaited in the start's own unit of work, at the moment of each start, and a non-None answer (micro-units) replaces
    `limits.spend` for that run's scope; `None` keeps `limits.spend`, the file's value. Nothing is cached here, and a run already
    admitted keeps its stored scope (recovery never calls this port again). The source decides nothing else: every other limit
    stays the binding's."""

    policy: PolicySpec
    tools: Sequence[ToolSpec]
    limits: Limits
    deadline_s: float
    capability_of: Mapping[str, str] = field(default_factory=dict)
    spend_source: Callable[[SqlUnitOfWork], Awaitable[int | None]] | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.deadline_s, bool)
            or not isinstance(self.deadline_s, (int, float))
            or not 0 < self.deadline_s < math.inf  # false for NaN as well
        ):
            raise ValueError("deadline_s is a positive, finite number of seconds")
        object.__setattr__(self, "tools", checked_tools(self.tools))  # frozen: the checked copy goes in this way
        object.__setattr__(self, "capability_of", checked_capability_of(self.tools, self.capability_of))

    async def __call__(
        self, uow: SqlUnitOfWork, principal: Principal, now: datetime, *, mode: str = "work",
    ) -> tuple[RunScope, int]:
        """The root `RunScope` for `principal`, with the deadline `now` + `deadline_s`, and the number of the
        current revision in the principal's client, protected through admission COMMIT.

        `now` is runtime's clock, an aware time. A `principal` of another client than `uow.scope.client_id` is a
        `ValueError` before anything is read: the unit's reads are scoped by its client (design §8.1 L797), and
        another client's principal must not get this client's revision. A policy with no recorded revision is a
        `RuntimeError` naming `Composer.register`: a policy that was never registered admits no run (fail
        closed), and `start`'s unit rolls back."""
        if principal.client_id != uow.scope.client_id:
            raise ValueError("the principal belongs to another client than the unit of work")
        revision = await revision_of(uow, principal.client_id, self.policy)
        if revision is None:
            raise RuntimeError(
                "no policy revision is recorded for this policy: register the spec (Composer.register) before "
                "a run starts"
            )
        # Ported from hermes-agent@0a374d167 agent/estop.py:check_paused,
        # with changes: existing scoped policy controls and transactional locking
        # replace the sentinel. Task/trigger starts share this root boundary;
        # runtime resolves admitted-request replay before calling it.
        revision = await current_revision(uow)
        if revision is None or any(control.get("tool") is None and
                control.get("tenant_id") in (None, principal.tenant_id)
                for control in revision.content.get("controls", ())):
            raise GuardViolation("run starts are paused by policy")
        limits = self.limits
        if self.spend_source is not None:
            spend = await self.spend_source(uow)   # Read now, in this unit, from the operator's saved row
            if spend is not None:
                limits = Limits.model_validate({**limits.model_dump(), "spend": spend})
        scope = root_scope(
            principal, self.tools, limits, now + timedelta(seconds=self.deadline_s),
            mode=mode, capability_of=self.capability_of,
        )
        return scope, revision.revision
