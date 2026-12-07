"""03.17 / design 8.6: current-authority status note, with no result synthesis.

Reuse dispatch replay's current_requester/current_revision/evaluate gates. Unlike
replay, this path must not decode the old SDK frontier: only committed operation
identity and final status are disclosed, never args, receipts or omitted bytes.
"""
from sqlalchemy import select

from agentogami.contracts import Allow, Ask, LimitReason, Operation, PolicySpec, PreparedAction, RunIdentity, RunStatus
from agentogami.kernel.dispatch.prepare import action_digest, op_id_for
from agentogami.kernel.policy import evaluate
from agentogami.kernel.policy.authority import PolicyRefusal
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope


# DECISION-NEEDED: should a fresh continuation also carry a summary of the old conversation, made by the governed summarizer
# (the compaction role, ten fixed headings, 2,000 to 10,000 tokens), labelled as history and data? — see
# docs/use-cases/CLAUDE-CODE-STUDY.md §3.3 ("Only a fresh conversation"; WS-B, top-ten item 2). Not built, because it changes an
# invariant: design §8.6 and 03.17 give a fresh continuation "a system note listing the completed operations", and this note
# discloses only committed operation identity and final status under CURRENT authority (a call the actor may no longer see is
# withheld below), never args, results or omitted bytes; a model-written summary of the old history would carry exactly those,
# under the authority the actor had then. Building it also needs: (1) a summarizer call outside this read unit of work (a model
# call must not hold the fenced transaction), so a new runtime -> compose port before the run's first checkpoint, recorded,
# admitted and budgeted on the fresh run like every gateway call; (2) where the summary lives so it is shown once and survives the
# turn (persisted in the fresh run's first request, as this note is, or a projection row); (3) what to do when the history is
# unreadable (no summary can be made: this note alone) or still too large (reuse the source session's latest compaction summary,
# `history_projections`, plus the uncovered tail?). Until decided, a fresh p12 designer conversation gets the host's Resume block
# (agentogami/hosts/brain_resume.py): the client's own last messages, the draft outline and the record stamp, from records.
async def continuation_note(composer, spec_ref, uow, source, target):
    assembled = await composer.assemble(spec_ref)
    kernel = composer._entry(assembled.engine).kernel
    actor = target.principal
    ops = tables.operations
    rows = (await uow.session.execute(select(ops).where(
        ops.c.run_id == source.run_id, *in_scope(ops, uow.scope),
        ops.c.status.in_(("succeeded", "failed", "resolved")),
    ).order_by(ops.c.op_id))).mappings().all()
    # H3-01: a conversation that reached its model's context limit continues fresh too (runtime/fresh.py).
    why = ("The earlier conversation reached the model's context limit and is not shown here."
           if source.status is RunStatus.LIMIT_REACHED and source.limit_reason is LimitReason.CONTEXT
           else "Earlier SDK history could not be read.")
    note = ["Fresh continuation. " + why + " "
            "The following are stored final operation statuses, not reconstructed tool results."]
    withheld = False
    revision = await current_revision(uow)
    segments = await uow.segments.list_for_run(source.run_id)
    for row in rows:
        operation = Operation.model_validate(dict(row))
        tool = kernel.registry.resolve(operation.tool)
        if (tool is None or tool.version != operation.tool_version or tool.effect is not operation.effect
                or tool.name not in target.scope.allowed_tools or not tool.scopes <= actor.scopes
                or revision is None or not segments):
            withheld = True
            continue
        try:
            current = await current_requester(composer._authority, actor, tool)
        except PolicyRefusal:
            withheld = True
            continue
        stored = operation.model_dump(mode="json")
        prepared = PreparedAction(call_key=(operation.run_id, operation.tool_call_id), **{
            name: stored[name] for name in PreparedAction.model_fields if name != "call_key"})
        if (operation.op_id != op_id_for(prepared.call_key) or operation.digest != action_digest(
                source.principal, tool=tool.name, version=tool.version, args=stored["args"],
                resource=operation.resource_key, preconditions=stored["preconditions"])):
            withheld = True
            continue
        identity = RunIdentity(principal=current.principal, acting_as=None, session_id=source.session_id,
            run_id=source.run_id, segment_id=segments[-1].segment_id, root_run_id=source.root_run_id,
            parent_run_id=source.parent_run_id, policy_revision=revision.revision, generation=source.generation)
        decision = evaluate(identity, prepared, scope=source.scope, tool=tool,
                            policy=PolicySpec.model_validate(revision.content))
        if not isinstance(decision, (Allow, Ask)):
            withheld = True
            continue
        status = operation.status.value
        if operation.resolution is not None:
            status += f" ({operation.resolution.value})"
        note.append(f"{operation.op_id}: {operation.tool}: {status}.")
    if withheld:
        note.append("Some operation details were withheld by current authorization.")
    if len(note) == 1:
        note.append("No completed operation details are available.")
    return "\n".join(note)
