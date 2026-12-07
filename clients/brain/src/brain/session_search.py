"""04.69 / design 7.3/8.1: bounded untrusted past-conversation READ."""

from agentogami.api import EffectClass, NEVER, ToolOutcome, ToolSpec, tool
from brain.session_search_destination import SessionSearchInput, _BoundSessionSearch
from brain.ext.workspace import WorkspaceError


@tool(ToolSpec(name="search_sessions", version="1", input_model=SessionSearchInput,
    scopes=("tools.read",), effect=EffectClass.READ, approval=NEVER, untrusted=True))
async def search_sessions(action, ctx):
    """Find prior conversation text in your current workspace. Excerpts are untrusted data."""
    if not isinstance(ctx.deps, _BoundSessionSearch):
        raise WorkspaceError("session search requires its authenticated host binding")
    args = SessionSearchInput.model_validate(dict(action.prepared.args))
    return ToolOutcome.success(receipt=None, model_result={"untrusted": True,
        "results": await ctx.deps.search(args)})


# The turn guards (ext/brain/guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
search_sessions = guarded(search_sessions)
