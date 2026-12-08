"""The before-call audit's unit (work item 02.73; design §7.3 step 7, READ column, L644; spec 02 dispatch-policy §4,
"Read audit" and `outbox_events`; I9): `FencedAudit`, the capability's `AuditWriter`, which compose builds from
state's unit-of-work factory and runtime's run fence, as it builds the spill (`artifact_spill.ArtifactSpill`, 02.75).

A READ declared `audit: before_call` has its `ReadAudit` committed before the call: one `tool.audited` event (the
`ReadAudit` in JSON mode, as runtime's checkpoint emits a queued one, 02.32) in a unit of work of its own that the run
fence opens first, so a stale worker writes nothing. Not imported by the package (`__init__.py`): it reaches the
database, and `agentogami.api` imports dispatch, and what a client imports loads no SQLAlchemy.
"""

from __future__ import annotations

from dataclasses import dataclass

from agentogami.contracts import EventDraft, EventType, ReadAudit, RunDeps, RunFence
from agentogami.kernel.dispatch.artifact_spill import RunFencePort
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory



# row locked first, `_get_run_for_update`, an unknown run raises, then the tool's started row, committed before the
# tool body runs), with changes: the row is the `tool.audited` event, the lock is runtime's run fence at the worker's
# generation (I9: a stale worker raises `StaleGeneration`; an unknown run `NotFound`), and a call ID that comes back
# is not deduplicated here (a call key is answered once per run: 02.32's `message_tool_calls`). The unit's shape is
# agentogami kernel/dispatch/artifact_spill.py:ArtifactSpill.write's (02.75): fence, write, `emit`, commit.
@dataclass(frozen=True)
class FencedAudit:
    """Commits a `before_call` read's audit (the capability's `AuditWriter`): `units` is state's unit-of-work
    factory and `fence` runtime's run fence (`artifact_spill.RunFencePort`)."""

    units: SqlUnitOfWorkFactory
    fence: RunFencePort

    async def write(self, deps: RunDeps, audit: ReadAudit) -> None:
        """Commits `audit`, of the run `deps` names, before its call: a unit of work in the run's principal's scope
        fences the run first (the `runs` row is its first lock), emits one `tool.audited` for the run's segment
        with the `ReadAudit` in JSON mode as its payload, and commits. The event is queued in the unit and flushed
        with it. A stale worker's fence raises `StaleGeneration` and writes nothing."""
        identity = deps.identity
        async with self.units(scope_of(identity.principal)) as uow:
            await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            emit(uow, EventDraft(
                type=EventType.TOOL_AUDITED,
                run_id=identity.run_id,
                segment_id=identity.segment_id,
                op_id=None,
                attempt_id=None,
                payload=audit.model_dump(mode="json"),
            ))
