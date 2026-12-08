"""Native unknown-effect and read probes exercised through real kernel approval and admission (03.28).

Converted in 05.74 from the legacy `@tool` probe module: a legacy tool with no `read_only` flag was adapted as an
UNKNOWN-effect tool (approval always, `tools.write`, one coarse resource). The same declaration is now native.
"""

from pydantic import BaseModel

from agentogami.api import ALWAYS, NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

calls = []
failure = None
RESOURCE = "unknown:unclassified"


class Text(BaseModel):
    text: str


@tool(ToolSpec(name="unknown_note", version="1", input_model=Text, effect=EffectClass.UNKNOWN,
               scopes=frozenset({"tools.write"}), approval=ALWAYS,
               resolve_resource=lambda args, context: RESOURCE))
async def unknown_note(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Write a note without a declared destination or effect class."""
    calls.append((action.prepared.call_key[1], action.prepared.args["text"]))
    if failure == "exception":
        raise RuntimeError("response lost after note was written")
    if failure == "error-result":
        return ToolOutcome.uncertain(model_result="response lost after note was written")
    return ToolOutcome.success(model_result="note written")


@tool(ToolSpec(name="read_peek", version="1", input_model=Text, effect=EffectClass.READ,
               scopes=frozenset({"tools.read"}), approval=NEVER))
async def read_peek(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Read a note."""
    calls.append((action.prepared.call_key[1], action.prepared.args["text"]))
    return ToolOutcome.success(model_result="note read")
