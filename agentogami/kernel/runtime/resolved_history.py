"""A resolved write's stored result is its resolution (design 8.6, history repair "only from stored outcomes").

A write whose outcome was unknown in the running process (its body raised, its lookup could not tell) stored the model's result
"Tool outcome unavailable" before the run stopped `needs_reconciliation`. Once a person (hosts/unknown_routes) or the operator
(`agentogami reconcile`) recorded what happened, that placeholder is no longer the stored outcome: the operation's resolution is.
The history a run goes on from (its own messages on resume, and the session's earlier runs) shows each resolved call's result as
the resolution sentence, the same words dispatch's replay gives a call whose result was never stored (`_replay`, pinned equal by
tests/kernel/runtime/test_resolved_history.py). Nothing stored changes, no result is invented, and the person's evidence (their
note) is never shown: only who recorded it and what.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart
from sqlalchemy import select

from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope


def resolution_sentence(resolution: str, evidence) -> str:
    """What the model reads of a resolved write (dispatch `_replay` says the same)."""
    said = resolution.replace("_", " ")
    who = "The person" if isinstance(evidence, Mapping) and evidence.get("source") == "person" else "An operator"
    return f"{who} recorded this action as {said}; do not repeat it without asking."


async def told_resolutions(uow, messages: Sequence[ModelMessage], run_ids: Sequence[str]) -> list[ModelMessage]:
    """`messages` (message i stored by run `run_ids[i]`) with each tool result of a resolved write shown as its resolution."""
    calls = {(run_id, part.tool_call_id) for message, run_id in zip(messages, run_ids) if isinstance(message, ModelRequest)
             for part in message.parts if isinstance(part, ToolReturnPart)}
    if not calls:
        return list(messages)
    ops = tables.operations
    rows = (await uow.session.execute(select(ops.c.run_id, ops.c.tool_call_id, ops.c.resolution, ops.c.evidence).where(
        ops.c.run_id.in_(sorted({run_id for run_id, _ in calls})), ops.c.status == "resolved",
        ops.c.resolution.is_not(None), *in_scope(ops, uow.scope)))).all()
    told = {(row.run_id, row.tool_call_id): resolution_sentence(row.resolution, row.evidence) for row in rows
            if (row.run_id, row.tool_call_id) in calls}
    if not told:
        return list(messages)
    shown = []
    for message, run_id in zip(messages, run_ids):
        if isinstance(message, ModelRequest) and any(
                isinstance(part, ToolReturnPart) and (run_id, part.tool_call_id) in told for part in message.parts):
            message = replace(message, parts=[
                replace(part, content=told[(run_id, part.tool_call_id)])
                if isinstance(part, ToolReturnPart) and (run_id, part.tool_call_id) in told else part
                for part in message.parts])
        shown.append(message)
    return shown
