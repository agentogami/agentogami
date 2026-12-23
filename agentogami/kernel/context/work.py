"""05.31 / C3-C5: a terminal recommendation is data, never authorization."""
from collections.abc import Sequence
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from agentogami.contracts import RunDeps, ToolSpec
from agentogami.kernel.policy.scoping import root_scope


class WorkRecommendation(BaseModel):
    """Name the offered Work capability needed for the user's original request.

    This ends the Chat turn. Only the person's explicit action may start Work.
    Judge the required capability, never the length of the user's message.
    """
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    required_capability: Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


def work_candidates(deps: object, tools: Sequence[tuple[ToolSpec, str]]) -> tuple[str, ...]:
    """Configured, principal-scoped tools that Work adds at the Chat boundary.

    Neither a child nor a run already holding the tool can recommend it. This
    projection cannot change the current scope or the next run's host policy.
    """
    if not isinstance(deps, RunDeps) or deps.identity.parent_run_id is not None or deps.scope.depth:
        return ()
    specs = tuple(tool for tool, _ in tools)
    capabilities = {tool.name: capability for tool, capability in tools}
    work = root_scope(deps.identity.principal, specs, deps.scope.limits, deps.scope.deadline,
                      mode="work", capability_of=capabilities)
    chat = root_scope(deps.identity.principal, specs, deps.scope.limits, deps.scope.deadline,
                      mode="chat", capability_of=capabilities)
    if deps.scope.allowed_tools & (work.allowed_tools - chat.allowed_tools):
        return ()   # It holds a tool Chat never gives, so it is a Work run already (one the host narrowed): nothing to recommend
    missing = work.allowed_tools - chat.allowed_tools - deps.scope.allowed_tools
    return tuple(sorted({capabilities[name] for name in missing}))
