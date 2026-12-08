"""04.96: the quality capability's own row writes for one private source capture.

The cap_quality schema has one writer (capabilities/quality). The host helper
hosts/quality_source_captures.py keeps every fence (live READ, run, policy, owner)
and calls these two statements on the connection it already owns.
"""
from sqlalchemy.dialects.postgresql import insert

from .tables import source_captures, workspaces


async def ensure_workspace(uow, *, client_id, tenant_id, workspace_id, owner_subject_id):
    await uow.session.execute(insert(workspaces).values(client_id=client_id, tenant_id=tenant_id,
        workspace_id=workspace_id, owner_subject_id=owner_subject_id, revision=0, state='active')
        .on_conflict_do_nothing())


async def insert_capture(uow, *, client_id, tenant_id, capture_id, workspace_id, owner_subject_id,
                         kind, metadata, payload, sha256):
    await uow.session.execute(insert(source_captures).values(client_id=client_id, tenant_id=tenant_id,
        capture_id=capture_id, workspace_id=workspace_id, owner_subject_id=owner_subject_id,
        kind=kind, metadata=metadata, payload=payload, sha256=sha256))
