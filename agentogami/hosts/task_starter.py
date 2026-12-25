"""04.42 / brain-growth4.1: durable task claims through runtime's admission.

Hermes@0a374d167 kanban_db_dispatch.py:dispatch_once/_dispatch_lane_task claim
before launch and isolate conversation routing. reference
chat_run_manager.py:start_run rechecks ownership at atomic admission.
"""
from dataclasses import dataclass
import hashlib
import json
import logging
from uuid import uuid4

from sqlalchemy import exists, or_, select, tuple_
from agentogami.contracts import (Approval, EffectClass, GuardViolation, Limits, NotFound, Principal, PrincipalKind, RunScope, Scope,
                                StateUnavailable)
from agentogami.hosts.task_accounting import TERMINAL
from agentogami.hosts.task_controls import TaskAllowanceEnded, task_authority_scopes
from agentogami.hosts.improvement_task import is_improvement_task, renew_improvement_window
from agentogami.hosts.task_schema import tasks, todos, workspaces
from agentogami.hosts.task_start_schema import starts, automatic_resumes
from agentogami.hosts import task_starter_rows as rows
from agentogami.kernel.budget.hooks import START_REFUSED_BACKOFF_S, StartRefused
from agentogami.kernel.context.tasks import TASK_BRIEF_SEPARATOR
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.dispatch.receipt import receipt_parts
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.request_keys import request_key_digest


log = logging.getLogger(__name__)
# 04.99 F5: claims whose key starts `critic:` are hidden from every worker (quality_starter.EvaluationOwnership) and run
# only by the critic host's own driver. An ordinary caller must never be able to hide its brain run that way, so
# `continue_task` refuses the prefix unless the caller passes this sentinel, which only quality_critic_run imports.
CRITIC_KEY_PREFIX = "critic:"
CRITIC_HOST = object()


def counts_held_model_cost(task, wake_key) -> bool:
    """Whether a claim on `task` with `wake_key` counts a terminal run's held MODEL cost at its whole bound (the rule,
    `quiescent_usage(held_ok=True, model_holds_only=True)`) instead of refusing: only the critic host's claims (`input:critic:`, a
    key only `continue_task(critic_host=CRITIC_HOST)` writes) on a build's host-made improvement task (`is_improvement_task`: its
    id derived from its approval, so a task the model made never passes). That task's every claim is one tools-off judge request
    (the critic, the case writer, the loop's rounds), so a timed-out or cut request's hold is its only kind of leftover; the
    strict proof refused every later claim on the build's task for good. Its runs and spend still bind: the hold is spend."""
    return str(wake_key).startswith("input:" + CRITIC_KEY_PREFIX) and is_improvement_task(task)


CONTEXT_NOTICE = "Continued in a new session because the conversation got too long"
# The input of the run a person's Resume starts (the brief's `new_input`); the pause cancelled the run that was working.
RESUME_INPUT = "The person paused this task and has now resumed it. Continue it from where it stopped."


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _ongoing_work(task):
    return task["state"] in {"active", "verifying"}


@dataclass(frozen=True)
class _TaskClaim:
    principal: Principal
    task_id: str
    seq: int
    session_id: str
    input: str
    request_key: str
    fingerprint: str
    task_revision: int


@dataclass(frozen=True)
class TaskContinuation:
    task_id: str
    run_id: str
    session_id: str
    previous_session_id: str
    notice: str = CONTEXT_NOTICE


def _claim(row):
    frozen = dict(row)
    fingerprint = frozen.pop("fingerprint")
    # 0012 audit metadata is mutable state, never part of the 0011 frozen body.
    for name in ("retired_by", "retired_at", "retirement_reason"):
        frozen.pop(name, None)
    frozen.update(status="pending", run_id=None, context_exhausted_generation=None)
    if _digest(frozen) != fingerprint:
        raise GuardViolation("task frozen request digest differs")
    if row["status"] == "retired":
        raise GuardViolation("task claim was retired; use fresh explicit input")
    return _TaskClaim(Principal.model_validate(row["principal"]), row["task_id"], row["seq"],
        row["session_id"], row["input"], row["request_key"], row["fingerprint"], row["task_revision"])


def _open_claim():
    """That the run of a row of `starts` has not ended, or a run under it has not (`Runtime.cancel` ends both). A claim's run is the
    root of its tree. Cancelling an ended run writes nothing, yet it locks the tree and its rows, so nobody asks for it."""
    root, child = tables.runs.alias("claim_run"), tables.runs.alias("claim_child")
    here = root.c.client_id == starts.c.client_id, root.c.tenant_id == starts.c.tenant_id, root.c.run_id == starts.c.run_id
    under = (child.c.client_id == starts.c.client_id, child.c.tenant_id == starts.c.tenant_id,
             child.c.root_run_id == starts.c.run_id, child.c.parent_run_id.is_not(None))
    return or_(exists(select(root.c.run_id).where(*here, root.c.status.not_in(TERMINAL))),
               exists(select(child.c.run_id).where(*under, child.c.status.not_in(TERMINAL))))


