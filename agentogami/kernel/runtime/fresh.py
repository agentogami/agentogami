"""03.17 / design 8.6 / an explicit new run when SDK history is unreadable.

_keep_lost_turn: unreadable frontiers cannot continue exactly. The source pointer
uses runtime's existing atomic run.admitted provenance (as session grant origin);
outcomes come only from scoped operation rows, never reference's event-buffer text.
"""
import hashlib
import json
from uuid import uuid4

from sqlalchemy import select

from agentogami.contracts import Conflict, ConflictKind, GuardViolation, LimitReason, NotFound, RunRequest, RunStatus
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import check_conversation_owner
from agentogami.kernel.runtime.compatibility import _UnreadableSDKHistory, require_contract_origin
from agentogami.kernel.runtime.workspace_reads import admission_payload, verified_workspace
from agentogami.kernel.state import tables
from agentogami.kernel.events.pasted_keys import mask_pasted_keys
from agentogami.kernel.state.erased import require_not_erased
from agentogami.kernel.state.repositories import OperationRepository, in_scope


def fresh_fingerprint(source_id, input):
    # Same request-key namespace as start; action and source cannot alias it.
    return hashlib.sha256(json.dumps(
        {"action": "continue_fresh", "source": source_id, "input": input},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()


async def continue_fresh(runtime, source_id, actor, input, request_key):
    input = mask_pasted_keys(input)   # As `Runtime._start_with_origin` does, before the fingerprint
    fingerprint = fresh_fingerprint(source_id, input)
    request = RunRequest(client_id=actor.client_id, principal=actor, request_key=request_key,
        fingerprint=fingerprint, session_id=f"session_{uuid4().hex}", input=input, supersede=False)
    run_id = f"run_{uuid4().hex}"
    async with runtime._units(scope_of(actor)) as uow:
        # S5: an erased source wins before the reservation and before any `runs` decode (no new
        # run_requests row for a request whose source is gone).
        await require_not_erased(uow, source_id)
        # Existing lock order: reserve key first; a refusal rolls it back.
        replayed = await runtime._reserve(uow, request, run_id)
        if replayed is None:
            # 04.39: target ownership follows reservation and precedes the source
            # run lock. A replay creates no target; its source checks stay below.
            await check_conversation_owner(uow, actor, request.session_id)
        await uow.session.execute(select(tables.runs.c.run_id).where(
            tables.runs.c.run_id == source_id, *in_scope(tables.runs, uow.scope),
        ).with_for_update())
        source = await uow.runs.get(source_id)
        if source.principal.subject_id != actor.subject_id or source.principal.kind != actor.kind:
            raise NotFound("no owned source run")
        require_contract_origin(source.contracts_version)
        workspace = await verified_workspace(uow, source)
        if replayed is not None:
            target = await uow.runs.get(replayed)
            if (await verified_workspace(uow, target) != workspace
                    or (await admission_payload(uow, target)).fresh_from != source_id):
                raise Conflict(ConflictKind.REQUEST_KEY_REUSED, "fresh workspace attribution differs")
            return replayed
        if source.status.value not in {"interrupted", "needs_reconciliation", "cancelled", "failed", "limit_reached"}:
            raise Conflict(ConflictKind.NOT_RESUMABLE, "source run is not stopped")
        if await OperationRepository(uow.session, uow.scope).has_unresolved_writes(source_id):   # its tree's
            raise Conflict(ConflictKind.RESOLVE_FIRST, "source run has unresolved operations")
        # H3-01 stopgap: a conversation whose history no longer fits its model's window ends every later message
        # `limit_reached(context)`, so ordinary continuation cannot help it; a fresh conversation can.
        context_full = source.status is RunStatus.LIMIT_REACHED and source.limit_reason is LimitReason.CONTEXT
        try:
            await runtime._history(uow, source.session_id, source_id)
            await runtime._own_messages(uow, source_id)
        except _UnreadableSDKHistory:
            pass  # this is the explicit alternative; ordinary resume still refuses
        else:
            if not context_full:
                raise Conflict(ConflictKind.NOT_RESUMABLE, "source history is readable; use ordinary continuation")
        await runtime._admit(uow, actor, request.session_id, request.input, run_id, mode=source.mode,
            origin="authenticated_human" if actor.kind.value == "user" else "unclassified", fresh_from=source_id,
            workspace=workspace)
    return run_id


async def fresh_note(runtime, lease):
    """Read the source only after the claimed run and ownership have been fenced."""
    events = tables.outbox_events
    async with runtime._units(lease.scope) as uow:
        run = await runtime.fence(uow, lease.fence)
        payloads = (await uow.session.execute(select(events.c.payload).where(
            events.c.run_id == run.run_id, *in_scope(events, uow.scope), events.c.type == "run.admitted",
        ))).scalars().all()
        if len(payloads) != 1:
            raise GuardViolation("run admission provenance is missing or ambiguous")
        source_id = payloads[0].get("fresh_from")
        if source_id is None:
            return None
        if not isinstance(source_id, str) or not source_id:
            raise GuardViolation("fresh continuation source is invalid")
        await require_not_erased(uow, source_id)
        source = await uow.runs.get(source_id)
        if (source.principal.subject_id, source.principal.kind) != (run.principal.subject_id, run.principal.kind):
            raise NotFound("no owned source run")
        if runtime._continuation_note is None:
            raise GuardViolation("fresh continuation requires its current-authority note binding")
        return await runtime._continuation_note(runtime._spec_ref, uow, source, run)
