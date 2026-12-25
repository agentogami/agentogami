"""Durable child admission (04.60; design 10.4, I4/I7/I9/I10).

The trusted dispatch binding calls this after its admission commits. Reserve the
logical call before taking the parent fence: run_requests precedes runs in the
lock order. Child, request binding and event share this separate transaction.
No root allowance is opened and no uncertain transaction is retried here.
"""
from __future__ import annotations

import hashlib
import json
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select, text

from agentogami import contracts
from agentogami.contracts import (
    TERMINAL_RUN_STATUSES,
    AuthorityWidening, Cancelled, EventDraft, EventType, GuardViolation, LimitReached, LimitReason,
    LookupFound, LookupIndeterminate, NotFound, PreparedAction, RunFence,
    RunRequest, RunScope, RunStatus, Scope, SpecRef, SpecRejected,
)
from agentogami.kernel.policy import scope_of
from agentogami.kernel.budget.children import allocate_child
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import OperationRepository, run_from_row
from agentogami.kernel.state.advisory import advisory_key
from agentogami.kernel.state.request_keys import request_key_digest

_child_join = ContextVar("private_child_join", default=None)


@contextmanager
def child_execution(join):
    """Private host port inherited by this execution's admitted tool task only."""
    token = _child_join.set(join)
    try:
        yield
    finally:
        _child_join.reset(token)


async def child_outcome(uow, child):
    if child.status not in TERMINAL_RUN_STATUSES:
        return None
    unresolved = await OperationRepository(uow.session, uow.scope).unresolved_writes(child.run_id)
    return {"child_run_id": child.run_id, "status": child.status.value, "output": child.result,
        "partial": None if child.status is RunStatus.COMPLETED else child.result,
        "limit_reason": None if child.limit_reason is None else child.limit_reason.value,
        "unresolved_operations": list(unresolved)}


async def owned_descendant(uow, parent, child_id):
    child = current = await uow.runs.get(child_id)
    seen = set()
    while current.parent_run_id != parent.run_id:
        if current.parent_run_id is None or current.run_id in seen:
            raise GuardViolation("child waiter does not own this descendant")
        seen.add(current.run_id)
        current = await uow.runs.get(current.parent_run_id)
    if child.principal != parent.principal or child.root_run_id != parent.root_run_id:
        raise GuardViolation("child waiter differs from its descendant")
    return child


def _parent_time(runtime, parent):
    """The same current parent time brake as admission, including direct joins."""
    now = runtime.clock()
    if now >= parent.deadline:
        raise LimitReached(LimitReason.DEADLINE)
    active = parent.active_time_s + (0 if parent.active_since is None
        else (now - parent.active_since).total_seconds())
    if active >= parent.scope.limits.active_time_s:
        raise LimitReached(LimitReason.ACTIVE_TIME)
    return now


async def wait_child(runtime, deps, child_id):
    """Wait on durable state outside transactions; a host may lend its own slot.

    The identity and fence are checked at every observation. Lease loss, parent
    cancellation and deadline expiry stop the waiter; they never restart a child.
    """
    identity = deps.identity
    async def poll():
        async with runtime._units(scope_of(identity.principal)) as uow:
            parent = await runtime.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            if parent.principal != identity.principal or parent.root_run_id != identity.root_run_id:
                raise GuardViolation("child waiter differs from its parent")
            if parent.cancel_requested or deps.stop.is_set():
                raise Cancelled()
            _parent_time(runtime, parent)
            child = await owned_descendant(uow, parent, child_id)
            return await child_outcome(uow, child)
    join = _child_join.get()
    if join is not None:
        return await join(deps, child_id, poll)
    while True:
        result = await poll()
        if result is not None:
            return result
        await asyncio.sleep(.05)


async def claim_child(runtime, worker_id, deps, child_id):
    """Target only the joined child, with ordinary claim eligibility and CAS."""
    identity = deps.identity
    async with runtime._units(scope_of(identity.principal)) as uow:
        await lock_tree(uow, identity.root_run_id)
        parent = await runtime.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if parent.cancel_requested or deps.stop.is_set():
            raise Cancelled()
        if parent.principal != identity.principal or parent.root_run_id != identity.root_run_id:
            raise GuardViolation("child claimer differs from its parent")
        now = _parent_time(runtime, parent)
        await owned_descendant(uow, parent, child_id)
        candidates = await runtime._claimable(uow, 1, run_id=child_id)
        if not candidates:
            return None
        lease = await runtime._claim_one(uow, candidates[0], worker_id, now, now + runtime._lease)
    if lease is not None:
        runtime._deltas.begin(lease.run_id, (lease.generation, lease.segment_id))
    return lease


