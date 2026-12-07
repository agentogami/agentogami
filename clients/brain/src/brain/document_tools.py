"""Governed brain document declarations (05.17; design 7.3, 8.3-8.4; D134).

The packaged Work brain and explicit standalone compositions require the trusted
host note binding. Evaluation and execution retain their designated producers.
"""
from __future__ import annotations

import asyncio
from functools import partial

from agentogami.api import EffectClass, NEVER, ToolOutcome, ToolSpec, tool
from brain.guards import guarded
from brain.note_destination import BrainNoteDestination, _BoundNotes, _MODELS
from brain.knowledge_map import WRITING_RULES as MAP_WRITING_RULES
from brain.lessons import WRITING_RULES, _WRITE_CHECK
from brain.tool_text import describe
from brain.proposal import PROPOSAL_REPLAY_WINDOW_S, NativeToolLostResponseFixture, _lost_response_setup
from brain.ext.workspace import WorkspaceError

def _destination(ctx):
    bound = _bound(ctx)
    return bound.destination


def _bound(ctx):
    from brain.bound_services import _BoundBrain
    bound = ctx.deps.documents if isinstance(ctx.deps, _BoundBrain) else ctx.deps
    if not isinstance(bound, _BoundNotes):
        raise WorkspaceError("brain notes require a verified current Work run")
    return bound


def _resource(name, ctx):
    bound = _bound(ctx)
    if bound.check is not None:
        bound.check()
    return bound.destination.resource(name)


def _once_adr(action):
    """The ADR write that replaces one thing: adding is one a turn, changing or removing an entry is one per entry (G3)."""
    args = action.prepared.args
    what = args.get("action", "add")
    return "write_adr:add" if what == "add" else f"write_adr:{what}:{args.get('id', '')}"


# The notes that replace one thing finish after one applied write a turn. The needs and decisions are lists of
# separate entries, so they are not here.
_ONCE = {"update_lessons": lambda action: "update_lessons", "update_briefing": lambda action: "update_briefing",
         "update_knowledge_map": lambda action: "update_knowledge_map", "write_adr": _once_adr,
         # RF-22: "Now and next" is replaced whole, once a turn; Why entries are a list, like the decisions.
         "update_project": lambda action: ("update_project:now" if action.prepared.args.get("section") == "now" and not _p13()
                                           else None)}


def _p13() -> bool:
    """At prompt p13 a second update_project of the plan in one turn replaces the first (last write wins), never "already
    applied this turn"; read at call time."""
    from brain import tool_text
    return tool_text.at_p13()


async def _workspace_rules(bound, action):
    """WS-C (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3, rules 5 and 10), before any intent: the first change after a reset
    names the record stamp it read (`bound.catch_up`, the host's check, hosts/brain_resume.py), a tried line's evidence is the
    host's own lookup in this workspace's records (`bound.evidence`), never the argument as sent, and no text holds a secret by
    the host's stronger check (`bound.holds_secret`). Returns the refusal (a known no-effect outcome), or the verified evidence
    (kind, id), or None. All three are bound at prompt p12 only (hosts/brain_notes.py)."""
    from brain.project_record import ProjectRefused
    args = action.prepared.args
    text = str(args.get("text") or "")
    if bound.holds_secret is not None and text and bound.holds_secret(text):
        # rule 8, before anything else: the host's stronger credential check (the repo's secret shapes, beyond the client
        # surface's seven patterns that apply_update runs)
        return ToolOutcome.no_effect_failure(model_result="text looks like it holds a credential. Never write a key, token or "
                                                          "password into the project record. Nothing was written.")
    # Review WS-C I1: a resend of an operation the destination already holds an intent or a receipt for (a lost response, a
    # write whose file landed before its receipt) passed this check at its first attempt; checking it again against a record its
    # own first attempt moved would turn a write that landed into a refusal (guards.py: never) and leave its intent pending
    if bound.catch_up is not None and not await asyncio.to_thread(bound.destination.has_record, action):
        refusal = await bound.catch_up(str(args.get("stamp") or ""))
        if refusal is not None:
            return ToolOutcome.no_effect_failure(model_result=refusal)
    raw = str(args.get("evidence") or "").strip()
    if not raw or args.get("section") != "tried":
        return None     # apply_update refuses evidence on any other section
    if bound.evidence is None:
        return ToolOutcome.no_effect_failure(model_result="This conversation cannot check evidence, so the tried line was not "
                                                          "written. Send it without evidence. Nothing was written.")
    try:
        return await bound.evidence(raw)
    except ProjectRefused as refused:
        if _p13():
            return None   # The line is stored without evidence, and its result says so (project_record.apply_update)
        return ToolOutcome.no_effect_failure(model_result=str(refused))


