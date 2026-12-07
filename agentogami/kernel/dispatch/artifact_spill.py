"""The spill writer (work item 02.75; design §7.3 step 8, §10.1 L1003, I9; as amended by ):
`ArtifactSpill`, the `spill.SpillWriter` compose builds from the artifact store and runtime's run fence the
host gives it.

It stores a spilled result: the store's `put` first, then the `artifacts` row (`artifacts.insert_artifact`,
02.12) and its `artifact.stored` event (events' `emit`, 02.20) in a unit of work of its own that runtime's run
fence opens, and the artifact's ID once that row has committed. `artifacts.py` writes the row and nothing
else, so the store's call and the event live here. Not imported by the package (`__init__.py`): it reaches
the database, and `agentogami.api` imports dispatch, and what a client imports loads no SQLAlchemy.

With the host's owned write port (`writes`, `write_intents.OwnedWritePort`) the bytes no
longer come first. The plan is allocated without a file; the `artifact_write_intents` row commits under the
run fence and the final workspace lifecycle guard; only then does the host write exactly that plan inside the
workspace OS writer; the `artifacts` row, the intent's publication and the event commit together last. Without
`writes` (a custom store, a kernel-only composition) the original bytes-first path remains, and its bytes are
unattributed: such a deployment cannot claim complete workspace erasure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from agentogami.contracts import ArtifactStore, EventDraft, EventType, GuardViolation, RunDeps, RunFence
from agentogami.kernel.dispatch.artifacts import insert_artifact
from agentogami.kernel.dispatch.write_intents import OwnedWritePort, insert_intent, new_intent, publish_intent
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.workspace_publication import read_origin
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory

# The `artifacts` row's retention class for a spilled tool result (contracts `Artifact.data_class`).
TOOL_RESULT = "tool_result"


class RunFencePort(Protocol):
    """Runtime's run fence (`Runtime.fence`, 02.31), as dispatch takes it: a port, like budget
    (`bounds.BudgetPort`), never an import of a component beside dispatch (the package docstring). Budget's
    `RunFenceCheck` is the same port. It returns the run in the unit's scope with its `runs` row locked,
    raises `NotFound` when there is none, and `StaleGeneration` when the run is no longer at the fence's
    generation."""

    async def __call__(self, uow: SqlUnitOfWork, fence: RunFence) -> Any: ...



# the bytes under a random key, L204, then the row that names them, L219) and hermes-agent@0a374d167
# tools/tool_result_storage.py:maybe_persist_tool_result (L293-334: persist, then return the block that
# names what was persisted), with changes: the row commits in a unit of work of its own, fenced first like
# every dispatch write (I9; budget's `admit` takes the same fence first), and only the committed row's ID
# is returned (as amended by the bytes, then the row, then the presentation).
@dataclass(frozen=True)
class ArtifactSpill:
    """Stores a spilled result (`spill.SpillWriter`): `store` holds the bytes, `units` is state's
    unit-of-work factory and `fence` runtime's run fence (`RunFencePort`)."""

    store: ArtifactStore
    units: SqlUnitOfWorkFactory
    fence: RunFencePort
    writes: OwnedWritePort | None = None

    async def write(self, deps: RunDeps, *, tool_call_id: str, data: bytes, media_type: str) -> str:
        """Store `data`, the result of call `tool_call_id` of the run `deps` names, and return the ID of
        the `artifacts` row that names it, once that row has committed.

        1. `put` stores the bytes under a new random name, in the run's principal's scope.
        2. A unit of work of its own, in that scope, fences the run first (the `runs` row is its first
           lock), then inserts the row (data class `tool_result`, owned by the principal's subject) and
           emits `artifact.stored` for it (the run and its segment; the artifact's ID, the call's, the
           content's sha256 and size, its media type and its data class: the row's own fields), and commits.
           The event is queued in the unit and flushed with it, so it commits with the row and rolls back
           with it. A stale worker's fence raises `StaleGeneration` and writes no row and no event.
        A failure after step 1 leaves the bytes with no row: the store's sweep collects them
        (`collect_unreferenced`) once they are older than its grace period.

        With `writes` step 1 is three: the allocation-only plan, the committed pending intent (fenced,
        lifecycle-guarded; a refusal or unknown COMMIT raises before any byte and is never retried), and the
        host's exact write inside the workspace writer. Step 2 also publishes that exact intent. A failure
        after the intent leaves it pending with no, or exactly the planned, bytes; the reference census keeps
        both names, so the sweep never collects them."""
        identity = deps.identity
        principal = identity.principal
        scope = scope_of(principal)
        fence = RunFence(run_id=identity.run_id, generation=identity.generation)
        intent = workspace = None
        if self.writes is None:
            ref = await self.store.put(scope, data, media_type)
        else:
            # Allocation only, then the intent commits under the fence and the final lifecycle guard.
            intent = new_intent(await self.writes.plan(scope, data))
            async with self.units(scope) as uow:
                await self.fence(uow, fence)  # the runs row first; it stages the origin's lifecycle guard
                workspace = await read_origin(uow, identity.run_id)
                await insert_intent(uow, intent, owner_subject_id=principal.subject_id, workspace=workspace,
                                    run_id=identity.run_id)
            # Committed: only now may a byte exist. An exception here keeps the pending intent as custody.
            ref = await self.writes.write(scope, workspace, intent, data)
            if ref != intent.ref:
                raise GuardViolation("the owned write returned another blob than its intent planned")
        async with self.units(scope) as uow:
            await self.fence(uow, fence)
            if intent is not None:
                if await read_origin(uow, identity.run_id) != workspace:
                    raise GuardViolation("the run's workspace origin changed during its owned write")
                await publish_intent(uow, intent, workspace=workspace, run_id=identity.run_id)
            row = await insert_artifact(
                uow,
                ref,
                media_type=media_type,
                data_class=TOOL_RESULT,
                owner=principal.subject_id,
                run_id=identity.run_id,
                tool_call_id=tool_call_id,
            )
            
            # writes what it reports, design section 7.8 L758), with the payload of the row just written.
            emit(uow, EventDraft(
                type=EventType.ARTIFACT_STORED,
                run_id=identity.run_id,
                segment_id=identity.segment_id,
                op_id=None,
                attempt_id=None,
                payload={
                    "artifact_id": row.artifact_id,
                    "tool_call_id": row.tool_call_id,
                    "sha256": row.sha256,
                    "size": row.size,
                    "media_type": row.media_type,
                    "data_class": row.data_class,
                },
            ))
        return row.artifact_id
