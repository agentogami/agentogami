"""(docs/refactor/specs/fluid-brain.md section 6): `find_plugins`, the plugin library read on the fly, offered only in pack p14.

A read with no side effect. With no query it returns the library's listing (a name and one line each, as a skills listing); with a
name or words, the matching cards (`brain.plugin_library`). Its result is appended to the conversation like any tool result: the
designer's tool list and system prompt are fixed for the whole conversation and do not change when a plugin is found or used.
"""
from __future__ import annotations

import asyncio
import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool
from brain import plugin_library
from brain.designer_tools import _bound


class FindPluginsArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    query: Annotated[str, StringConstraints(max_length=200)] = Field(default='', description=(
        'Empty for the listing; a plugin\'s name for its card; or words, such as "database" or "shop".'))


def _shop(ctx):
    """The deployment's (key ref, secret ref) of its WooCommerce connector, from the credential cards' own binding, or None."""
    connections = getattr(ctx.deps, 'connections', None)
    shop = getattr(getattr(connections, 'destination', None), 'shop', None)
    return tuple(shop) if isinstance(shop, (tuple, list)) and len(shop) == 2 else None


@tool(ToolSpec(name='find_plugins', version='1', input_model=FindPluginsArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True))
async def find_plugins(action, ctx):
    """The platform's plugin library: every pre-built thing an agent can be given here (its modules, database kinds, the
    connectors and MCP servers this workspace staged, the tools tested here). With no query: each one's name and one line. With a
    name or words: its card, saying what it does, what the client supplies, whether it reads or writes, the exact lines that
    attach it in work/agent/ (load_agent then checks them as any part of the folder), and what try_agent does with it. Reads
    only; what none of them does, a tool you write can."""
    query = action.prepared.model_dump(mode='json')['args'].get('query') or ''
    destination = _bound(ctx).destination
    shop = _shop(ctx)
    entries = await asyncio.to_thread(destination.plugins, shop=shop, card=query.strip() or None)
    return ToolOutcome.success(model_result=json.dumps(plugin_library.find(entries, query), ensure_ascii=False))


from brain.guards import guarded  # noqa: E402  (the turn guards wrap the body of each declared brain tool)
find_plugins = guarded(find_plugins, reads_workbench=True)   # what a load staged follows the folder's files
