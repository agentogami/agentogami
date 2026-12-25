"""03.06 atomic admission and outcome (design 7.3 checks 1-7, 7.4, 8.4, 9).

The caller holds the process-local run lock through outcome COMMIT. In-process
follow-up attempts are 03.11; scanner/late-receipt reconciliation remains 03.16.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from agentogami.contracts import (
    Allow, Ask, Cancelled, Cost, Deny, EffectClass, EventDraft, GuardViolation, LimitReached, LimitReason,
    Operation, OperationStatus, OutcomeKind, PolicySpec, PreparedAction, ReservationPurpose,
    RunDeps, RunFence, StateUnavailable, ToolOutcome, ToolSpec,
)
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.operation_rows import insert_operation, transition_operation
from agentogami.kernel.dispatch.prepare import _DeclaredArguments
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import evaluate, scope_of
from agentogami.kernel.policy.evaluation import _evaluate, single_use
from agentogami.kernel.policy.authority import PAUSED, Blocked
from agentogami.kernel.policy.consume import PolicyRefusal, consume, current_requester
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.session_grants import usable
from agentogami.kernel.policy import by_rule, by_word
from agentogami.kernel.state.advisory import (  # total resource contention wait, not per attempt
    BUSY_RETRIES, BUSY_WAIT_S, LockBusy, busy, busy_retry_delay,
)
from agentogami.kernel.state.repositories import OperationRepository


class ResourceBusy(Blocked):
    pass


@dataclass(frozen=True)
class AdmittedAction:
    operation: Operation
    attempt_id: str
    price: Cost | None
    bound_s: float


class Admission:
    def __init__(self, *, units, fence, budget, authority, clock, locks, progress_resume=None,
                 conditional_defaults=None, exact_approval_tools=frozenset(), rule_tools=frozenset(), client_words=None, word_limited=None,
                 _prepared_key=None,
                 _execution_check=None, _self_test_decisions=None, _self_test_word=None):
        self.units, self.fence, self.budget = units, fence, budget
        self.authority, self.clock = authority, clock
        self.locks = locks
        self.progress_resume = progress_resume
        self.conditional_defaults = dict(conditional_defaults or {})
        self.exact_approval_tools = frozenset(exact_approval_tools)
        # The tools a staff rule may approve by code (compose names a built agent's connector and custom-tool writes)
        self.rule_tools = frozenset(rule_tools)
        # {tool: ClientWord}, the actions the client himself lets through (compose reads them from the declarations his build approval
        # binds), and the host's test of whose calls the limits count (a website visitor)
        self.client_words = dict(client_words or {})
        self.word_limited = word_limited
        self._prepared_key = _prepared_key
        self._execution_check = _execution_check
        # WR1: the trusted self-test host's check of a card the self-test decided (None outside a self-test world)
        self._self_test_decisions = _self_test_decisions
        # Its check of a call that goes through on the client's word: the test's own call, to the stand-in only (by_word.choose)
        self._self_test_word = _self_test_word

    def lock(self, run_id):
        lock = self.locks.get(run_id)
        if lock is None:
            lock = self.locks[run_id] = asyncio.Lock()
        return lock

    async def _check_read(self, uow, identity):
        # Ordinary free reads have no budget attempt. Preserve the old no-op
        # when no trusted host barrier is installed; otherwise fence and check
        # before committing the read's permission to execute.
        if self.budget._admission_guard is not None:
            run = await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            await self.budget._check_admission(uow, run)

    async def read_retried(self, deps, unit):
        """`await unit()`, a read's admission in one unit of work. The host's guard in it waits for a client lock, 2 s at
        most; a unit refused busy rolled back and wrote nothing, so it runs again as a whole, by the rule of
        `replay_authorized`: at most `BUSY_RETRIES` times, never once the run's stop is set and never a wait that reaches
        the run's time left; past them the refusal is raised as it was."""
        retry = 0
        while True:
            try:
                return await unit()
            except Exception as error:
                if not busy(error):
                    raise
                retry += 1
                wait = busy_retry_delay(retry)
                if retry > BUSY_RETRIES or deps.stop.is_set() or wait >= await self._time_left(deps):
                    raise
            await asyncio.sleep(wait)

    async def admit(self, deps: RunDeps, prepared: PreparedAction, tool: ToolSpec,
                    check_live: Callable[[], None]) -> AdmittedAction | Ask:
        end = asyncio.get_running_loop().time() + BUSY_WAIT_S
        try:
            while True:
                # A resource retry may outlive a shared stop or sticky guard refusal.
                check_live()
                try:
                    return await self._transaction(deps, prepared, tool,
                        max(0.001, end - asyncio.get_running_loop().time()), check_live)
                except (ResourceBusy, LockBusy, IntegrityError, DBAPIError) as error:
                    constraint = getattr(getattr(getattr(error, "orig", None), "diag", None), "constraint_name", None)
                    state = getattr(getattr(error, "orig", None), "sqlstate", None)
                    if (not isinstance(error, (ResourceBusy, LockBusy))
                            and constraint != "uq_operations_live_resource_key" and state != "55P03"):
                        raise
                    left = end - asyncio.get_running_loop().time()
                    if left <= 0:
                        raise ResourceBusy("resource is busy; retry later") from None
                    await asyncio.sleep(left)
        except StateUnavailable as error:
            if error.commit_unknown:
                # Re-read evidence only. Never turn missing/unreadable evidence into a rollback,
                # reset consumption, invoke the body, or guess a rejected operation.
                try:
                    async with self.units(scope_of(deps.identity.principal)) as uow:
                        await OperationRepository(uow.session, uow.scope).by_call(*prepared.call_key)
                except Exception:
                    pass
            else:
                await self.reject(deps, prepared, "admission store unavailable")
            raise
        except Exception as error:
            # UOW has acknowledged rollback before this separate rejection transaction.
            await self.reject(deps, prepared, str(error) if isinstance(error, PolicyRefusal) else type(error).__name__)
            raise

    async def _transaction(self, deps, prepared, tool, lock_wait_s, check_live):
        identity = deps.identity
        acknowledge = None
        async with self.units(scope_of(identity.principal)) as uow:
            # 1. Run lock first; every other lock follows state.lock_order.
            run = await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            check_live()  # refresh after the database run lock, before consumption/holds/intent
            now = self.clock()
            if run.principal != identity.principal or run.session_id != identity.session_id:
                raise GuardViolation("admission identity differs from the stored run")
            if run.cancel_requested:
                raise Cancelled()
            if now >= run.deadline:
                raise LimitReached(LimitReason.DEADLINE)
            active = run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds())
            if active >= run.scope.limits.active_time_s:
                raise LimitReached(LimitReason.ACTIVE_TIME)
            from agentogami.kernel.dispatch.code_bridge import child_parent
            parent = child_parent(prepared)
            unresolved = await OperationRepository(uow.session, uow.scope).unresolved_writes(run.run_id)
            if any(op_id != parent for op_id in unresolved):
                deps.stop.set("needs_reconciliation")
                raise Blocked("run is blocked pending reconciliation")
            existing = await OperationRepository(uow.session, uow.scope).by_call(*prepared.call_key)
            if existing is not None and (existing.status is not OperationStatus.AWAITING_APPROVAL
                    or existing.op_id != prepared.op_id or existing.digest != prepared.digest
                    or existing.tool_version != tool.version):
                raise PolicyRefusal("operation was already admitted or changed")
            # 2. Stored response, indexed location, exact tool and declared canonical args.
            if parent is None:
                await check_frontier(uow, run.principal, prepared, tool)
            # 3. Current authority and current persisted policy. Callback/parse errors deny.
            requester = await current_requester(self.authority, run.principal, tool)
            revision = await current_revision(uow)  # store errors remain I12, never a policy denial
            await self.budget._check_admission(uow, run)
            try:
                if revision is None:
                    raise PolicyRefusal("no current policy revision")
                decision = _evaluate(identity.model_copy(update={"principal": requester.principal,
                    "policy_revision": revision.revision}), prepared, scope=run.scope, tool=tool,
                    policy=PolicySpec.model_validate(revision.content), conditional_default=self.conditional_defaults.get(tool.name))
            except StateUnavailable:
                raise
            except Exception:
                raise PolicyRefusal("current policy refused admission") from None
            if isinstance(decision, Deny) or not isinstance(decision, (Allow, Ask)):
                raise PolicyRefusal("current policy refused admission")
            check_live()  # current authority/revision reads may also have waited
            if parent is not None and existing is not None:
                raise PolicyRefusal('nested RPC cannot consume an existing approval')
            if parent is not None and isinstance(decision, Ask):
                # A policy change after the initial RPC check cannot consume a
                # grant or approval on the sandbox's behalf. The model must ask
                # separately through the normal persisted frontier.
                return decision
            # 4. An existing approval is required even if policy has since become Allow.
            approval_id = grant_id = chosen = None
            if existing is not None or isinstance(decision, Ask):
                if existing is None:
                    # Expanded tasks need approval of these exact bound facts;
                    # ordinary configured-policy grants keep their existing meaning.
                    exact = single_use(tool, prepared, self.exact_approval_tools)   # The card never offers a grant either
                    if not exact:
                        grant_id = await usable(uow, run, tool, revision, self.authority, self.clock, decision)
                    if grant_id is None and isinstance(decision, Ask) and tool.name in self.client_words:
                        # The client said that this action goes through: past its limits it asks, below, like any other
                        chosen = await by_word.choose(uow, run, prepared, tool, decision, self.client_words[tool.name],
                                                      authority=self.authority, limited=self.word_limited, now=self.clock(),
                                                      self_test=self._self_test_word)
                    if grant_id is None and chosen is None and isinstance(decision, Ask) and tool.name in self.rule_tools:
                        # A staff rule that matches this exact call and has room approves it by code; its row lock
                        # (after the run and the policy lock, before budget rows) serializes calls racing for its last unit.
                        await uow.session.execute(text("SELECT set_config('lock_timeout', :bound, true)"),
                                                  {"bound": f"{max(1, int(lock_wait_s * 1000))}ms"})
                        chosen = await by_rule.choose(uow, run, prepared, tool, decision, authority=self.authority,
                                                      now=self.clock())
                    if grant_id is None and chosen is None:
                        return decision  # commit any grant ending before the ordinary ask
                else:
                    approval_id = await consume(uow, existing, prepared, run, self.authority, self.clock,
                                            decision if isinstance(decision, Ask) else None,
                                            self_test=self._self_test_decisions)
            if run.stop_reason is not None or deps.stop.is_set():
                if (run.stop_reason is not LimitReason.NO_PROGRESS or approval_id is None
                        or existing is None or existing.reason != "no_progress"
                        or self.progress_resume is None):
                    raise LimitReached(run.stop_reason or deps.stop.reason())
                acknowledge = await self.progress_resume(uow, deps, prepared, tool, existing)
            # 5. The unique index closes the race between this read and intent insertion.
            holder = await OperationRepository(uow.session, uow.scope).resource_holder(prepared.resource_key, prepared.op_id)
            if holder == "unknown":
                raise Blocked(PAUSED)   # a card opened before the earlier write lost its outcome; a new call asks nobody (ask_unit)
            if holder is not None:
                raise ResourceBusy("resource is busy; retry later")
            await uow.session.execute(text("SELECT set_config('lock_timeout', :bound, true)"),
                                      {"bound": f"{max(1, int(lock_wait_s * 1000))}ms"})
            # 6. Counted at the frontier already; price is the only new admission charge.
            left = await self.budget.remaining(uow, run.run_id)
            attempt_id = uuid4().hex
            price = None if tool.cost is None else Cost(amount=tool.cost.per_call, currency=left.cost_left.currency)
            if price is not None:
                admitted = await self.budget.admit(uow, attempt_id, self.budget.scope_keys(identity), price,
                    ReservationPurpose.TOOL, fence=RunFence(run_id=run.run_id, generation=identity.generation),
                    segment_id=identity.segment_id)
                from agentogami.kernel.budget import Refused
                if isinstance(admitted, Refused):
                    raise admitted.stop()
            if parent is not None:
                # Durable RPC/parent/task proof is held through the same COMMIT,
                # after any price reservation's shared budget locks.
                await check_frontier(uow, run.principal, prepared, tool)
            # 7. The key is bound only here, never on the unapproved PreparedAction.
            idempotency_key = prepared.op_id
            captured_key = (None if self._prepared_key is None else
                await asyncio.to_thread(self._prepared_key, identity, prepared, tool))
            if captured_key is not None:
                idempotency_key = captured_key
            elif tool.domain_key is not None:
                declared = _DeclaredArguments.for_model(tool.input_model).reconstruct(prepared.model_dump(mode="json")["args"])
                idempotency_key = await asyncio.to_thread(tool.domain_key, declared)
            if not isinstance(idempotency_key, str) or not idempotency_key.strip():
                raise PolicyRefusal("invalid declared idempotency key")
            if existing is None:
                # The giver read was awaited; its old clock value grants no time.
                now = self.clock()
                if now >= run.deadline:
                    raise LimitReached(LimitReason.DEADLINE)
                if run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds()) >= run.scope.limits.active_time_s:
                    raise LimitReached(LimitReason.ACTIVE_TIME)
                if run.lease_expires_at is None or now >= run.lease_expires_at:
                    from agentogami.contracts import StaleGeneration
                    raise StaleGeneration("grant admission lease expired during authority checks")
                operation = await insert_operation(uow, prepared, status=OperationStatus.ADMITTED,
                    grant_id=grant_id, approval_id=None if chosen is None else chosen.approval_id,
                    idempotency_key=idempotency_key, generation=identity.generation, admitted_at=now)
                if chosen is not None:
                    # The rule's approval, decided and consumed, bound to this operation's digest (its foreign key
                    # needs the operation first); a rollback of this unit takes it with the intent.
                    approval_id = await by_rule.record(uow, chosen, prepared, run, decision,
                                                       policy_revision=revision.revision, now=now)
            else:
                operation = await transition_operation(uow, prepared.op_id, (OperationStatus.AWAITING_APPROVAL,),
                    status="admitted", idempotency_key=idempotency_key, generation=identity.generation, admitted_at=now)
                if operation is None:
                    raise PolicyRefusal("operation already admitted")
            for event_type in ("operation.admitted", "operation.attempt"):
                emit(uow, EventDraft(type=event_type, run_id=run.run_id, segment_id=identity.segment_id,
                    op_id=prepared.op_id, attempt_id=attempt_id,
                    payload={"tool": tool.name, "generation": identity.generation,
                             "approval_id": approval_id, "grant_id": grant_id}))
            if self._execution_check is not None:
                await self._execution_check(uow, run, prepared, tool, operation)
            # A stop/refusal during later awaited checks rolls back consumption,
            # reservations and intent together; once COMMIT starts the call is admitted.
            check_live()
            result = AdmittedAction(operation, attempt_id, price, min(tool.timeout_s, left.time_left_s))
        if acknowledge is not None:
            acknowledge()
        return result  # only acknowledged COMMIT grants the caller permission to mint a token

    async def reject(self, deps, prepared, reason):
        async with self.units(scope_of(deps.identity.principal)) as uow:
            # Rejection is a transition too (I9). A stale worker cannot reject the
            # pending approval now owned by the worker that replaced it.
            await self.fence(uow, RunFence(run_id=deps.identity.run_id, generation=deps.identity.generation))
            existing = await OperationRepository(uow.session, uow.scope).by_call(*prepared.call_key)
            if existing is not None:
                changed = await transition_operation(uow, existing.op_id, (OperationStatus.AWAITING_APPROVAL,),
                                                     status="rejected", reason=reason[:500])
                if changed is None:
                    return
            emit(uow, EventDraft(type="operation.rejected", run_id=deps.identity.run_id,
                segment_id=deps.identity.segment_id, op_id=None if existing is None else existing.op_id,
                attempt_id=None, payload={"tool": prepared.tool, "tool_call_id": prepared.call_key[1], "reason": reason[:500]}))

    async def followup(self, *args, failure=None):
        # Keep database-backed follow-up admission behind the same injected
        # service as first admission; the public capability stays driver-free.
        from agentogami.kernel.dispatch.followup import resolve_uncertain
        return await resolve_uncertain(self, *args, failure=failure)

    async def replay_authorized(self, deps, operation, prepared, tool) -> bool:
        """7.5: authorization to disclose a committed result grants no execution.

        Root decision 2026-10-22, see D-row: the unit takes the policy lock
        (`current_revision`, bounded by 's 2 s). A busy refusal rolled the read-only unit back, so it runs again
        as a whole, as the gateway's admission does: at most `BUSY_RETRIES` after `busy_retry_delay`, never once the
        run's stop signal is set (before or after the wait) and never a wait that reaches the run's time left (re-look
        M-5); past them `StateUnavailable(commit_unknown=False)` (the run is interrupted and recovered), never a
        raw store error that fails a run which only replays a stored result."""
        retry = 0
        while True:
            try:
                return await self._replay_authorized(deps, operation, prepared, tool)
            except Exception as error:
                if not busy(error):
                    raise
                retry += 1
                wait = busy_retry_delay(retry)
                if retry > BUSY_RETRIES or deps.stop.is_set() or wait >= await self._time_left(deps):
                    raise StateUnavailable(commit_unknown=False) from error
            await asyncio.sleep(wait)
            if deps.stop.is_set():
                raise StateUnavailable(commit_unknown=False)

    async def _time_left(self, deps) -> float:
        """The run's time left now (`Budget.remaining`, a plain read in a unit of its own, as the gateway's)."""
        async with self.units(scope_of(deps.identity.principal)) as uow:
            return (await self.budget.remaining(uow, deps.identity.run_id)).time_left_s

    async def _replay_authorized(self, deps, operation, prepared, tool) -> bool:
        async with self.units(scope_of(deps.identity.principal)) as uow:
            run = await self.fence(uow, RunFence(run_id=deps.identity.run_id, generation=deps.identity.generation))
            current = await OperationRepository(uow.session, uow.scope).by_call(*prepared.call_key)
            if (current != operation or run.principal != deps.identity.principal
                    or run.session_id != deps.identity.session_id):
                return False
            await check_frontier(uow, run.principal, prepared, tool)
            try:
                requester = await current_requester(self.authority, run.principal, tool)
            except PolicyRefusal:
                return False
            revision = await current_revision(uow)
            if revision is None:
                return False
            decision = _evaluate(deps.identity.model_copy(update={"principal": requester.principal,
                "policy_revision": revision.revision}), prepared, scope=run.scope, tool=tool,
                policy=PolicySpec.model_validate(revision.content), conditional_default=self.conditional_defaults.get(tool.name))
            return isinstance(decision, (Allow, Ask))

    async def read_resend(self, *args):
        # 04.14 shares this injected database service; importing it from the
        # public capability would make agentogami.api reach SQLAlchemy.
        from agentogami.kernel.dispatch.mcp_read import admit_read_resend
        return await admit_read_resend(self, *args)

    async def outcome(self, deps, admission: AdmittedAction, outcome: ToolOutcome, receipt, *, settlements=None,
                      _continuation=False):
        from agentogami.kernel.dispatch.outcomes import record_outcome
        return await record_outcome(self, deps, admission, outcome, receipt, settlements=settlements,
                                    _continuation=_continuation)
