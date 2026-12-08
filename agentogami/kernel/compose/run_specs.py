"""04.60 full pinned run identity (design 10.4, 12.6).

Reuse Composer._snapshot's validated content/hash checks. Snapshot data supplies
the name/version; a hash never borrows the current deployment's identity.
"""
from pydantic import ValidationError
from sqlalchemy import select

from agentogami.contracts import AgentSpec, SpecRef, SpecRejected
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.state import tables


async def resolve_run_spec(uow, client_id, digest):
    if client_id != uow.scope.client_id:
        raise SpecRejected({"refusals": ["snapshot belongs to another client"]})
    stored = (await uow.session.execute(select(tables.spec_snapshots.c.spec).where(
        tables.spec_snapshots.c.client_id == client_id,
        tables.spec_snapshots.c.spec_hash == digest,
    ))).scalar_one_or_none()
    try:
        spec = AgentSpec.model_validate(stored)
    except ValidationError:
        raise SpecRejected({"refusals": ["run snapshot is missing or invalid"]}) from None
    if spec_hash(spec) != digest:
        raise SpecRejected({"refusals": ["run snapshot no longer matches its hash"]})
    return SpecRef(client_id=client_id, name=spec.name, version=spec.version, spec_hash=digest)
