"""03.16: one recovered-generation cycle through the existing failure matrix.

reference@bc909070 AgentRunRepository.reap_stale_run supplies the scoped locked scan;
its blanket failure/run terminalization is rejected. No transaction spans I/O.
The existing session advisory lock serializes scanners; acknowledged attempt
events additionally prevent replay after lock loss or a lost COMMIT reply.
"""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from sqlalchemy import select

from agentogami.contracts import (
    Cost, EffectClass, GuardViolation, Operation, OutcomeKind, PreparedAction,
    RunFence, Scope, SpecRejected, StaleGeneration, ToolOutcome,
)
from agentogami.kernel.dispatch.admission import Admission, AdmittedAction
from agentogami.kernel.dispatch.bounds import _consume_abandoned
from agentogami.kernel.dispatch.cancellation import (
    CallCancellation, call_cancellation, cancellation_reader, retain_completion,
)
from agentogami.kernel.dispatch.contained import settle_contained
from agentogami.kernel.dispatch.followup import resolve_uncertain
from agentogami.kernel.dispatch.receipt import bounded_receipt
from agentogami.kernel.dispatch.resolution import OperatorQueue
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import advisory_lock
from agentogami.kernel.state.repositories import OperationRepository, in_scope


@asynccontextmanager
async def _binding_or_none(bind, quarantined, *args):
    """`bind(*args)`'s binding, or `None` when the run is `quarantined`: its pinned spec did not assemble on this build
    (`SpecRejected` on entering only: a refusal raised in the block's body is not caught here). Any other run's refusal
    propagates (review F2 of P113): its lookup-able write is never silently given up."""
    stack = AsyncExitStack()
    try:
        binding = await stack.enter_async_context(bind(*args))
    except SpecRejected:
        if not quarantined:
            raise
        yield None
        return
    async with stack:
        yield binding


@asynccontextmanager
async def _no_binding():
    yield None


