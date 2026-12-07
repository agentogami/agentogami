"""The brain's four research tools as native declarations (05.74): search, read, compare and what-is-built.

The bodies are `brain.ext.research.research_handlers` (plain functions over a `ResearchStore`); this module only declares them.
It is separate from `ext/research.py` because that module is read by hosts (`hosts/buildspec_destination.py` and others) that must not
reach `agentogami.api`, which only product code imports (`.importlinter`, contract `api-is-the-top`)."""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Mapping

from pydantic import BaseModel, ConfigDict

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool
from brain.ext import research_limits
from brain.ext.research import ResearchStore, research_handlers

__all__ = ["make_research_tools"]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _NoArgs(_Args):
    pass


class _SearchArgs(_Args):
    query: str
    kind: str = ""
    topic: str = ""
    harness: str = ""
    limit: int = research_limits.RESEARCH_SEARCH_LIMIT
    include_history: bool = False
    page: int = 1


class _ReadArgs(_Args):
    ref: str
    page: int = 1


class _CompareArgs(_Args):
    topic: str
    harnesses: str = ""
    page: int = 1


def make_research_tools(store: ResearchStore, *,
                        this_build: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None) -> list:
    """The four research tools as native declarations (05.74): a READ, never asked, that needs the `tools.read` scope. The
    bodies (`research_handlers`) are plain functions returning (text, is_error); each is run in a thread, as a sync body
    always was, and its text is the model's result."""
    handlers = research_handlers(store, this_build=this_build)
    research_search, research_read = handlers["research_search"], handlers["research_read"]
    research_compare, research_what_is_built = handlers["research_compare"], handlers["research_what_is_built"]

    def native(name, function, model, description=None):
        async def run(action, ctx):
            out = await asyncio.to_thread(function, **dict(action.prepared.args))
            return ToolOutcome.no_effect_failure(model_result=out.output) if out.is_error else ToolOutcome.success(model_result=out.output)
        run.__doc__ = description or function.__doc__
        return tool(ToolSpec(name=name, version="1", input_model=model, scopes=("tools.read",), effect=EffectClass.READ,
                             approval=NEVER))(run)

    built_description = (
        "Read this engine's current kernel availability separately from legacy implementation. "
        "Usable, planned and unavailable optional parts come from the compiler, catalog and check_spec; "
        "only a complete accepted composition may be used. Also reports the research snapshot and limitations."
        if callable(this_build) else None)
    return [native("research_search", research_search, _SearchArgs), native("research_read", research_read, _ReadArgs),
            native("research_compare", research_compare, _CompareArgs),
            native("research_what_is_built", research_what_is_built, _NoArgs, built_description)]
