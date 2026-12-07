"""Dispatch's durable citation writer (04.31; design sections 7.3, 7.8, 10.1).

FencedAudit.write's transaction shape: principal scope, run fence first, outbox
emit, commit. Capabilities receive only cite(source_id, source), never this writer.
"""

from dataclasses import dataclass

from agentogami.contracts import AuthorizedAction, EventDraft, EventType, RunFence, RunIdentity
from agentogami.kernel.dispatch.artifact_spill import RunFencePort
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory


@dataclass(frozen=True)
class FencedCitations:
    units: SqlUnitOfWorkFactory
    fence: RunFencePort

    async def write(self, identity: RunIdentity, action: AuthorizedAction, source_id: str, source: str) -> None:
        async with self.units(scope_of(identity.principal)) as uow:
            await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            emit(uow, EventDraft(
                type=EventType.CITATION_EMITTED, run_id=identity.run_id, segment_id=identity.segment_id,
                op_id=None, attempt_id=None,
                payload={"source_id": source_id, "source": source, "tool": action.prepared.tool,
                         "tool_call_id": action.prepared.call_key[1]},
            ))
