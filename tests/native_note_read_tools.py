"""Native READ forms of the brain's conversation-note tools `record_needs`, `write_adr` and `update_briefing` (05.74).

Compaction, approved-READ history and the "earlier kernel READ records" reload tests need a scripted model to put accepted
notes into the conversation history, which the brain's volatile layer (`brain_turn_context`, via `records.brain_state`) folds
back out of canonical call/result pairs. The legacy `@tool` forms retired with the 02.72 adapter; these declare the same tools
natively (READ, `tools.read`, approval never) with the same accepted-result bodies, so the history shapes are unchanged.

One difference from the legacy form, by design: a native tool cannot acknowledge its result inside its own call batch
(`dispatch/native.py` freezes `_agentogami_history_authority` to `(True, False)`), so two note calls in ONE response each fold
the history before that response, and the later one's acknowledgement is not replayed by `brain_state`. Tests that need
distinct refs make one note call per response.
"""
from pydantic import BaseModel

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool
from brain.records import RecordRefused, _json, _transition, brain_state


class Statements(BaseModel):
    statements: str


class Briefing(BaseModel):
    body: str


class Adr(BaseModel):
    title: str
    ladder_path: str
    decision: str
    alternatives_rejected: str
    traces_to: str = ""
    left_out: str = ""


def _note_tool(name: str, model: type[BaseModel], doc: str):
    @tool(ToolSpec(name=name, version="1", input_model=model, effect=EffectClass.READ,
                   scopes=frozenset({"tools.read"}), approval=NEVER))
    async def note(action, ctx):
        try:
            _, accepted = _transition(brain_state(ctx._messages), name, dict(action.prepared.args))
        except RecordRefused as error:
            return ToolOutcome.no_effect_failure(model_result=str(error))
        return ToolOutcome.success(model_result=_json(accepted))

    note.fn.__doc__ = doc
    note.fn._agentogami_platform_history_consumer = True
    return note


record_needs = _note_tool("record_needs", Statements, "Record the client's own words, one statement per line.")
write_adr = _note_tool("write_adr", Adr, "Record the ADR before presenting a design.")
update_briefing = _note_tool("update_briefing", Briefing, "Replace the conversation briefing in full.")
