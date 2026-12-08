"""The tool module of P4 (`test_p4_time_cap_enforced_during_tool.py`): `slow.read`, a READ tool that
reads for 10 s. Compose imports it by its import path, as it imports a client's `tools.modules` entries;
`CUT` records how long each run of its body lasted before it was cancelled."""

from __future__ import annotations

import asyncio
import time

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

READS_FOR_S = 10.0

CUT: list[float] = []
"""How long each run of the body lasted when it was cancelled, in seconds. A test clears it first."""


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="slow.read", version="1", input_model=NoArgs,
    effect=EffectClass.READ, scopes=frozenset({"slow.read"}), approval=NEVER,
))
async def slow_read(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Reads for ten seconds."""
    began = time.perf_counter()
    try:
        await asyncio.sleep(READS_FOR_S)
    except asyncio.CancelledError:
        CUT.append(time.perf_counter() - began)
        raise
    return ToolOutcome.success(receipt=None, model_result=f"read for {READS_FOR_S} s")