class TaskStarter:
    """Trusted host service, never a model/capability dependency or public port."""

    def __init__(self, runtime, *, authority, tools, controls, verification=None, _evaluation=None):
        self.runtime, self.authority = runtime, authority
        self.controls = controls
        self.verification = verification
        self._evaluation = _evaluation
        self.tools = {tool.name: tool for tool in tools}
        self._told = {}   # task id -> why its wake was last reported deferred (N7: a state is told once, not every pass)
        self._refused_until = {}   # task id -> when the scanner asks the start gate about it again (after a StartRefused)
        runtime._task_starts = self
        runtime._budget._admission_guard = controls.admission_guard

    @staticmethod
    def is_context_exhaustion(stop):
        # Host binds the sibling components; runtime never imports gateway.
        from agentogami.kernel.gateway.context_limit import ContextExhausted
        return isinstance(stop, ContextExhausted)

    async def _creator(self, task):
        original = Principal.model_validate(task["principal"])
        current = await self.authority.current(original.client_id, original.tenant_id, original.subject_id)
        if (current is None or current.principal.kind is not PrincipalKind.USER
                or (current.principal.client_id, current.principal.tenant_id, current.principal.subject_id)
                != (original.client_id, original.tenant_id, original.subject_id)):
            raise GuardViolation("task creator is no longer authorized")
        principal = original.model_copy(update={"scopes": original.scopes & current.principal.scopes})
        # Issue #112: `task_authority_scopes`: a build's host-made self-test or improvement task also accepts the evaluate scope.
        if not principal.scopes.intersection(task_authority_scopes(task)):
            raise GuardViolation("task creator no longer holds task authority")
        return principal

    async def _brief(self, uow, task, request_input=None):
        todo = (await uow.session.execute(select(todos.c["items"]).where(
            todos.c.task_id == task["task_id"], *in_scope(todos, uow.scope)))).scalar_one()
        manifest = (await uow.session.execute(select(workspaces.c.manifest).where(
            workspaces.c.task_id == task["task_id"], *in_scope(workspaces, uow.scope)))).scalar_one_or_none()
        return task["objective"] + TASK_BRIEF_SEPARATOR + json.dumps({
            "task_id": task["task_id"], "constraints": task["constraints"], "done_criteria": task["done_criteria"],
            "todos": todo, "workspace_paths": sorted(manifest or {}), "new_input": request_input},
            ensure_ascii=False, sort_keys=True)

    async def _all_starts(self, uow, task_id):
        return [dict(row) for row in (await uow.session.execute(select(starts).where(
            starts.c.task_id == task_id, *in_scope(starts, uow.scope)).order_by(starts.c.seq))).mappings()]

    async def claim(self, actor, task_id):
        claim = await self._initial_claim(actor, task_id)
        if claim is None:
            raise GuardViolation("task total allowance ended")
        return claim

    async def _initial_claim(self, actor, task_id):
        # Claim transaction ends before runtime entry, including after a restart.
        async with self.runtime._units(scope_of(actor)) as uow:
            await self._policy(uow, actor.tenant_id)
            await self.controls.lock(uow)
            task = await rows.owned_task(uow, task_id, actor, lock=True)
            existing = await self._all_starts(uow, task_id)
            for row in existing:
                if row["wake_key"] == "initial":
                    return _claim(row)
            if existing or task["max_runs"] < 1:
                raise GuardViolation("task start is not eligible")
            rows.require_eligible(task)
            principal = await self._creator(task)
            snapshot = RunScope.model_validate(task["scope_snapshot"])
            if self.runtime._clock() >= snapshot.deadline or task["spend_limit"] <= 0:
                await rows.set_state(uow, task, "paused", "limits")
                return None
            await self.controls.capacity(uow, task, new_claim=True)
            task = await rows.activate(uow, task)
            brief = await self._brief(uow, task)
            values = dict(client_id=actor.client_id, tenant_id=actor.tenant_id, task_id=task_id, seq=1,
                wake_key="initial", request_key="task:" + task_id + ":1", session_id=task["task_session_id"],
                input=brief, request_input=None, principal=principal.model_dump(mode="json"), task_revision=task["revision"],
                reason="initial", predecessor_run_id=None, predecessor_session_id=None,
                authorization_op_id=None, status="pending", run_id=None, context_exhausted_generation=None)
            values["fingerprint"] = _digest(values)
            return _claim(await rows.insert_claim(uow, values))

    async def continue_task(self, actor, task_id, input, request_key, *, critic_host=None):
        """Trusted authenticated host input; no task/tool-supplied scope or principal."""
        if actor.kind is not PrincipalKind.USER or not isinstance(input, str) or not input.strip() or not request_key:
            raise GuardViolation("task continuation requires explicit human input")
        critic = str(request_key).startswith(CRITIC_KEY_PREFIX)
        if critic and critic_host is not CRITIC_HOST:
            raise GuardViolation("the critic: claim key prefix is reserved for the critic host")
        return await self._next_claim(actor, task_id, request_key="input:" + request_key, request_input=input,
                                      _critic=critic)

    async def retire_pending(self, actor, task_id, expected_seq):
        """Explicit trusted host recovery, followed by continue_task with a new key.

        A lost acknowledgement never proves absence. Admission atomically binds
        its run under this same task lock and reloads status after acquiring it.
        Evidence reads after the task lock never take run/request/budget locks.
        """
        if actor.kind is not PrincipalKind.USER or "tasks.write" not in actor.scopes:
            raise GuardViolation("task claim retirement requires current human authority")
        async with self.runtime._units(scope_of(actor)) as uow:
            await self._policy(uow, actor.tenant_id)
            existing = await self._all_starts(uow, task_id)
            await self._claim_usage(uow, existing)
            task = await rows.owned_task(uow, task_id, actor, lock=True)
            if existing != await self._all_starts(uow, task_id):
                raise GuardViolation("task claims changed during retirement")
            current = await self.authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
            if (current is None or current.principal.kind is not PrincipalKind.USER
                    or (current.principal.client_id, current.principal.tenant_id, current.principal.subject_id)
                    != (actor.client_id, actor.tenant_id, actor.subject_id)
                    or "tasks.write" not in current.principal.scopes):
                raise GuardViolation("task claim retirement requires current human authority")
            await self._creator(task)
            if not existing or existing[-1]["seq"] != expected_seq:
                raise GuardViolation("task retirement sequence changed")
            stored = existing[-1]
            claim = _claim(stored)
            if stored["status"] != "pending" or stored["run_id"] is not None or task["revision"] == claim.task_revision:
                raise GuardViolation("only stale never-admitted claims can retire")
            request = (await uow.session.execute(select(tables.run_requests.c.run_id).where(
                tables.run_requests.c.request_key == request_key_digest(claim.request_key),
                *in_scope(tables.run_requests, uow.scope)).limit(1))).first()
            known = {row["run_id"] for row in existing if row["status"] == "admitted" and row["seq"] < claim.seq}
            session_runs = set((await uow.session.execute(select(tables.runs.c.run_id).where(
                tables.runs.c.session_id == claim.session_id, *in_scope(tables.runs, uow.scope)))).scalars())
            if request is not None or not session_runs <= known:
                raise GuardViolation("task claim has admission evidence; reconcile instead")
            await rows.retire_claim(uow, claim, actor, self.runtime._clock())

    async def _next_claim(self, actor, task_id, *, request_key, request_input=None, automatic=False, _critic=False):
        claim = await self._next_claim_transaction(actor, task_id, request_key=request_key,
            request_input=request_input, automatic=automatic, critic=_critic)
        if claim is None:
            raise GuardViolation("task total allowance ended")
        return claim

    async def _next_claim_transaction(self, actor, task_id, *, request_key, request_input, automatic, critic=False):
        async with self.runtime._units(scope_of(actor)) as uow:
            return await self._next_claim_in(uow, actor, task_id, request_key=request_key, request_input=request_input,
                                             automatic=automatic, critic=critic)

    async def _next_claim_in(self, uow, actor, task_id, *, request_key, request_input, automatic, critic=False, resumed=False):
        owned = await rows.owned_task(uow, task_id, actor)
        existing = await self._all_starts(uow, task_id)
        for row in existing:
            if row["wake_key"] == request_key:
                if row["request_input"] != request_input:
                    raise GuardViolation("task continuation key has changed input")
                return _claim(row)
        # The host-made improvement task has no work of its own (no initial run), so its first claim is the
        # critic's; every other task continues only after its initial claim
        first = critic and (owned.get("source_message") or {}).get("origin") == "improvement"
        if (not existing and not first) or any(row["status"] == "pending" for row in existing):
            raise GuardViolation("task already has pending work")
        admitted = [row for row in existing if row["status"] == "admitted"]
        previous = admitted[-1] if admitted else None
        if previous is not None and previous['reason'] == 'evaluation':
            raise GuardViolation('evaluation continuation requires its own exact host')
        if automatic and previous is not None and previous["reason"] == "schedule":
            raise GuardViolation("scheduled task continuation requires a new occurrence")
        prior = await uow.runs.get(previous["run_id"]) if previous is not None else None
        actual_context = (prior is not None and prior.status.value == "limit_reached" and prior.limit_reason is not None
            and prior.limit_reason.value == "context" and previous["context_exhausted_generation"] == prior.generation)
        if automatic and (not actual_context or request_key != "context:" + prior.run_id + ":" + str(prior.generation)):
            raise GuardViolation("task has no genuine context exhaustion")
        revision = await self._policy(uow, actor.tenant_id)
        await self.controls.lock(uow)
        # A person's Resume; the critic host's claim on a build's improvement task. Both count an ended run's held MODEL
        # cost at its bound; every other continuation counts it when the gateway recorded it as final (`_claim_usage`).
        held_model = resumed or (critic and counts_held_model_cost(owned, request_key))
        spent = await self._claim_usage(uow, existing, any_model_hold=held_model)
        task = await rows.owned_task(uow, task_id, actor, lock=True)
        # A competing claim could commit while we waited for the task root.
        current = await self._all_starts(uow, task_id)
        if current != existing:
            for row in current:
                if row["wake_key"] == request_key and row["request_input"] == request_input:
                    return _claim(row)
            raise GuardViolation("task claim changed concurrently")
        # A build's host-made improvement task gets a fresh time window at each claim (hosts/improvement_task.py)
        window_s = getattr(getattr(self.runtime, "_root_scope", None), "deadline_s", None)
        if window_s is not None and await renew_improvement_window(uow, task, now=self.runtime._clock(), window_s=window_s,
                room=sum(row["status"] != "retired" for row in existing) < task["max_runs"] and spent < task["spend_limit"]):
            task = await rows.owned_task(uow, task_id, actor, lock=True)
        rows.require_eligible(task, explicit=not automatic)
        principal = await self._creator(task)
        if sum(row["status"] != "retired" for row in existing) >= task["max_runs"] or spent >= task["spend_limit"]:
            await rows.set_state(uow, task, "paused", "limits")
            return None
        if self.runtime._clock() >= RunScope.model_validate(task["scope_snapshot"]).deadline:
            await rows.set_state(uow, task, "paused", "limits")
            return None
        await self.controls.capacity(uow, task, new_claim=True)
        task = await rows.activate(uow, task, explicit=not automatic)
        authorization = None
        if automatic:
            authorization = await self._authorization(uow, task, revision)
            if await self._resume_count(uow, task, authorization) >= task["resume_cap"]:
                raise GuardViolation("task automatic continuation cap ended")
        seq = existing[-1]["seq"] + 1 if existing else 1
        values = dict(client_id=actor.client_id, tenant_id=actor.tenant_id, task_id=task_id, seq=seq,
            wake_key=request_key, request_key="task:" + task_id + ":" + str(seq),
            session_id="task_session_" + uuid4().hex if actual_context else (prior.session_id if prior else task["task_session_id"]),
            input=await self._brief(uow, task, request_input), request_input=request_input,
            principal=principal.model_dump(mode="json"), task_revision=task["revision"],
            reason="context" if actual_context else "input", predecessor_run_id=prior.run_id if prior else None,
            predecessor_session_id=prior.session_id if prior else None, authorization_op_id=authorization,
            status="pending", run_id=None, context_exhausted_generation=None)
        values["fingerprint"] = _digest(values)
        return _claim(await rows.insert_claim(uow, values))

    async def context_exhausted(self, uow, run):
        await rows.context_exhausted(uow, run)

    async def continuations(self, actor, task_id):
        async with self.runtime._units(scope_of(actor)) as uow:
            await rows.owned_task(uow, task_id, actor)
            result = []
            for row in await self._all_starts(uow, task_id):
                if row["status"] == "retired":
                    continue
                _claim(row)
                if row["reason"] != "context" or row["status"] != "admitted":
                    continue
                run, previous = await uow.runs.get(row["run_id"]), await uow.runs.get(row["predecessor_run_id"])
                if run.session_id != row["session_id"] or previous.session_id != row["predecessor_session_id"]:
                    raise GuardViolation("task continuation relation changed")
                result.append(TaskContinuation(task_id, run.run_id, run.session_id, previous.session_id))
            return tuple(result)

    async def _stored(self, uow, claim):
        if type(claim) is not _TaskClaim:
            raise GuardViolation("task start requires its trusted claim")
        row = (await uow.session.execute(select(starts).where(
            starts.c.task_id == claim.task_id, starts.c.seq == claim.seq,
            *in_scope(starts, uow.scope)))).mappings().first()
        if row is None or _claim(row) != claim:
            raise GuardViolation("task claim differs from its frozen request")
        if row['reason'] == 'evaluation':
            if self._evaluation is None:
                raise GuardViolation('evaluation host is unavailable')
            await self._evaluation.check_claim(uow, row)
        return dict(row)

    async def replay(self, uow, claim, run_id):
        stored = await self._stored(uow, claim)
        if stored["status"] != "admitted" or stored["run_id"] != run_id:
            raise GuardViolation("request key is not bound to this task claim")
        run = await uow.runs.get(run_id)
        if (run.session_id != claim.session_id or run.input != claim.input
                or run.principal.subject_id != claim.principal.subject_id):
            raise GuardViolation("task run differs from its claim")
        if stored['reason'] == 'evaluation':
            await self._evaluation.check_run(uow, run)
            await self._evaluation.current(uow)
            # Runtime verifies workspace after replay returns. Recheck at the
            # publication boundary after that later awaited verification.
            uow.before_commit(lambda: self._evaluation.current(uow))

    async def _quiescent_usage(self, uow, claims, *, held_ok=False, model_holds_only=False, final_only=False):
        from agentogami.hosts.task_accounting import quiescent_usage
        return await quiescent_usage(uow, claims, held_ok=held_ok, model_holds_only=model_holds_only, final_only=final_only)

    async def _claim_usage(self, uow, claims, *, any_model_hold=False):
        """The usage of a task's claims, read for its next claim (a person's continuation, a model-made task's, a context
        continuation, a schedule's occurrence), that claim's admission and a stale claim's retirement. A terminal run's unsettled
        MODEL hold that the gateway recorded as final (`attempt.unsettled`: a request that timed out or was cut, its cost
        unknown and no settlement to follow) is spend at its whole bound, so the task's limit less it binds the next run and a task
        it fills is refused for its cap. A model hold with no such record (a request that may still be streaming, whose late
        settlement can pass its bound) still refuses until it settles, and so does everything else unsettled, by class: a non-model
        hold (a tool's or a child's allowance), an admitted or unknown operation (I7), a run still going, a missing root ledger.
        `any_model_hold` is 's and 's rule (a person's Resume, the critic host's claims on a build's improvement task):
        any terminal run's model hold counts at its bound. An evaluation's claims keep their own rule (`quality_starter`)."""
        return await self._quiescent_usage(uow, claims, held_ok=True, model_holds_only=True, final_only=not any_model_hold)

    async def origin_source(self, uow, claim):
        """item 10: `(source run id, task owner)` of the claim's task, or None.

        The run that created the task (`source_message.run_id`) is the only evidence of the workspace its starter
        runs belong to; runtime inherits that run's recorded origin, the way a child run inherits its parent's.
        A plain read: it grants nothing and guesses nothing (the caller checks the owner and the origin)."""
        try:
            task = await rows.owned_task(uow, claim.task_id, claim.principal)
        except NotFound:
            return None
        run_id = (task["source_message"] or {}).get("run_id")
        return (run_id, task["owner_subject_id"]) if isinstance(run_id, str) and run_id else None

    async def admission(self, uow, claim, scope, *, _trigger=False):
        stored = await self._stored(uow, claim)
        if (stored["reason"] == "schedule") != _trigger:
            raise GuardViolation("scheduled task admission requires its occurrence")
        revision = await current_revision(uow)
        if revision is None or any(control.get("tool") is None and control.get("tenant_id") in (None, uow.scope.tenant_id)
                                   for control in revision.content.get("controls", ())):
            raise GuardViolation("task starts are paused")
        await self.controls.lock(uow)
        claims = await self._all_starts(uow, claim.task_id)
        # P25: an evaluation case start counts a terminal predecessor's held cost at its whole bound (task_accounting).
        # P37 / and the evaluation's other open attempts at their whole case allowance (they run beside it).
        # The continuation a person's Resume wrote (wake key `resume:`, which only that path makes) counts a run the pause cut
        # mid model call at its held bound, like the Resume's own check. and the critic host's claim on a build's improvement
        # task, the same rule (`counts_held_model_cost`). every other start counts a model hold the gateway recorded as final.
        held_model = stored["wake_key"].startswith("resume:") or (stored["wake_key"].startswith("input:" + CRITIC_KEY_PREFIX)
            and counts_held_model_cost(await rows.owned_task(uow, claim.task_id, claim.principal), stored["wake_key"]))
        spent = (await self._evaluation.task_spent(uow, self, claims) if stored["reason"] == "evaluation"
                 else await self._claim_usage(uow, claims, any_model_hold=held_model))
        task = await rows.owned_task(uow, claim.task_id, claim.principal, lock=True)
        stored = await self._stored(uow, claim)
        await self.controls.admission_capacity(uow, task, claim)   # A pending claim already holds its place
        if claims != await self._all_starts(uow, claim.task_id):
            raise GuardViolation("task claims changed during admission")
        if (stored["status"] != "pending" or task["revision"] != claim.task_revision
                or task["state"] != "active" or sum(row["status"] != "retired" for row in claims) > task["max_runs"]):
            raise GuardViolation("task claim state or limit changed")
        if stored["authorization_op_id"] is not None:
            authorization = await self._authorization(uow, task, revision)
            if authorization != stored["authorization_op_id"] or await self._resume_count(uow, task, authorization) > task["resume_cap"]:
                raise GuardViolation("task automatic claim authority changed")
        principal = await self._creator(task)
        snapshot = RunScope.model_validate(task["scope_snapshot"])
        if stored['reason'] == 'evaluation':
            principal, scope = await self._evaluation.admission(uow, claim, scope, task, spent)
            return principal, scope, revision.revision
        execution_scope = None if self.controls.execution_scope is None else await self.controls.execution_scope.scope(uow, task)
        from datetime import datetime
        execution_allowed = (execution_scope is not None and self.runtime._clock() <
            datetime.fromisoformat(execution_scope.expires_at.replace('Z', '+00:00')))
        available = scope.allowed_tools & snapshot.allowed_tools & {
            name for name, tool in self.tools.items()
            if tool.scopes <= principal.scopes and (tool.effect is not EffectClass.EXECUTE
                or name in {'run_in_sandbox', 'run_code'} and execution_allowed)}
        limits = Limits(**{name: min(getattr(scope.limits, name), getattr(snapshot.limits, name))
                           for name in Limits.model_fields})
        # RF-21 review finding 2: the critic of a build approved with the autopilot window has only what the build's self-test
        # left of the ONE cap the card shows
        from agentogami.hosts.autopilot import improvement_shared_spend
        left = task["spend_limit"] - spent - await improvement_shared_spend(uow, task)
        if left <= 0 or self.runtime._clock() >= snapshot.deadline:
            raise GuardViolation("task allowance ended")
        limits = limits.model_copy(update={"spend": min(limits.spend, left)})
        narrowed = scope.narrow(tools=available, limits=limits, depth=max(scope.depth, snapshot.depth),
                               deadline=min(scope.deadline, snapshot.deadline))
        return principal, narrowed, revision.revision

    async def admitted(self, uow, claim, run):
        await rows.bind_claim(uow, claim, run.run_id)

    async def prepare_evaluation(self, uow, pending, principal, locked, *, turn=0, predecessor=None):
        """Reserve the real accounting claim beside quality's frozen attempt.

        Adapt prepare_trigger's single-writer transaction. The bound host has
        independently resolved the target principal; source task permissions
        authorize evaluation, never the target's tool inventory or context.

        04.98-T: scripted user turn `turn` (>= 1) is a further claim on the attempt's SAME
        session whose predecessor is the previous turn's admitted claim (the continuation
        shape of `_next_claim_transaction`), counted by this same accounting like any claim.
        """
        if self._evaluation is None:
            raise GuardViolation('evaluation host is unavailable')
        await self._evaluation.check_pending(uow, pending, principal)
        task, claims, spent = locked
        if (turn == 0) != (predecessor is None) or not 0 <= turn < len(self._evaluation.inputs):
            raise GuardViolation('evaluation turn claim needs its predecessor')
        request_key = self._evaluation.turn_request_key(pending, turn)
        for previous in claims:
            if previous['request_key'] == request_key:
                claim = _claim(previous)
                await self._stored(uow, claim)
                return claim
        if any(row['status'] == 'pending' for row in claims):
            raise GuardViolation('task already has pending work')
        rows.require_eligible(task)
        await self._creator(task)
        snapshot = RunScope.model_validate(task['scope_snapshot'])
        if (sum(row['status'] != 'retired' for row in claims) >= task['max_runs']
                or spent >= task['spend_limit'] or self.runtime._clock() >= snapshot.deadline):
            raise TaskAllowanceEnded('task total allowance ended')
        await self.controls.capacity(uow, task, new_claim=True)
        task = await rows.activate(uow, task)
        values = dict(client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id,
            task_id=task['task_id'], seq=1 if not claims else claims[-1]['seq'] + 1,
            wake_key=self._evaluation.wake_key(pending, turn), request_key=request_key,
            session_id=pending.claim.session_id, input=self._evaluation.inputs[turn], request_input=None,
            principal=principal.model_dump(mode='json'), task_revision=task['revision'],
            reason='evaluation', predecessor_run_id=None if predecessor is None else predecessor['run_id'],
            predecessor_session_id=None if predecessor is None else predecessor['session_id'],
            authorization_op_id=None, status='pending', run_id=None, context_exhausted_generation=None)
        values['fingerprint'] = _digest(values)
        claim = _claim(await rows.insert_claim(uow, values))
        # Prove the inserted row (a turn's predecessor and session) in this same transaction.
        await self._stored(uow, claim)
        uow.before_commit(lambda: self._evaluation.current(uow))
        return claim

    async def trigger_claim(self, uow, task_id, request_key):
        """04.81: recover only the frozen task claim for this occurrence."""
        row = (await uow.session.execute(select(starts).where(*in_scope(starts, uow.scope),
            starts.c.task_id == task_id, starts.c.request_key == request_key))).mappings().first()
        if row is None or row['reason'] != 'schedule':
            raise GuardViolation('scheduled task claim is missing')
        claim = _claim(row)
        if claim.principal.kind is not PrincipalKind.TRIGGER:
            raise GuardViolation('scheduled task claim has no trigger principal')
        return claim

    async def trigger_lock(self, uow, task_id, principal):
        """Keep the existing policy/cap/usage/task order; schedule locks follow."""
        if principal.kind is not PrincipalKind.TRIGGER or 'tasks.write' not in principal.scopes:
            raise GuardViolation('scheduled task lacks task authority')
        await self._policy(uow, principal.tenant_id)
        await self.controls.lock(uow)
        claims = await self._all_starts(uow, task_id)
        spent = await self._claim_usage(uow, claims)
        task = await rows.owned_task(uow, task_id, principal, lock=True)
        if claims != await self._all_starts(uow, task_id):
            raise GuardViolation('scheduled task claims changed')
        return task, claims, spent

    async def prepare_trigger(self, uow, occurrence, locked):
        """This sole task writer reserves a frozen claim with the occurrence.

        Ported from TaskStarter._initial_claim/_next_claim: retain task state,
        current creator, lifetime accounting, capacity and immutable brief.
        The scheduler owns only its cap_trg rows in this same transaction.
        """
        task, claims, spent = locked
        for previous in claims:
            if previous['request_key'] == occurrence.request_key:
                return await self.trigger_claim(uow, task['task_id'], occurrence.request_key)
        if any(row['status'] == 'pending' for row in claims):
            raise GuardViolation('task already has pending work')
        rows.require_eligible(task)
        await self._creator(task)
        snapshot = RunScope.model_validate(task['scope_snapshot'])
        if (sum(row['status'] != 'retired' for row in claims) >= task['max_runs']
                or spent >= task['spend_limit'] or self.runtime._clock() >= snapshot.deadline):
            raise GuardViolation('task total allowance ended')
        await self.controls.capacity(uow, task, new_claim=True)
        task = await rows.activate(uow, task)
        values = dict(client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id,
            task_id=task['task_id'], seq=1 if not claims else claims[-1]['seq'] + 1,
            wake_key=occurrence.request_key, request_key=occurrence.request_key,
            session_id=occurrence.session_id, input=await self._brief(uow, task), request_input=None,
            principal=occurrence.principal.model_dump(mode='json'), task_revision=task['revision'],
            reason='schedule', predecessor_run_id=None, predecessor_session_id=None,
            authorization_op_id=None, status='pending', run_id=None, context_exhausted_generation=None)
        values['fingerprint'] = _digest(values)
        claim = _claim(await rows.insert_claim(uow, values))
        async def live():
            await self._creator(task)
            if self.runtime._clock() >= snapshot.deadline:
                raise GuardViolation('scheduled task deadline ended')
        uow.before_commit(live)
        return claim

    async def _policy(self, uow, tenant_id):
        revision = await current_revision(uow)
        if revision is None or any(control.get("tool") is None and control.get("tenant_id") in (None, tenant_id)
                                   for control in revision.content.get("controls", ())):
            raise GuardViolation("task work is paused")
        return revision

    async def _authorization(self, uow, task, revision):
        """An exact consumed enable, including legacy-null approved creation.

        A nullable migration column is never authority: creation must still have
        its successful exact operation, human origin, consumed approval and receipt.
        """
        if not task["auto_resume"] or task["resume_cap"] <= 0:
            raise GuardViolation("task automatic continuation is disabled")
        op_id = task["auto_resume_operation"] or task["creation_key"]
        operation = (await uow.session.execute(select(tables.operations).where(
            tables.operations.c.op_id == op_id, tables.operations.c.client_id == task["client_id"],
            tables.operations.c.tenant_id == task["tenant_id"]))).mappings().first()
        destination = None if operation is None or operation["receipt"] is None else receipt_parts(operation["receipt"])[0]
        if (operation is None or operation["status"] != "succeeded" or operation["approval_id"] is None
                or operation["grant_id"] is not None or not isinstance(destination, dict)
                or destination.get("task_id") != task["task_id"]):
            raise GuardViolation("task automatic continuation lacks exact approval")
        args = operation["args"]
        if task["auto_resume_operation"] is None:
            bound = (operation["tool"] == "create_task" and args.get("auto_resume") is True
                     and args.get("resume_cap") == task["resume_cap"] and args.get("objective") == task["objective"])
        else:
            bound = (operation["tool"] == "set_auto_resume" and args.get("on") is True
                     and args.get("resume_cap") == task["resume_cap"] and args.get("task") == task["task_id"])
        source = await uow.runs.get(operation["run_id"])
        origins = (await uow.session.execute(select(tables.outbox_events.c.payload).where(
            tables.outbox_events.c.run_id == source.run_id, tables.outbox_events.c.type == "run.admitted",
            tables.outbox_events.c.client_id == task["client_id"], tables.outbox_events.c.tenant_id == task["tenant_id"]))).scalars().all()
        if (not bound or source.parent_run_id is not None or source.principal.kind is not PrincipalKind.USER
                or source.principal.subject_id != task["owner_subject_id"] or len(origins) != 1
                or origins[0].get("origin") != "authenticated_human"):
            raise GuardViolation("task automatic continuation source is not authorized")
        approval_row = (await uow.session.execute(select(tables.approvals).where(
            tables.approvals.c.approval_id == operation["approval_id"],
            tables.approvals.c.client_id == task["client_id"], tables.approvals.c.tenant_id == task["tenant_id"]))).mappings().one()
        approval = Approval.model_validate({name: approval_row[name] for name in Approval.model_fields})
        reviewer = await self.authority.current(task["client_id"], task["tenant_id"], approval.decided_by)
        configured = revision.content.get("approvals", {}).get(operation["tool"])
        if (approval.status.value != "consumed" or approval.op_id != operation["op_id"]
                or approval.digest != operation["digest"] or approval.tool_version != operation["tool_version"]
                or approval.requested_by != source.principal.subject_id or reviewer is None
                or reviewer.principal.kind is not PrincipalKind.USER
                or (reviewer.principal.client_id, reviewer.principal.tenant_id, reviewer.principal.subject_id)
                   != (task["client_id"], task["tenant_id"], approval.decided_by)
                or not reviewer.roles & approval.reviewers.roles
                or (approval.reviewers.not_requester and approval.decided_by == approval.requested_by)
                or (configured is not None and (approval.reviewers.roles != {configured["reviewers"]["role"]}
                    or approval.reviewers.not_requester != configured["reviewers"].get("not_requester", False)))):
            raise GuardViolation("task automatic continuation approval changed")
        return operation["op_id"]

    async def _resume_count(self, uow, task, authorization):
        where = (automatic_resumes.c.task_id == task["task_id"], automatic_resumes.c.client_id == task["client_id"],
                 automatic_resumes.c.tenant_id == task["tenant_id"], automatic_resumes.c.authorization_op_id == authorization)
        resumed = (await uow.session.execute(select(automatic_resumes.c.generation).where(*where))).all()
        continued = (await uow.session.execute(select(starts.c.seq).where(
            starts.c.task_id == task["task_id"], starts.c.client_id == task["client_id"], starts.c.tenant_id == task["tenant_id"],
            starts.c.authorization_op_id == authorization))).all()
        return len(resumed) + len(continued)

    async def resume_guard(self, uow, run, wake):
        task_id, generation = wake
        if run.status.value != "interrupted" or run.generation != generation or run.cancel_requested:
            raise GuardViolation("task automatic wake is stale")
        revision = await self._policy(uow, run.tenant_id)
        await self.controls.lock(uow)
        claim = (await uow.session.execute(select(starts).where(starts.c.run_id == run.run_id,
            starts.c.task_id == task_id, *in_scope(starts, uow.scope)))).mappings().one()
        _claim(claim)
        if claim['reason'] == 'evaluation':
            raise GuardViolation('evaluation automatic wake is unavailable')
        task = await rows.owned_task(uow, task_id, run.principal, lock=True)
        principal = await self._creator(task)
        if (task["state"] != "active" or not run.principal.scopes <= principal.scopes
                or self.runtime._clock() >= run.deadline):
            raise GuardViolation("task automatic wake is no longer eligible")
        authorization = await self._authorization(uow, task, revision)
        prior = (await uow.session.execute(select(automatic_resumes.c.authorization_op_id).where(
            automatic_resumes.c.task_id == task_id, automatic_resumes.c.run_id == run.run_id,
            automatic_resumes.c.generation == generation, *in_scope(automatic_resumes, uow.scope)))).scalar_one_or_none()
        if prior is not None:
            if prior != authorization:
                raise GuardViolation("task automatic wake authority changed")
            return
        if await self._resume_count(uow, task, authorization) >= task["resume_cap"]:
            raise GuardViolation("task automatic continuation cap ended")
        await rows.charge_resume(uow, task, run, authorization)

    async def lock_claim_tasks(self, uow, candidates):
        """All candidate run locks precede policy and sorted task-root locks.

        Batch locking avoids holding task B while waiting for task A in a second
        candidate. No task lock ever surrounds an external runtime entry.
        """
        claims = (await uow.session.execute(select(starts).where(
            starts.c.client_id == uow.scope.client_id,
            starts.c.run_id.in_([row.run_id for row in candidates])))).mappings().all()
        if not claims:
            return {}
        revision = await current_revision(uow)
        await self.controls.lock(uow)
        keys = {(row["tenant_id"], row["task_id"]) for row in claims}
        locked = (await uow.session.execute(select(tasks).where(tasks.c.client_id == uow.scope.client_id,
            tuple_(tasks.c.tenant_id, tasks.c.task_id).in_(keys)).order_by(tasks.c.tenant_id, tasks.c.task_id)
            .with_for_update())).mappings().all()
        by_key = {(row["tenant_id"], row["task_id"]): dict(row) for row in locked}
        return {row["run_id"]: (dict(row), by_key[(row["tenant_id"], row["task_id"])], revision) for row in claims}

    async def claimable(self, uow, run, binding):
        claim, task, revision = binding
        try:
            _claim(claim)
            if revision is None or any(control.get("tool") is None and control.get("tenant_id") in (None, run.tenant_id)
                                       for control in revision.content.get("controls", ())):
                return False
            principal = await self._creator(task)
            if claim['reason'] == 'evaluation':
                if self._evaluation is None:
                    return False
                await self._evaluation.check_claim(uow, claim)
                principal = await self._evaluation.current(uow)
            if (run.client_id, run.tenant_id) != (task["client_id"], task["tenant_id"]) or run.principal.subject_id not in {
                    task["owner_subject_id"], *task["members"]}:
                return False
            active = _ongoing_work(task) or (task["state"] == "waiting" and task["waiting_reason"] == "approval"
                                                       and run.status.value == "waiting_approval")
            if (not active or not run.principal.scopes <= principal.scopes
                    or self.runtime._clock() >= run.deadline):
                return False
            # A fresh automatic session can wait after admission just like a
            # queued interrupted wake. Its first worker must still have the
            # exact enable under which that pending start consumed a cap slot.
            if run.generation == 0 and claim["authorization_op_id"] is not None:
                authorization = await self._authorization(uow, task, revision)
                if (claim["authorization_op_id"] != authorization
                        or await self._resume_count(uow, task, authorization) > task["resume_cap"]):
                    return False
            queued = (await uow.session.execute(select(automatic_resumes).where(
                automatic_resumes.c.client_id == run.client_id, automatic_resumes.c.tenant_id == run.tenant_id,
                automatic_resumes.c.run_id == run.run_id, automatic_resumes.c.generation == run.generation))).mappings().first()
            if queued is not None and queued["explicit_subject_id"] != run.principal.subject_id:
                authorization = await self._authorization(uow, task, revision)
                if queued["authorization_op_id"] != authorization or await self._resume_count(uow, task, authorization) > task["resume_cap"]:
                    return False
            return True
        except GuardViolation:
            return False

    async def explicit_resume(self, uow, run, actor):
        claim = (await uow.session.execute(select(starts).where(
            starts.c.run_id == run.run_id, *in_scope(starts, uow.scope)))).mappings().first()
        if claim is None:
            return
        if claim['reason'] == 'evaluation':
            raise GuardViolation('evaluation resume requires its exact recovery host')
        await self._policy(uow, run.tenant_id)
        await self.controls.lock(uow)
        task = await rows.owned_task(uow, claim["task_id"], actor, lock=True)
        principal = await self._creator(task)
        if (actor.kind is not PrincipalKind.USER or actor.subject_id != run.principal.subject_id
                or not _ongoing_work(task) or not run.principal.scopes <= principal.scopes):
            raise GuardViolation("task explicit resume is not authorized")
        # Keep the automatic charge; this separately records runtime's checked
        # human resume, never a model flag or a transferable session grant.
        await rows.explicit_resume(uow, run)

    async def complete(self, actor, task_id, expected_revision):
        """Trusted tasks-owned completion; no caller-supplied verdict or receipt."""
        from agentogami.hosts.task_completion import TaskCompletion
        return await TaskCompletion(self.runtime._units, controls=self.controls,
            verification=self.verification, spec_ref=self.runtime._spec_ref).complete(actor, task_id, expected_revision)

    async def control(self, actor, task_id, expected_revision, state, reason):
        """Authenticated host control; the task CAS is the durable stop intent.

        A person's Resume of a paused task whose work had started continues it in the same transaction (Hermes
        `kanban_db.py:unblock_task` puts the task back to `ready` and the dispatcher runs it again): the pause cancelled its
        runs, a cancelled run is not restarted by the scanner, so the resume writes the pending continuation claim beside the
        state change, under the same allowance and capacity checks, and starts it after the commit. The pending claim is the
        durable intent; `scan` starts it if this call is cut."""
        claim = None
        async with self.runtime._units(scope_of(actor)) as uow:
            task, prepared = await self.controls.transition(uow, actor, task_id, expected_revision, state, reason)
            values = prepared["values"]
            resuming = state == "active" and task["state"] == "paused"
            result = await rows.set_state(uow, task, values["state"], values["waiting_reason"])
            if resuming:
                claim = await self._resume_claim(uow, actor, result)
        # Never hold policy/cap/task locks while runtime takes tree/run locks.
        if state in {"paused", "stopped"}:
            try:
                await self._cancel_controlled(result)
            except (StateUnavailable, GuardViolation, NotFound):
                # The committed compare-and-set is the intent and `scan` cancels again: a failure here is not "not changed".
                # (A lost process is not caught: the next scan finds the committed intent.)
                log.exception("task %s: cancelling its runs after %s failed; the scanner cancels them again", task_id, state)
        if claim is not None:
            try:
                await self.runtime._start_task(claim)
            except Exception:
                log.exception("task %s: starting its resumed run failed; the pending claim is started by the scanner", task_id)
        return result

    async def _resume_claim(self, uow, actor, task):
        """The pending continuation of a resumed task, or None when it needs none: it never started (the scanner starts it), it has a
        pending claim (kept only for admission evidence, so `transition` refused the resume), or it is a host-made build task or an
        evaluation's (their own drivers claim). The wake key `initial` is taken by the first claim, so a task whose only claim was
        retired gets its fresh claim as a continuation too."""
        existing = await self._all_starts(uow, task["task_id"])
        admitted = [row for row in existing if row["status"] == "admitted"]
        # A task with no claim at all never started: the scanner starts it. One whose only claim was retired (a pending claim the
        # pause made stale) has none that the scanner would start (it skips a retired latest claim), so it gets its first run here.
        if (not existing or any(row["status"] == "pending" for row in existing)
                or (admitted and admitted[-1]["reason"] == "evaluation")
                or (task["source_message"] or {}).get("origin") in ("self-test", "improvement")):
            return None
        claim = await self._next_claim_in(uow, actor, task["task_id"], request_key=f"resume:{task['revision']}",
                                          request_input=RESUME_INPUT, automatic=False, resumed=True)
        if claim is None:   # the allowance ended under the check; nothing is written (this unit rolls back)
            raise TaskAllowanceEnded("task total allowance ended")
        return claim

    async def holding(self, actor):
        """`(tasks, can_control)`: `actor`'s own tasks that hold a place or are paused (`TaskControls.holding`), after the same
        current-authority check the write makes (needing `tasks.read`), and whether the person may change them (`tasks.write`)."""
        current = await self.controls.current_actor(actor, need="tasks.read")
        async with self.runtime._units(scope_of(actor)) as uow:
            found = await self.controls.holding(uow, actor)
        return found, "tasks.write" in actor.scopes and "tasks.write" in current.scopes

    async def _cancel_controlled(self, task):
        actor = Principal.model_validate(task["principal"])
        async with self.runtime._units(scope_of(actor)) as uow:
            current = (await uow.session.execute(select(tasks).where(
                tasks.c.task_id == task["task_id"], *in_scope(tasks, uow.scope)))).mappings().one()
            if current["state"] not in {"paused", "stopped"}:
                return
            wanted = (await uow.session.execute(select(starts.c.run_id).where(
                starts.c.task_id == task["task_id"], *in_scope(starts, uow.scope), _open_claim()).order_by(starts.c.seq))).scalars().all()
        for run_id in wanted:
            await self.runtime.cancel(run_id, actor)

    async def _pause_expired(self, task):
        # A pending claim can outlive its frozen deadline. Persist the stop
        # intent in its own transaction, not in admission's rolled-back refusal.
        actor = Principal.model_validate(task["principal"])
        async with self.runtime._units(scope_of(actor)) as uow:
            await self.controls.lock(uow)
            current = (await uow.session.execute(select(tasks).where(
                tasks.c.task_id == task["task_id"], *in_scope(tasks, uow.scope))
                .with_for_update())).mappings().one()
            if (current["state"] not in {"open", "active"}
                    or self.runtime._clock() < RunScope.model_validate(current["scope_snapshot"]).deadline):
                return None
            return await rows.set_state(uow, current, "paused", "limits")

    def _defer(self, task, deferred, reason):
        """Report `task`'s wake as deferred, once per change of reason (the scanner meets it every pass, N7)."""
        deferred.add(task["task_id"])
        if self._told.get(task["task_id"]) != reason:
            self._told[task["task_id"]] = reason
            log.info("task wake deferred: %s", reason)

    async def _capacity_refusal(self, actor, task, memo):
        """Why `task` (open, with no claim yet) cannot take a slot now, or None (N7): the capacity test its claim would
        meet under the lock, read without it. A person at the cap is the same for each of their tasks in one pass; the
        claim itself still decides under the lock, so a stale answer only delays a wake by a pass.

        Pattern from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:_tick_spawn_budget (L2208-2266: the tick
        works out how many units it may start before it claims any) and :dispatch_once (L2419-2422: it stops claiming at
        the budget), with changes: the budget is per person and read per task, because the cap is per principal."""
        key = (task["tenant_id"], actor.subject_id)
        if key not in memo:
            async with self.runtime._units(scope_of(actor)) as uow:
                try:
                    await self.controls.capacity(uow, task, new_claim=True)
                    memo[key] = None
                except GuardViolation as refused:
                    memo[key] = str(refused)
        return memo[key]

    async def scan(self):
        # Durable rediscovery, no in-memory wake/claim authority. A failed task
        # leaves its exact pending row for a later pass, never a new sequence.
        async with self.runtime._units(Scope.system(self.runtime._spec_ref.client_id)) as uow:
            candidates = (await uow.session.execute(select(tasks).where(
                tasks.c.client_id == uow.scope.client_id,
                or_(tasks.c.state.in_(["open", "active"]),
                    # Such a task is only here for a run that is still open; once its runs have ended there is nothing to do for it
                    tasks.c.state.in_(["paused", "stopped"]) & exists(select(starts.c.run_id).where(
                        starts.c.client_id == tasks.c.client_id, starts.c.tenant_id == tasks.c.tenant_id,
                        starts.c.task_id == tasks.c.task_id, _open_claim())))))).mappings().all()
        deferred, capacity = set(), {}
        for task in candidates:
            try:
                if (task["source_message"] or {}).get("origin") == "workbench":
                    # RF-19: the designer's workbench (hosts/workbench.py) has no run of its own and no deadline to pause it for:
                    # only its conversation's own run_code and run_in_sandbox calls use it. Nothing to start, pause or cancel.
                    continue
                if task["state"] in {"paused", "stopped"}:
                    await self._cancel_controlled(task)
                    continue
                until = self._refused_until.get(task["task_id"])
                if until is not None and self.runtime._clock().timestamp() < until:
                    deferred.add(task["task_id"])   # the start gate refused it a moment ago: not asked again yet
                    continue
                self._refused_until.pop(task["task_id"], None)
                # Only a task past its frozen deadline can be paused for it; the locking read is for those alone. 
                # never a build's host-made improvement task, which has no work of its own and whose claims renew its window.
                if (self.runtime._clock() >= RunScope.model_validate(task["scope_snapshot"]).deadline
                        and not is_improvement_task(task)):
                    expired = await self._pause_expired(task)
                    if expired is not None:
                        await self._cancel_controlled(expired)
                        continue
                actor = Principal.model_validate(task["principal"])
                async with self.runtime._units(scope_of(actor)) as uow:
                    claims = await self._all_starts(uow, task["task_id"])
                    latest = claims[-1] if claims else None
                    run = None if latest is None or latest["run_id"] is None else await uow.runs.get(latest["run_id"])
                if latest is not None and (latest["status"] == "retired" or latest["reason"] in {'schedule', 'evaluation'}):
                    continue
                if latest is None and (task["source_message"] or {}).get("origin") in ("self-test", "improvement"):
                    # Lane A (D22): the host-made self-test task (hosts/self_test_task.py) has no work of its own. Its
                    # evaluation driver claims each case under it; an "initial" run of the task brief would be claimed by
                    # the host's own worker as the brain and fail, leaving a failed run record for every self-test.
                    # The host-made improvement task likewise: its first claim is the critic's.
                    continue
                if latest is None and task["state"] == "open" and task["spend_limit"] > 0:
                    # (A task with no spend is paused by its claim before capacity is looked at; it is not held back here.)
                    refusal = await self._capacity_refusal(actor, task, capacity)
                    if refusal is not None:
                        self._defer(task, deferred, refusal)
                        continue
                    capacity.pop((task["tenant_id"], actor.subject_id), None)   # this claim takes the slot
                if latest is None or latest["status"] == "pending":
                    claim = await self.claim(actor, task["task_id"]) if latest is None else _claim(latest)
                    await self.runtime._start_task(claim)
                elif run.status.value == "interrupted" and task["auto_resume"]:
                    await self.runtime._request_resume(run.run_id, scope_of(actor), actor,
                                                       task_wake=(task["task_id"], run.generation))
                elif run.status.value == "limit_reached" and latest["context_exhausted_generation"] == run.generation and task["auto_resume"]:
                    claim = await self._next_claim(actor, task["task_id"],
                        request_key="context:" + run.run_id + ":" + str(run.generation), automatic=True)
                    await self.runtime._start_task(claim)
            except Exception as error:
                # Includes unknown COMMIT: only rediscover the same durable row.
                if isinstance(error, StartRefused):   # Out of credits; back off, the pending claim stays
                    self._refused_until[task["task_id"]] = self.runtime._clock().timestamp() + START_REFUSED_BACKOFF_S
                self._defer(task, deferred, type(error).__name__)
        for task_id in set(self._told) - deferred:
            del self._told[task_id]   # woke, or gone: a later deferral is news again
        present = {task["task_id"] for task in candidates}
        for task_id in set(self._refused_until) - present:
            del self._refused_until[task_id]   # gone (done, stopped, deleted): its back-off is not kept (review round 2)
