"""The `artifacts` row insert (work item 02.12; state-events.md section 4, the single-writer map:
dispatch writes `artifacts`; design section 8.1 L787 and section 10.1 L1003; as amended by
).

The bytes come first: the store's `put` returns a `BlobRef`, and only a `BlobRef` makes a row, so no
row can name bytes that were never stored. This module writes the row and nothing else. It never
writes, rereads or regenerates the bytes (the operation's outcome, then the bytes, then the
row, then the presentation), and it emits no event: `artifact.stored` is emitted by the spill that calls it
(`artifact_spill.ArtifactSpill`, 02.75), in the same unit of work.
"""

from __future__ import annotations

import uuid

from sqlalchemy import insert

from agentogami.contracts import Artifact, BlobRef
from agentogami.kernel.state import SqlUnitOfWork, tables



# (L188-219: save the bytes under a random key, L204, then create the row that names them, L219), with changes:
# the row takes the store's `BlobRef` instead of the bytes, so it cannot come first, and it is written
# in the caller's unit of work and tenancy.
async def insert_artifact(
    uow: SqlUnitOfWork,
    ref: BlobRef,
    *,
    media_type: str,
    data_class: str,
    owner: str,
    run_id: str | None,
    tool_call_id: str | None,
) -> Artifact:
    """Insert the `artifacts` row for the bytes `ref` names, in `uow`'s transaction and tenancy, and
    return it as the contract's `Artifact`. It commits with `uow`.

    Raises `TypeError` for anything but a `BlobRef`, and `ValueError` for a system scope: a row belongs
    to one tenant. Fields the `Artifact` record refuses fail the unit of work, which rolls the row back.
    """
    if not isinstance(ref, BlobRef):
        raise TypeError(
            f"an artifacts row takes the BlobRef the store's put returned, not {type(ref).__name__}: "
            "the bytes come before the row"
        )
    ref = BlobRef.model_validate(ref)  # revalidated: a ref built without validation is checked here
    scope = uow.scope
    if scope.tenant_id is None:
        raise ValueError("an artifacts row belongs to one tenant: a system scope writes none")
    artifacts = tables.artifacts
    inserted = await uow.session.execute(
        insert(artifacts)
        .values(
            client_id=scope.client_id,
            tenant_id=scope.tenant_id,
            artifact_id=uuid.uuid4().hex,
            name=ref.name,
            sha256=ref.sha256,
            size=ref.size,
            media_type=media_type,
            data_class=data_class,
            owner=owner,
            run_id=run_id,
            tool_call_id=tool_call_id,
        )
        .returning(*artifacts.c)
    )
    return Artifact.model_validate(dict(inserted.mappings().one()))
