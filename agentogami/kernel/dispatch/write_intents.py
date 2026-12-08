"""item 10 S3: dispatch's private pending-write ownership (`artifact_write_intents`, migration 0030).

An owned blob write is three steps, and this module holds dispatch's two row writes of them:

1. `insert_intent` commits the immutable `pending` row (generated `intent_id`, the exact human owner, the run's
   verified workspace origin or NULL when unproved, the allocated final and temporary names and the expected
   sha256/size) in a unit that took the run fence first, so the final workspace lifecycle guard is checked at
   its COMMIT. The caller writes no byte until that unit has committed. An unknown COMMIT leaves the caller
   unable to write: it never retries or allocates a second name, and the row (if it landed) stays custody.
2. The trusted host performs exactly that plan inside the workspace writer (`OwnedWritePort.write`).
3. `publish_intent` marks that same row `published`, matching every immutable field, in the unit that commits
   the business metadata (the `artifacts` row) under the same fence and lifecycle guard.

A row is never a published `Artifact`, has no payload, filename, MIME text or caller key, and is never deleted
here: pending and published rows stay in the artifact reference census (`intent_names`, joined by
`hosts.task_artifacts.task_artifact_names`) until the workspace custodian removes the exact blob it names.

"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import Text, any_, bindparam, func, insert, select, union, update
from sqlalchemy.dialects.postgresql import ARRAY

from agentogami.contracts import BlobRef, GuardViolation, Scope
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import SqlUnitOfWork, tables

_FINAL = re.compile(r"[0-9a-f]{32}")
_TEMP = re.compile(r"\.tmp_[0-9a-f]{32}\.tmp")
_SHA256 = re.compile(r"[0-9a-f]{64}")
PENDING, PUBLISHED = "pending", "published"


@dataclass(frozen=True, slots=True)
class WriteIntent:
    """One committed plan: its generated identity, the reserved names and the exact expected content."""

    intent_id: str
    blob_name: str
    temporary_name: str
    sha256: str
    size: int

    def __post_init__(self) -> None:
        if (not isinstance(self.intent_id, str) or _FINAL.fullmatch(self.intent_id) is None
                or not isinstance(self.blob_name, str) or _FINAL.fullmatch(self.blob_name) is None
                or not isinstance(self.temporary_name, str) or _TEMP.fullmatch(self.temporary_name) is None
                or not isinstance(self.sha256, str) or _SHA256.fullmatch(self.sha256) is None
                or type(self.size) is not int or self.size < 0):
            raise GuardViolation("an artifact write intent names only planned names and exact content")

    @property
    def ref(self) -> BlobRef:
        return BlobRef(name=self.blob_name, sha256=self.sha256, size=self.size)


class OwnedWritePort(Protocol):
    """The trusted host's owned write path (`hosts.task_artifacts.OwnedArtifactWrites`); never model code.

    `plan` allocates without filesystem writes. `write` performs exactly `intent` inside the workspace OS writer
    of `workspace` (none when the origin is unproved), in one drained worker thread, and returns its ref."""

    async def plan(self, scope: Scope, data: bytes) -> Any: ...

    async def write(self, scope: Scope, workspace: WorkspaceAttribution | None, intent: WriteIntent,
                    data: bytes) -> BlobRef: ...


def new_intent(planned: Any) -> WriteIntent:
    """A new intent identity for the store's allocation-only plan (its names, sha256 and size)."""
    return WriteIntent(intent_id=uuid.uuid4().hex, blob_name=planned.blob_name,
                       temporary_name=planned.temporary_name, sha256=planned.sha256, size=planned.size)


def _origin(uow: SqlUnitOfWork, workspace: WorkspaceAttribution | None) -> tuple[str | None, str | None]:
    if workspace is None:
        return None, None  # unproved attribution: recorded as such, never a deletion exemption
    if not isinstance(workspace, WorkspaceAttribution):
        raise GuardViolation("an artifact write origin is the run's verified workspace attribution")
    workspace = WorkspaceAttribution.model_validate(workspace.model_dump())
    if (workspace.client_id, workspace.tenant_id) != (uow.scope.client_id, uow.scope.tenant_id):
        raise GuardViolation("an artifact write origin is outside the unit's scope")
    if workspace.kind != "user":
        raise GuardViolation("an artifact write origin requires its human owner")
    return workspace.workspace_id, workspace.subject_id


