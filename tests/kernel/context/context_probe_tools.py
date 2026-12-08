"""A tool module for the tool-exposure tests (T02.96): three READ tools, declared in this order on purpose
(`c_tool`, `a_tool`, `b_admin`), so the tool list the SDK builds is not sorted by name. `a_tool` and
`c_tool` need the scope `probe.read`; `b_admin` needs `probe.admin`, which the tests' principal never
holds, so a root scope built for it leaves `b_admin` out. `RAN` records each body that ran, so a test
sees that a hidden tool's body never did. Compose imports the module by its import path, as it imports
a client's `tools.modules` entries."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

RAN: list[str] = []
"""The name of each tool whose body ran, in order. A test clears it first."""


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="c_tool", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def c_tool(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads c."""
    RAN.append("c_tool")
    return ToolOutcome.success(receipt=None, model_result="c done")


@tool(ToolSpec(
    name="a_tool", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.read"}), approval=NEVER,
))
async def a_tool(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads a."""
    RAN.append("a_tool")
    return ToolOutcome.success(receipt=None, model_result="a done")


@tool(ToolSpec(
    name="b_admin", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"probe.admin"}), approval=NEVER,
))
async def b_admin(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Administers b: outside the principal's scope."""
    RAN.append("b_admin")
    return ToolOutcome.success(receipt=None, model_result="b done")
