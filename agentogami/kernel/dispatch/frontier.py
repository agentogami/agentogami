"""03.06 check 2: exact persisted model call, never caller-supplied history (G13)."""
from __future__ import annotations

from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelResponse
from sqlalchemy import select

from agentogami.contracts import GuardViolation, PreparedAction, Principal, ToolSpec
from agentogami.kernel.dispatch.prepare import _DeclaredArguments, action_digest, canonical_args, canonical_json, op_id_for
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import in_scope


async def check_frontier(uow: SqlUnitOfWork, principal: Principal, prepared: PreparedAction, tool: ToolSpec) -> None:
    from agentogami.kernel.dispatch.code_bridge import child_frontier
    if await child_frontier(uow, principal, prepared, tool) is not None:
        return
    messages, calls = tables.messages, tables.message_tool_calls
    run_id, call_id = prepared.call_key
    row = (await uow.session.execute(select(messages).where(
        messages.c.run_id == run_id, messages.c.payload["kind"].astext == "response",
        *in_scope(messages, uow.scope),
    ).order_by(messages.c.idx.desc()).limit(1))).mappings().first()
    indexed = (await uow.session.execute(select(calls).where(
        calls.c.run_id == run_id, calls.c.tool_call_id == call_id, *in_scope(calls, uow.scope),
    ))).mappings().first()
    try:
        if row is None or indexed is None or indexed["message_idx"] != row["idx"] or indexed["tool_name"] != tool.name:
            raise ValueError
        [message] = ModelMessagesTypeAdapter.validate_python([row["payload"]])
        if not isinstance(message, ModelResponse):
            raise ValueError
        matching = [call for call in message.tool_calls if call.tool_call_id == call_id]
        if len(matching) != 1 or matching[0].tool_name != tool.name:
            raise ValueError
        # 03.05 Composer.approval_binding's declared reconstruction: preserve native
        # flat arguments and real SDK typed/default/alias/computed-field arguments.
        declared = _DeclaredArguments.for_model(tool.input_model)
        raw = matching[0].args_as_dict()
        stored = prepared.model_dump(mode="json")
        if canonical_json(canonical_args(raw)) != canonical_json(stored["args"]):
            typed = declared.actual.validate_python(raw, by_alias=True, by_name=True)
            raw = {name: getattr(typed, name) for name in type(typed).model_fields}
            raw.update(typed.model_extra or {})
        if canonical_json(canonical_args(raw)) != canonical_json(stored["args"]):
            raise ValueError
        declared.validate(raw, stored["args"])
        if (prepared.op_id != op_id_for(prepared.call_key) or prepared.tool != tool.name
                or prepared.tool_version != tool.version or prepared.effect != tool.effect
                or prepared.digest != action_digest(principal, tool=tool.name, version=tool.version,
                    args=stored["args"], resource=prepared.resource_key, preconditions=stored["preconditions"])):
            raise ValueError
    except Exception:
        raise GuardViolation("admission call is not the exact stored frontier tool and arguments") from None
