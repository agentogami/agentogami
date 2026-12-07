"""04.99 / 99-E: which agent an evaluation's pinned SpecRef names (the committed build or one of its candidates).

An evaluation pins `agent_version`, an exact SpecRef. It may be the owned committed build, or a stored
04.99 candidate edited from that same build (review_0498_0493_whole C5, C-b). A candidate is read-only
data here: nothing is registered live, no candidate field reaches the oracle, and the target kernel that
runs a case registers the immutable spec as any run does. A candidate whose base is no longer the
committed build is refused (promoting it later would overwrite the newer build), so a job is only ever
admitted for a target a starter can run.
"""
from agentogami.capabilities.quality import candidate_rows
from agentogami.capabilities.quality.models import digest
from agentogami.contracts import GuardViolation, SpecRejected
from agentogami.kernel.policy import scope_of


async def candidate_of(conn, scope, ref, build_ref, build_proof):
    """The stored candidate `ref` pins when it was edited from exactly the current committed build, else None."""
    record = await candidate_rows.by_ref(conn, scope, ref)
    if (record is None or record.request.base != build_ref or record.base_proof_sha256 != build_proof
            or (record.spec.name, record.spec.version, record.spec_hash) != (ref.name, ref.version, ref.spec_hash)):
        return None
    return record


async def immutable_spec(source, scope, principal, ref):
    """The immutable spec `ref` pins: its registered snapshot, or (before any run registered it) its candidate."""
    try:
        return await source.composer._snapshot(ref)
    except SpecRejected:
        async with source.host.units(scope_of(principal)) as uow:
            record = await candidate_rows.by_ref(uow.session, scope, ref)
        if record is None:
            raise
        return record.spec


def proof_of(manifest):
    return digest(manifest)


async def evaluable(conn, scope, ref, build, snapshot):
    """Admission: the pinned agent is one a starter can run, else a refusal (the dead-job hazard of C5).

    `build` is (SpecRef, manifest) of the owned committed build or None. The committed build must have its
    registered snapshot; anything else must be a candidate of that build in this scope.
    """
    if build is None:
        raise GuardViolation('evaluation requires a committed build of this workspace')
    build_ref, manifest = build
    if ref == build_ref:
        await snapshot(ref)
        return None
    record = await candidate_of(conn, scope, ref, build_ref, proof_of(manifest))
    if record is None:
        raise GuardViolation('evaluation target is neither the committed build nor a current candidate of it')
    return record