async def lock_tree(uow, root_id):
    """Serialize tree membership before request/run/policy/budget row locks.

    This lock lasts only this short UOW, never a child join or another UOW.
    """
    key = advisory_key(json.dumps(["runtime-child-tree:v1", uow.scope.client_id,
        uow.scope.tenant_id, root_id], separators=(",", ":"), ensure_ascii=False))
    await uow.session.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": key})


async def release_children(runtime, scope, *, root_id=None):
    """Rediscover terminal allocations, then close deepest first, one UOW each.

    Terminal commit and closure deliberately are separate. A crash between them
    leaves the receipt discoverable; unknown operations and actual-attempt holds
    are checked by the budget's sole writer and never cleared by this sweep.
    """
    runs, receipts = tables.runs, tables.reservations
    async with runtime._units(scope) as uow:
        query = select(runs.c.run_id, runs.c.client_id, runs.c.tenant_id, runs.c.scope).join(
            receipts, (receipts.c.attempt_id == "child-allocation:" + runs.c.run_id)
            & (receipts.c.run_id == runs.c.parent_run_id)
            & (receipts.c.client_id == runs.c.client_id)
            & (receipts.c.tenant_id == runs.c.tenant_id)
        ).where(runs.c.client_id == scope.client_id, runs.c.parent_run_id.is_not(None),   # as the join says, for the index of children
            receipts.c.purpose == "child",
            receipts.c.status != "settled", runs.c.status.in_(
                ("completed", "failed", "cancelled", "limit_reached")))
        if scope.tenant_id is not None:
            query = query.where(runs.c.tenant_id == scope.tenant_id)
        if root_id is not None:
            query = query.where(runs.c.root_run_id == root_id)
        rows = (await uow.session.execute(query)).all()
    closed = []
    for row in sorted(rows, key=lambda item: (-item.scope["depth"], item.run_id)):
        async with runtime._units(Scope(client_id=row.client_id, tenant_id=row.tenant_id)) as uow:
            if await runtime._budget.release_child(uow, row.run_id):
                closed.append(row.run_id)
    return tuple(closed)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def child_request_key(call_key):
    """Domain separated from user starts and independent of worker generation."""
    return "child:v1:" + _digest(list(call_key))


def _fingerprint(principal, parent_id, root_id, session_id, prepared, ref, input, scope):
    return _digest({"parent": parent_id, "root": root_id, "session": session_id,
        "principal": principal.model_dump(mode="json"), "action": prepared.model_dump(mode="json"),
        "spec": ref.model_dump(mode="json"), "input": input, "scope": scope.model_dump(mode="json")})