async def insert_intent(uow: SqlUnitOfWork, intent: WriteIntent, *, owner_subject_id: str,
                        workspace: WorkspaceAttribution | None, run_id: str | None,
                        session_digest: str | None = None) -> None:
    """Insert `intent` as `pending` in `uow` (one tenant). The caller took the run fence first in this unit, so
    the workspace lifecycle guard runs at its COMMIT; no byte may be written before that COMMIT returns."""
    if not isinstance(intent, WriteIntent):
        raise TypeError(f"insert_intent takes a WriteIntent, not {type(intent).__name__}")
    if uow.scope.tenant_id is None:
        raise ValueError("an artifact write intent belongs to one tenant: a system scope writes none")
    if not isinstance(owner_subject_id, str) or not owner_subject_id:
        raise GuardViolation("an artifact write intent names its exact owner")
    workspace_id, workspace_owner = _origin(uow, workspace)
    await uow.session.execute(insert(tables.artifact_write_intents).values(
        client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id, intent_id=intent.intent_id,
        owner_subject_id=owner_subject_id, workspace_id=workspace_id, workspace_owner_subject_id=workspace_owner,
        run_id=run_id, session_digest=session_digest, blob_name=intent.blob_name,
        temporary_name=intent.temporary_name, sha256=intent.sha256, size=intent.size, state=PENDING))


async def publish_intent(uow: SqlUnitOfWork, intent: WriteIntent, *, workspace: WorkspaceAttribution | None,
                         run_id: str | None) -> None:
    """Mark exactly `intent` published in `uow`, the unit that commits its metadata. Every immutable field must
    match the pending row; anything else (missing, foreign, already published, changed) is refused."""
    if not isinstance(intent, WriteIntent):
        raise TypeError(f"publish_intent takes a WriteIntent, not {type(intent).__name__}")
    workspace_id, workspace_owner = _origin(uow, workspace)
    table = tables.artifact_write_intents
    published = await uow.session.execute(update(table).where(
        table.c.client_id == uow.scope.client_id, table.c.tenant_id == uow.scope.tenant_id,
        table.c.intent_id == intent.intent_id, table.c.blob_name == intent.blob_name,
        table.c.temporary_name == intent.temporary_name, table.c.sha256 == intent.sha256,
        table.c.size == intent.size, table.c.state == PENDING,
        table.c.workspace_id.is_(None) if workspace_id is None else table.c.workspace_id == workspace_id,
        (table.c.workspace_owner_subject_id.is_(None) if workspace_owner is None
         else table.c.workspace_owner_subject_id == workspace_owner),
        table.c.run_id.is_(None) if run_id is None else table.c.run_id == run_id,
    ).values(state=PUBLISHED, published_at=func.now()))
    if published.rowcount != 1:
        raise GuardViolation("the artifact write intent is not this exact pending plan")


async def intent_names(uow: SqlUnitOfWork, names: list[str]) -> set[str]:
    """Of `names`, those a pending or published intent of the unit's client reserves (final or temporary)."""
    if not names:
        return set()
    table = tables.artifact_write_intents
    wanted = bindparam("names", list(names), type_=ARRAY(Text))
    query = union(
        select(table.c.blob_name.label("name")).where(table.c.client_id == uow.scope.client_id,
                                                      table.c.blob_name == any_(wanted)),
        select(table.c.temporary_name.label("name")).where(table.c.client_id == uow.scope.client_id,
                                                           table.c.temporary_name == any_(wanted)))
    return set((await uow.session.execute(query)).scalars())


__all__ = ["OwnedWritePort", "WriteIntent", "insert_intent", "intent_names", "new_intent", "publish_intent"]
