"""The reference kernel's one unclassified tool (work item 02.01; design section 13.2 L1365 (A2)).

`UNKNOWN_SPEC` is the `ToolSpec` of `unknown_effect`, a tool nobody classified (`EffectClass.UNKNOWN`): every call of it
asks for approval. It is declared twice, from this one spec:

- here, as a tool module a spec can name in `tools.modules`: `validate` imports it and refuses it under `assist`
  (`unclassified-under-assist`), the gate A2's reference case asserts (`tests/conformance/test_a2_tool_census.py`);
- in the harness (`harness._extra_tools`), with a body that tells the census it ran, handed to dispatch beside the
  composition's own tools: the reference composition is `assist`, so the tool cannot be declared in its `agent.yaml`.

Nothing in the reference composition names this module, so no run imports it. The body below never runs.
"""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

UNKNOWN = "unknown_effect"


class NoArgs(BaseModel):
    pass


UNKNOWN_SPEC = ToolSpec(
    name=UNKNOWN, version="1", input_model=NoArgs,
    effect=EffectClass.UNKNOWN, scopes=frozenset({"orders.write"}), approval=ALWAYS,
)


@tool(UNKNOWN_SPEC)
async def unknown_effect(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Does something nobody classified."""
    return ToolOutcome.success(receipt=None, model_result="done")