class OperationRecovery(OperatorQueue):
    def __init__(self, units, client_id, *, authority, bind, fence, deps, budget, spec_ref, clock,
                 _run_spec_resolver=None, _execution_recovery=None, _quarantined=None):
        super().__init__(units, authority, clock=clock)
        self.units, self.client_id, self.bind, self.fence = units, client_id, bind, fence
        self.deps, self.budget, self.spec_ref, self.clock = deps, budget, spec_ref, clock
        self._run_spec_resolver = _run_spec_resolver
        self._execution_recovery = _execution_recovery
        # The host's predicate on a run's spec hash, true only for a hash it quarantined at startup (its pinned spec
        # did not resolve or compose). Only such a run's admitted write is recorded `unknown` with no binding.
        self._quarantined = _quarantined or (lambda digest: False)

    async def reconcile_admitted(self, run_id: str) -> tuple[str, ...]:
        # The scanner's waiter may leave, but admitted I/O still owns its result,
        # receipt and advisory lock. Reuse 03.13's cooperative cancellation scope.
        signal = CallCancellation()
        signal.admitted = True  # this cycle only handles already admitted operations
        with call_cancellation(signal):
            task = asyncio.create_task(self._cycle(run_id))
        retain_completion(task)
        task.add_done_callback(_consume_abandoned)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            signal.request()
            raise

    async def _cycle(self, run_id):
        async with advisory_lock(self.units, f"operation-recovery:{self.client_id}:{run_id}") as owned:
            if not owned:
                raise StaleGeneration("another reconciler owns this run")
            async with self.units(Scope.system(self.client_id)) as uow:
                run = await uow.runs.get(run_id)
            scope = scope_of(run.principal)
            async with self.units(scope) as uow:
                run = await self.fence(uow, RunFence(run_id=run_id, generation=run.generation))
                rows = (await uow.session.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id,
                    ((tables.operations.c.status == "admitted") |
                     ((tables.operations.c.status == "unknown") &
                      (tables.operations.c.reason == "partial_operation"))),
                    *in_scope(tables.operations, scope),
                ).order_by(tables.operations.c.op_id))).mappings().all()
            for row in rows:
                await self._operation(run, Operation.model_validate(dict(row)))
            async with self.units(scope) as uow:
                return await OperationRepository(uow.session, scope).unresolved_writes(run_id)

    async def _operation(self, run, operation):
        if operation.generation is None or operation.generation >= run.generation:
            raise StaleGeneration("operation has not been fenced by recovery")
        scope = scope_of(run.principal)
        async with self.units(scope) as uow:
            await self.fence(uow, RunFence(run_id=run.run_id, generation=run.generation))
            spec_ref = self.spec_ref
            quarantined = self._quarantined(run.spec_hash)
            if self._run_spec_resolver is not None:
                try:
                    spec_ref = await self._run_spec_resolver(uow, run)
                except SpecRejected:
                    # Review F1 of P113: a quarantined run whose snapshot no longer validates has no binding at all; it
                    # is recorded like one that does not compose (below), not refused on every scanner pass for ever.
                    if not quarantined:
                        raise
                    spec_ref = None
            if spec_ref is not None and (spec_ref.client_id, spec_ref.spec_hash) != (run.client_id, run.spec_hash):
                raise GuardViolation("recovery has no matching pinned run spec")
            current = await OperationRepository(uow.session, scope).get(operation.op_id)
            if current.status.value != "admitted" and not (
                    current.status.value == "unknown" and current.reason == "partial_operation"):
                return  # an old worker's real receipt won the run-row lock
            # The private RPC writer can authenticate a durable interrupted
            # child after its live ticket is gone. This permits only UNKNOWN
            # recording below: no binding, frontier, attempt or connector call.
            child_check = getattr(self._execution_recovery, 'interrupted_child', None)
            interrupted_child = (child_check is not None
                and operation.effect in (EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE)
                and await child_check(uow, run, current))
            events = tables.outbox_events
            original = (await uow.session.execute(select(events).where(
                events.c.type == "operation.attempt", events.c.op_id == operation.op_id,
                *in_scope(events, scope),
            ).order_by(events.c.seq).limit(1))).mappings().one()
            reservation = (await uow.session.execute(select(tables.reservations).where(
                tables.reservations.c.attempt_id == original["attempt_id"],
                *in_scope(tables.reservations, scope),
            ))).mappings().first()
        deps = self.deps(run, original["segment_id"])
        service = Admission(units=self.units, fence=self.fence, budget=self.budget,
                            authority=None, clock=self.clock, locks={})
        service._recovery_generation = run.generation
        service._acknowledged_recovery = set()
        price = None if reservation is None else Cost(amount=reservation["bound"], currency=reservation["currency"])
        admitted = AdmittedAction(operation, original["attempt_id"], price, 0.0)
        partial = (operation.model_dump(mode="json")["receipt"]["destination"]
                   if operation.reason == "partial_operation" and operation.receipt is not None else None)
        uncertain = ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=partial, model_result=None,
                                artifact_refs=(), usage=None)
        outcome, settlements = uncertain, [(admitted, uncertain)]
        if operation.effect is EffectClass.READ:
            outcome = ToolOutcome.no_effect_failure(model_result="Approved read interrupted; a new call needs approval")
        elif operation.effect is EffectClass.EXECUTE and self._execution_recovery is not None:
            outcome = await self._execution_recovery(run, operation)
            if not isinstance(outcome, ToolOutcome):
                raise GuardViolation("execution recovery returned no governed outcome")
            settlements = [(admitted, outcome)]
            # Private trusted evidence, checked again under the run lock during
            # outcome COMMIT. It grants no new attempt or execution permission.
            service._execution_evidence = (operation.op_id, outcome.kind, bounded_receipt(outcome))
        elif not interrupted_child and operation.effect in (EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE):
            prepared = PreparedAction(op_id=operation.op_id, call_key=(operation.run_id, operation.tool_call_id),
                tool=operation.tool, tool_version=operation.tool_version, effect=operation.effect,
                args=operation.args, resource_key=operation.resource_key, preconditions=operation.preconditions,
                description=operation.description, digest=operation.digest)
            async with (_binding_or_none(self.bind, quarantined, spec_ref, run, operation, deps) if spec_ref is not None
                        else _no_binding()) as binding:
                # root decision 2026-10-22, see a run whose pinned spec this build cannot assemble (P113's quarantine)
                # has no binding. Its admitted write is recorded `unknown` as it stands: no lookup, no resend (I7); the
                # run then ends `needs_reconciliation` and a person resolves the write.
                if binding is not None:
                    service.authority = binding.kernel.admission.authority
                    def check_live():
                        binding.kernel._ledger.check(binding.ctx.run_id)
                        if deps.stop.is_set() or cancellation_reader()():
                            from agentogami.contracts import Cancelled
                            raise Cancelled()
                    async def invoke(attempt):
                        return await binding.invoke(prepared, deps, attempt)
                    async def observe(attempt):
                        return await binding.observe(prepared, deps, attempt)
                    outcome, settlements, propagated = await resolve_uncertain(service, deps, prepared,
                        binding.spec, admitted, uncertain, invoke, observe, check_live)
                    if propagated is not None:
                        # Keep the acknowledged attempt evidence even when a caller is cancelled.
                        await service.outcome(deps, admitted, outcome, bounded_receipt(outcome), settlements=settlements)
                        raise propagated
                    # A contained tool whose worker died and whose lookup cannot tell is a failed call, not an unknown
                    # write that blocks its resource until a person resolves it
                    outcome = settle_contained(binding.spec, outcome)
        await service.outcome(deps, admitted, outcome, bounded_receipt(outcome), settlements=settlements)