# record_tool_started (213-266), with changes: the existing request reservation
# precedes the parent lock; child and event commit atomically with that binding.
async def start_child(runtime, deps, action, spec_ref, input, scope):
    if runtime._child_authorize is None or runtime._run_spec_resolver is None:
        raise GuardViolation("delegation is disabled")
    identity = deps.identity
    ref = SpecRef.model_validate(spec_ref.model_dump(mode="python"))
    scope = RunScope.model_validate(scope.model_dump(mode="python"))
    if (action.prepared.call_key[0] != identity.run_id or action.generation != identity.generation
            or ref.client_id != identity.principal.client_id):
        raise GuardViolation("child admission identity differs from its parent call")
    if not _matches_child_args(action.prepared.tool, action.prepared.model_dump(mode="json")["args"], ref, input,
                               action.prepared.resource_key):
        raise GuardViolation("child arguments differ from the authorized call")
    # Complete immutable source binding; generated IDs, generation and segment do
    # not change a logical call after recovery. The action digest binds principal.
    fingerprint = _fingerprint(identity.principal, identity.run_id, identity.root_run_id,
        identity.session_id, action.prepared, ref, input, scope)
    child_id = "run_" + uuid4().hex
    # The random child ID also pins its fresh session, so replay can verify the
    # generated session without another persisted identity or mutable pointer.
    session_id = "child_" + child_id
    request = RunRequest(client_id=identity.principal.client_id, principal=identity.principal,
        request_key=child_request_key(action.prepared.call_key), fingerprint=fingerprint,
        session_id=session_id, input=input, supersede=False)
    async with runtime._units(scope_of(identity.principal)) as uow:
        await lock_tree(uow, identity.root_run_id)
        replayed = await runtime._reserve(uow, request, child_id)
        parent = await runtime.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if (parent.principal != identity.principal or parent.session_id != identity.session_id
                or parent.root_run_id != identity.root_run_id or parent.parent_run_id != identity.parent_run_id
                or parent.policy_revision != identity.policy_revision or identity.acting_as is not None
                or parent.scope != deps.scope):
            raise GuardViolation("child caller differs from the stored parent")
        parent.scope.narrow(tools=scope.allowed_tools, limits=scope.limits,
            depth=scope.depth, deadline=scope.deadline)
        if scope.depth != parent.scope.depth + 1 or scope.deadline > parent.deadline:
            raise GuardViolation("child scope must narrow its parent and advance one level")
        resolved = await runtime._run_spec_resolver(uow, ref.client_id, ref.spec_hash)
        if resolved != ref:
            raise GuardViolation("child spec differs from the validated snapshot")
        admission = await runtime._child_authorize(uow, parent, deps, action, ref)
        if admission is None or admission.scope != scope:
            raise GuardViolation("child scope differs from its pinned configuration")
        # Recheck after awaited snapshot/authority reads. The parent lock excludes
        # cancellation/recovery; time and the process stop can still advance.
        await runtime.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if parent.cancel_requested:
            raise Cancelled()
        if runtime.clock() >= min(parent.deadline, scope.deadline):
            raise LimitReached(LimitReason.DEADLINE)
        active = parent.active_time_s + (0 if parent.active_since is None
            else (runtime.clock() - parent.active_since).total_seconds())
        if active >= parent.scope.limits.active_time_s:
            raise LimitReached(LimitReason.ACTIVE_TIME)
        if parent.stop_reason is not None or deps.stop.is_set():
            raise LimitReached(parent.stop_reason or deps.stop.reason())
        from agentogami.kernel.policy.workspace_publication import read_origin, stage_locked_run
        origin = await read_origin(uow, parent.run_id)  # parent FOR UPDATE is retained
        if replayed is not None:
            child = await uow.runs.get(replayed)
            if (child.parent_run_id != parent.run_id or child.root_run_id != parent.root_run_id
                    or child.principal != parent.principal or child.scope != scope
                    or child.spec_hash != ref.spec_hash or child.input != input
                    or child.session_id != "child_" + child.run_id or child.mode != parent.mode
                    or child.policy_revision != parent.policy_revision):
                raise GuardViolation("stored child differs from its immutable admission binding")
            if await read_origin(uow, replayed) != origin:
                raise GuardViolation('stored child workspace origin differs from its parent')
            return replayed
        row = (await uow.session.execute(insert(tables.runs).values(
            client_id=parent.client_id, tenant_id=parent.tenant_id, run_id=child_id,
            session_id=session_id, root_run_id=parent.root_run_id, parent_run_id=parent.run_id,
            status=RunStatus.ADMITTED.value, limit_reason=None, stop_reason=None,
            spec_hash=ref.spec_hash, core_release=runtime._core_release,
            contracts_version=contracts.CONTRACTS_VERSION,
            workspace_id=None if origin is None else origin.workspace_id,
            workspace_owner_subject_id=None if origin is None else origin.subject_id,
            principal=parent.principal.model_dump(mode="json"), scope=scope.model_dump(mode="json"),
            deadline=scope.deadline, policy_revision=parent.policy_revision, input=input, mode=parent.mode,
            result=None, active_time_s=0.0, active_since=None, cancel_requested=False,
            generation=0, lease_owner=None, lease_expires_at=None, revision=0,
            resume_requested=False, policy_denials=0,
        ).returning(*tables.runs.c))).mappings().one()
        child = run_from_row(row)
        stage_locked_run(uow, row)  # own INSERT; final guard follows allocation hooks
        # All run locks/current child authority precede the host task cap mutex;
        # allocation budget locks follow it. Refusal rolls back this new row and
        # request binding. An existing committed child returned above is replay.
        await runtime._budget._check_admission(uow, parent)
        await allocate_child(runtime._budget, uow, parent, child, admission, identity.segment_id)
        runtime._emit(uow, EventDraft(type=EventType.RUN_ADMITTED, run_id=child_id,
            segment_id=None, op_id=None, attempt_id=None, payload={
                "session_id": session_id, "spec_hash": child.spec_hash,
                "core_release": child.core_release, "policy_revision": child.policy_revision,
                "origin": "unclassified",
            }))
    return child_id


