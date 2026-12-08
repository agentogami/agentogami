"""04.51 trusted recovery assembly; no execution tools or backend are enabled.

The host supplies a configured backend factory. Every recovery gets a fresh
principal/run/generation-bound journal; neither op_id nor a sandbox grants scope.
"""
from agentogami.capabilities.exec.journal import ExecutionJournal
from agentogami.contracts import OutcomeKind, ToolOutcome
from agentogami.kernel.dispatch.capability import _clean


class ExecutionRecovery:
    def __init__(self, units, *, fence, clock, backend):
        self.units, self.fence, self.clock, self.backend = units, fence, clock, backend

    async def interrupted_child(self, uow, run, operation):
        from agentogami.capabilities.exec.rpc import interrupted_child
        return await interrupted_child(uow, run, operation)

    async def __call__(self, run, operation):
        journal = ExecutionJournal(self.units, principal=run.principal, run_id=run.run_id,
            generation=run.generation, clock=self.clock, recovery_fence=self.fence)
        state, result = await self.backend(journal)._recover(operation.op_id)
        # Revalidate after any backend I/O, before handing evidence to dispatch.
        await journal.recovery_observe(operation.op_id)
        if state == "absent" and operation.tool != 'install_packages':
            return ToolOutcome.no_effect_failure(model_result="Command interrupted before launch intent committed")
        if result is not None:
            result = result.model_copy(update={"stdout_excerpt": _clean(result.stdout_excerpt),
                "stderr_excerpt": _clean(result.stderr_excerpt)})
            receipt = result.model_dump(mode="json")
            # Review M5: a recovered result says what limit it hit in the same words as a live one (kernel/dispatch/execution.py).
            from agentogami.kernel.dispatch.execution import limit_note
            note = limit_note(result)
            return ToolOutcome.success(receipt=receipt, model_result=receipt if note is None else {**receipt, "note": note})
        # DECISION-NEEDED: a workbench run (RF-19: network none, no credentials) that began and left no result stays UNCERTAIN,
        # as every run does; BRAIN-WORKBENCH-DESIGN.md §5.6 wanted "not applied". Not provable from the code: the launch
        # intent commits before the container exists, and a paused launcher can create it after recovery found nothing
        # (tests/kernel/runtime/test_execution_journal.py ::test_execution_journal_paused_launcher_after_begun_cannot_be_resolved_
        # not_applied), and output promotion (hosts/sandbox_outputs.py promote) commits files before the journal's finish. A
        # narrow rule needs recovery to own the container name first (so no late launch can start) and to prove no promotion
        # and no bridge child call (CodeRequests records each first) — see docs/use-cases/BRAIN-WORKBENCH-DESIGN.md §5.6.
        return ToolOutcome(kind=OutcomeKind.UNCERTAIN, receipt=None, model_result=None,
            artifact_refs=(), usage=None)