def _binding(name, description, model=None):
    @tool(ToolSpec(name=name, version="1", input_model=model or _MODELS[name],
        scopes=("workspace.notes",), effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER,
        resolve_resource=lambda args, ctx: _resource(name, ctx),
        resolve_preconditions=lambda args, ctx: _destination(ctx).preconditions(name),
        idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S))
    async def execute(action, ctx):
        destination = _destination(ctx)
        bound = _bound(ctx)
        if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
            raise WorkspaceError("brain note run binding changed")
        # update_project is loaded to the model on every request too, so it needs the same current host authority check
        # (review RF-22 finding 6); it takes the ordinary governed write path with that check.
        if name in ("update_lessons", "update_knowledge_map", "update_project") and bound.check is None:
            raise WorkspaceError("workspace notes loaded as untrusted text require current host authority")
        evidence = None
        if name == "update_project":
            checked = await _workspace_rules(bound, action)
            if isinstance(checked, ToolOutcome):
                return checked
            evidence = checked
        if name in ("update_lessons", "update_knowledge_map"):
            def publish():
                token = _WRITE_CHECK.set(partial(bound.check, action))
                try:
                    return destination.execute(action)
                finally:
                    _WRITE_CHECK.reset(token)
            return await asyncio.to_thread(publish)
        return await asyncio.to_thread(partial(destination.execute, action,
            check=None if bound.check is None else partial(bound.check, action), **({"evidence": evidence} if evidence else {})))
    execute.fn.__doc__ = description
    # Several note writes in one assistant message share decision-log.md and the typed-record journal: run them in order.
    execute.fn._agentogami_ordered_writer = True
    def setup():
        return _lost_response_setup(note=name)
    binding = execute.model_copy(update={"fixtures": (NativeToolLostResponseFixture(execute.spec, execute.fn, setup),)})
    return guarded(binding, once=_ONCE.get(name), unchanged=lambda action, ctx: _destination(ctx).unchanged(action),
                   replay=lambda action, ctx: _destination(ctx).has_record(action))


record_needs = describe(_binding("record_needs", "Record needs as short bullets (about 15 words, grouped by assistant or topic, no duplicates) with stable S ids; S1 is the purpose: what the agent is for and who it serves. action replace (id + the new text) or remove (id) edits an entry in place; the old text does not stay, optional was is a few words."))
design_decision = (_binding("design_decision", "Add one real design choice: a short line, a why of one clause, kind (you-said, designer-added or auto) and traces_to (current client S ids for you-said). Never restate a need. action replace (id + the new fields) or remove (id) edits it in place."))
write_adr = (_binding("write_adr", "Add one short ADR for a big structural choice: title, decision in a few lines, optional one-line ladder_path and alternatives_rejected. left_out lists '<card>: <S IDs> - why' or '<card>: none - why'; this never confirms the design. action replace (id + the new fields) or remove (id) edits it in place."))
update_briefing = (_binding("update_briefing", "Replace the complete progress briefing. text is bounded to 2,000 characters; an empty string clears it."))

update_lessons = describe(_binding("update_lessons", WRITING_RULES))
update_knowledge_map = describe(_binding("update_knowledge_map", MAP_WRITING_RULES))
# RF-22 (review finding B8): the designer's part of the project record, PROJECT.md. It supersedes design_decision, write_adr
# and update_briefing, which stay offered for earlier conversations, stored content and the p10 rollback prompt.
update_project = describe(_binding("update_project", (
    "Optional: write your part of the project record (PROJECT.md), which you, a later session or a person reads to continue; "
    "its facts part is the platform's, derived from engine records. section now replaces the plan whole (done, next, open; at most "
    "1,200 characters; empty clears). section why adds one decision with its reason (at most 300 characters, 20 entries: merge "
    "or remove one when full): kind you-said with traces_to the client's S ids, or designer-added for your choice or an "
    "assumption. action replace or remove edits an entry by its id. Use it at the end of a turn that changed the design or "
    "the plan; skip it otherwise.")))