def _pin_digest(ref, input):
    """The resource key a sub-agent's delegate call carries (dispatch/children.py `_child_resource` of
    {"spec_ref", "input"}; the same digest, since runtime and dispatch do not import each other)."""
    return "runtime:child:" + hashlib.sha256(json.dumps({"spec_ref": ref.model_dump(mode="json"), "input": input},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _matches_child_args(tool, args, ref, input, resource_key=None):
    if tool == "delegate":
        # W11c review 1: a designed agent names its sub-agent; the host's pin of that name is the call's resource key
        if set(args) == {"helper", "input"}:
            return args["input"] == input and resource_key == _pin_digest(ref, input)
        return args == {"spec_ref": ref.model_dump(mode="json"), "input": input}
    return tool == "deep_search" and args == {"input": input}


async def lookup_child(runtime, client_id, op_id, *, tool=None, spec_ref=None):
    """Observe committed evidence only; absence never authorizes another effect."""
    unknown = LookupIndeterminate(reason="no verified committed child binding")
    if client_id != runtime._spec_ref.client_id:
        return unknown
    try:
        async with runtime._units(Scope.system(client_id)) as uow:
            operation = await OperationRepository(uow.session, uow.scope).get(op_id)
            parent = await uow.runs.get(operation.run_id)
            expected = "delegate" if tool is None else tool.name
            if (expected not in {"delegate", "deep_search"} or operation.tool != expected
                    or operation.tenant_id != parent.tenant_id
                    or (expected == "deep_search" and (tool is None or spec_ref is None))
                    or (tool is not None and (operation.tool_version != tool.version or operation.effect is not tool.effect))):
                return unknown
            call = (operation.run_id, operation.tool_call_id)
            requests = tables.run_requests
            mapping = (await uow.session.execute(select(requests).where(
                requests.c.client_id == client_id, requests.c.tenant_id == parent.tenant_id,
                requests.c.subject_id == parent.principal.subject_id,
                requests.c.request_key == request_key_digest(child_request_key(call)),
            ))).mappings().first()
            if mapping is None:
                return unknown
            child = await uow.runs.get(mapping["run_id"])
            ref = await runtime._resolve_run_spec(uow, child)
            if spec_ref is not None and ref != spec_ref:
                return unknown
            data = operation.model_dump(mode="json")
            prepared = PreparedAction(call_key=call, **{
                key: data[key] for key in PreparedAction.model_fields if key != "call_key"})
            if (child.parent_run_id != parent.run_id or child.root_run_id != parent.root_run_id
                    or child.principal != parent.principal or child.session_id != "child_" + child.run_id
                    or child.policy_revision != parent.policy_revision
                    or child.mode != parent.mode or child.scope.depth != parent.scope.depth + 1
                    or child.deadline > parent.deadline
                    or not _matches_child_args(operation.tool, data["args"], ref, child.input, data.get("resource_key"))
                    or mapping["fingerprint"] != _fingerprint(parent.principal, parent.run_id,
                        parent.root_run_id, parent.session_id, prepared, ref, child.input, child.scope)):
                return unknown
            parent.scope.narrow(tools=child.scope.allowed_tools, limits=child.scope.limits)
            outcome = await child_outcome(uow, child)
            return unknown if outcome is None else LookupFound(receipt=outcome)
    except (NotFound, GuardViolation, SpecRejected, ValidationError, AuthorityWidening):
        return unknown
