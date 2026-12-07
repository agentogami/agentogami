"""The one READ tool of examples/assist_minimal (work item 01.19; design section 5 L379-401, section 12.2 L1227-1258).

Shaped like the design's client write tool (L1229-1255), with a READ effect in place of a write: same imports from
`agentogami.api`, same `@tool(ToolSpec(...))` form, same `(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome`
signature (design section 7.3 L643: a READ call is executed with its AuthorizedAction too, and "the tool receives an
`AuthorizedAction`, never raw model arguments", L1258). A READ tool needs no resource key, no lookup and no
description: those belong to writes (design L394, L397).

T02.72 (`tests/test_api_surface.py`) imports this file and runs its tool through dispatch with a fake model; T01.19
parses it and checks that each name it takes from `agentogami.api` is one the module exports.

`NEVER`: the design has the rule "never | always | when(predicate)" (L393) and imports `ALWAYS` (L1230, L1246), but
names no constant for "never", which a READ tool needs. `agentogami.api` (02.72) names it `NEVER`, the mirror of
`ALWAYS`: `ApprovalNever()` and `ApprovalAlways()` from `agentogami/contracts.py`.
"""

from agentogami.api import EffectClass, NEVER, AuthorizedAction, ToolContext, ToolOutcome, ToolSpec, tool
from pydantic import BaseModel


class WordCount(BaseModel):
    text: str


@tool(ToolSpec(
    name="text.word_count", version="1", input_model=WordCount,
    effect=EffectClass.READ, scopes=frozenset({"text.read"}),
    approval=NEVER,
))
async def word_count(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = WordCount.model_validate(action.prepared.args)     # only what was authorized
    # A READ has no resource key (design L431), so there is no destination reference to keep and the receipt is None.
    # The design shows `ToolOutcome.success(receipt=..., model_result=...)` only for a write (L1255).
    return ToolOutcome.success(receipt=None, model_result=f"{len(args.text.split())} words")
