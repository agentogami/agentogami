"""D263/D272 private lifecycle foundation (design 8.1/9.1; I4/I7/I10).

Only runtime writes this table. The trusted host proves current human ownership
before registration. These primitives do not establish quiescence, purge payloads
or expose a deletion route. Every actual custodian must opt into the final
publication guard before workspace deletion can be enabled.

Adapt reference@bc909070 stored_content_service.py:get_owned (L530-558): exact owner
coordinates on the authoritative read. Keep Agentogami's existing lock discipline:
all business locks, sorted workspace KEY SHARE, then event-sequence locks. Never
add this guard to Runtime.fence, which precedes other business locks.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.contracts import GuardViolation
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.state import tables


_Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
_Custodian = Literal['runtime', 'dispatch', 'tasks', 'exec', 'triggers', 'knowledge',
                     'quality', 'world', 'workspace', 'vault', 'events', 'composer', 'context', 'budget',
                     'credentials', 'memory']


class ManifestMember(BaseModel):
    """Custodian-resolved exact identity; never persist a caller's raw selector.

    Digests are domain-separated by the owning custodian, which must prove its
    scoped lookup is unique before describing a member. This record grants no
    deletion authority and is not a generic resource selector.
    """
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, hide_input_in_errors=True)
    custodian: _Custodian
    kind: Literal['run', 'operation', 'task', 'artifact', 'world', 'schedule',
                  'knowledge', 'credential', 'snapshot', 'workspace', 'vault', 'feedback']
    identity_digest: _Digest
    provenance_digest: _Digest


# item 10 S6.2 ("freeze exact intent names"): a physical name the S9 purge must remove. A store's
# own final name (contracts BlobRef: random, never caller-chosen) or its temporary name, never a path.
_BlobName = Annotated[str, Field(max_length=255,
                                 pattern=r'^(?:[A-Za-z0-9][A-Za-z0-9._-]*|\.tmp_[a-z0-9_]+\.tmp)$')]


class ManifestBlob(BaseModel):
    """One exact stored name frozen with the retirement, so a custodian may delete the row that held it
    after COMMIT while the S9 purge still knows the bytes to remove. Grants no deletion authority itself:
    S9 still verifies that no remaining row references the name before removing it."""
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, hide_input_in_errors=True)
    custodian: _Custodian
    name: _BlobName


class ErasureManifest(BaseModel):
    """D272 frozen, bounded identities; configured coverage is proved by host.

    NET-NEW bounds: 10,000 members and 4 MiB encoded refuse unsupported closures
    before preparation, rather than silently truncating the custody inventory.
    No erasure route uses this foundation until every custodian is implemented.
    """
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, hide_input_in_errors=True)
    version: Literal[1] = 1
    workspace: WorkspaceAttribution
    coverage_digest: _Digest
    custodians: tuple[_Custodian, ...] = Field(min_length=1, max_length=16)
    members: tuple[ManifestMember, ...] = Field(max_length=10000)
    # S6.2: final and temporary names (two per write intent, one per legacy artifact row), same 4 MiB bound.
    blobs: tuple[ManifestBlob, ...] = Field(default=(), max_length=20000)


@dataclass(frozen=True)
class _RetirementPermit:
    uow: object
    workspace: WorkspaceAttribution
    transaction: object


def _manifest_identity(manifest, workspace):
    if not isinstance(manifest, ErasureManifest):
        raise GuardViolation('workspace retirement manifest is invalid')
    # Revalidate nested unchecked model_copy updates as well as the outer model.
    manifest = ErasureManifest.model_validate(manifest.model_dump())
    if manifest.workspace != workspace or manifest.workspace.kind != 'user':
        raise GuardViolation('workspace retirement manifest identity differs')
    if (len(set(manifest.custodians)) != len(manifest.custodians)
            or any(member.custodian not in manifest.custodians for member in manifest.members)):
        raise GuardViolation('workspace retirement manifest custody differs')
    identities = [(member.custodian, member.kind, member.identity_digest) for member in manifest.members]
    if len(set(identities)) != len(identities):
        raise GuardViolation('workspace retirement manifest identity repeats')
    names = [blob.name for blob in manifest.blobs]
    if len(set(names)) != len(names) or any(blob.custodian not in manifest.custodians for blob in manifest.blobs):
        raise GuardViolation('workspace retirement manifest blob names differ')
    document = manifest.model_dump(mode='json')
    document['custodians'].sort()
    document['members'].sort(key=lambda item: (item['custodian'], item['kind'], item['identity_digest']))
    document['blobs'].sort(key=lambda item: (item['custodian'], item['name']))
    encoded = json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    if len(encoded) > 4 * 1024 * 1024:
        raise GuardViolation('workspace retirement manifest is too large')
    return document, hashlib.sha256(encoded).hexdigest()


# Runtime remains the sole writer; policy owns only shared publication reads.
from agentogami.kernel.policy.workspace_publication import (
    _identity, _where, require_publication, stage_publication,
)


async def adopt_verified_origins(units, principal, run_id):
    """Private maintenance transaction; prove roots before the erasure barrier.

    Reuse the actual admission envelope, request fingerprint and transitive fresh
    verifier. NULL alone grants no origin. Lock every discovered conversation
    before sorted root rows; reject a changed closure rather than acquire a new
    conversation lock after a run lock. No binding lock is acquired here.

    This proves root provenance only, not descendant/task/trigger custody,
    quiescence, current operator authority, or permission to delete anything.
    """
    from agentogami.contracts import NotFound
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.conversation import check_conversation_owner
    from agentogami.kernel.runtime.workspace_reads import check_workspace_actor, verified_workspace
    from agentogami.kernel.state.repositories import in_scope, run_from_row

    if principal.kind.value != 'user':
        raise GuardViolation('workspace origin adoption requires its human owner')
    async with units(scope_of(principal)) as uow:
        run = await uow.runs.get(run_id)
        if (run.principal.subject_id, run.principal.kind) != (principal.subject_id, principal.kind):
            raise NotFound('no owned workspace origin')
        sessions = set()
        workspace = await verified_workspace(uow, run, source_sessions=sessions)
        if workspace is None:
            raise GuardViolation('workspace origin has no verified provenance')
        check_workspace_actor(workspace, principal)
        for session_id in sorted(sessions):
            await check_conversation_owner(uow, principal, session_id)
        runs = tables.runs
        rows = (await uow.session.execute(select(runs).where(
            *in_scope(runs, uow.scope), runs.c.session_id.in_(sorted(sessions)),
            runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id,
        ).order_by(runs.c.run_id).with_for_update())).mappings().all()
        locked = {row['run_id']: row for row in rows}
        if run_id not in locked:
            raise GuardViolation('workspace origin is not an owned root')
        confirmed_sessions = set()
        confirmed = await verified_workspace(uow, run_from_row(locked[run_id]),
            source_sessions=confirmed_sessions)
        if confirmed != workspace or confirmed_sessions != sessions:
            raise GuardViolation('workspace origin provenance changed during adoption')
        # The verifier rechecks every root in those locked conversations. Every
        # write below is conditional and rolls back together on any later refusal.
        expected = workspace.workspace_id, workspace.subject_id
        for row in rows:
            stored = row['workspace_id'], row['workspace_owner_subject_id']
            if stored == expected:
                continue
            if stored != (None, None):
                raise GuardViolation('immutable workspace origin differs')
            changed = await uow.session.execute(update(runs).where(
                *in_scope(runs, uow.scope), runs.c.run_id == row['run_id'],
                runs.c.workspace_id.is_(None), runs.c.workspace_owner_subject_id.is_(None),
            ).values(workspace_id=workspace.workspace_id, workspace_owner_subject_id=workspace.subject_id))
            if changed.rowcount != 1:
                raise GuardViolation('immutable workspace origin changed during adoption')
        stage_publication(uow, [workspace])
        return tuple(sorted(locked))


async def register_workspace(uow, workspace):
    """Trusted host registration/adoption, after exact current human proof.

    An existing owner is never overwritten and a retired identity never reopens.
    This is not an authorization API: no caller/model-selected destination is
    accepted by a public route. A newly created root commits with its final gate.
    """
    workspace = _identity(uow, workspace)
    if workspace.kind != 'user':
        raise GuardViolation('workspace registration requires its human owner')
    await uow.session.execute(pg_insert(tables.workspace_lifecycle).values(
        client_id=workspace.client_id, tenant_id=workspace.tenant_id,
        workspace_id=workspace.workspace_id, owner_subject_id=workspace.subject_id,
        revision=0, state='active', contract_version=1, custodian_receipts={},
    ).on_conflict_do_nothing(constraint='pk_workspace_lifecycle'))
    await require_publication(uow, [workspace])


async def lock_retirement(uow, workspace):
    """Private exclusive barrier on the canonical binding lock's owning UOW.

    The coordinator already holds relay and current-policy SHARED serialization.
    It takes no run/task/credential/budget locks after this point: only plain
    custody reads. No current-owner/quiescence proof is implied by this primitive.
    """
    workspace = _identity(uow, workspace)
    if workspace.kind != 'user' or getattr(uow, '_workspace_binding', None) != (
            workspace.client_id, workspace.tenant_id, workspace.workspace_id, workspace.subject_id, 'user'):
        raise GuardViolation('retirement requires the binding-owning transaction')
    if getattr(uow, '_workspace_publication_keys', None) is not None:
        raise GuardViolation('workspace publication lock cannot upgrade to retirement')
    if getattr(uow, '_workspace_retirement_permit', None) is not None:
        raise GuardViolation('workspace retirement barrier already acquired')
    row = (await uow.session.execute(select(tables.workspace_lifecycle).where(*_where(workspace))
        .with_for_update())).mappings().first()
    if row is None or row['owner_subject_id'] != workspace.subject_id or row['contract_version'] != 1:
        raise GuardViolation('workspace retirement ownership is unavailable')
    if row['state'] not in ('active', 'retiring'):
        raise GuardViolation('workspace is already erased or unavailable')
    permit = _RetirementPermit(uow, workspace, uow.session.get_transaction())
    uow._workspace_retirement_permit = permit
    return permit


async def record_decision_report(permit, report):
    """S8/S9: store what the owner must be told (is the erasure complete, which rows were kept and listed)
    in the SAME transaction as the retirement, so a resumed coordinator reports the decision that was published.

    JSON-only values; ids of kept rows are metadata (a credential ref, a schedule id), never payload."""
    if (not isinstance(permit, _RetirementPermit)
            or getattr(permit.uow, '_workspace_retirement_permit', None) is not permit
            or permit.uow.session.get_transaction() is not permit.transaction):
        raise GuardViolation('workspace retirement permit is unavailable')
    uow, workspace = permit.uow, permit.workspace
    table = tables.workspace_lifecycle
    row = (await uow.session.execute(select(table).where(*_where(workspace)))).mappings().one()
    if row['state'] != 'retiring' or row['owner_subject_id'] != workspace.subject_id:
        raise GuardViolation('workspace retirement is not published')
    receipts = dict(row['custodian_receipts'] or {})
    receipts['decision'] = json.loads(json.dumps(report, sort_keys=True))
    receipts.setdefault('purges', {})
    await uow.session.execute(update(table).where(*_where(workspace)).values(custodian_receipts=receipts))


async def record_purge_receipt(uow, workspace, step, document):
    """One custodian's (or the physical purge's) finished receipt, after the retirement COMMIT. Idempotent: the
    same step again replaces its document; a published `retiring` or `erased` row of the same owner is required."""
    workspace = _identity(uow, workspace)
    if not isinstance(step, str) or not step:
        raise GuardViolation('purge receipt step is invalid')
    table = tables.workspace_lifecycle
    row = (await uow.session.execute(select(table).where(*_where(workspace)).with_for_update())).mappings().first()
    if (row is None or row['owner_subject_id'] != workspace.subject_id or row['contract_version'] != 1
            or row['state'] not in ('retiring', 'erased')):
        raise GuardViolation('workspace retirement is not published')
    receipts = dict(row['custodian_receipts'] or {})
    purges = dict(receipts.get('purges') or {})
    purges[step] = json.loads(json.dumps(document, sort_keys=True))
    receipts['purges'] = purges
    await uow.session.execute(update(table).where(*_where(workspace)).values(custodian_receipts=receipts))
    return tuple(sorted(purges))


async def mark_erased(uow, workspace, *, physical='physical'):
    """The one transition `retiring` -> `erased`, and only when EVERY custodian of the frozen manifest and the
    physical purge have their receipt: the owner is told "erased" never before all of them exist. Idempotent."""
    workspace = _identity(uow, workspace)
    table = tables.workspace_lifecycle
    row = (await uow.session.execute(select(table).where(*_where(workspace)).with_for_update())).mappings().first()
    if row is None or row['owner_subject_id'] != workspace.subject_id or row['contract_version'] != 1:
        raise GuardViolation('workspace retirement ownership is unavailable')
    if row['state'] == 'erased':
        return row['erased_at']
    if row['state'] != 'retiring':
        raise GuardViolation('workspace retirement is not published')
    done = set((row['custodian_receipts'] or {}).get('purges') or {})
    required = set((row['manifest'] or {}).get('custodians', ())) | {physical}
    if not required <= done:
        raise GuardViolation('workspace erasure lacks receipts: ' + ', '.join(sorted(required - done)))
    stamped = (await uow.session.execute(update(table).where(*_where(workspace), table.c.state == 'retiring').values(
        state='erased', revision=row['revision'] + 1, erased_at=func.now()).returning(table.c.erased_at))).scalar_one()
    return stamped


async def publish_retirement(permit, *, retirement_id, manifest):
    """Freeze identities in the SAME transaction as the exclusive barrier.

    The trusted coordinator first proves complete custody/quiescence and drains
    reversible FS/vault preparation. This function neither commits nor purges;
    the owning UOW's single COMMIT is the irreversible publication. Unknown
    outcomes remain fenced until recovery reacquires that canonical lock.
    """
    if (not isinstance(permit, _RetirementPermit)
            or getattr(permit.uow, '_workspace_retirement_permit', None) is not permit
            or permit.uow.session.get_transaction() is not permit.transaction):
        raise GuardViolation('workspace retirement permit is unavailable')
    if not isinstance(retirement_id, str) or re.fullmatch(r'[0-9a-f]{32}', retirement_id) is None:
        raise GuardViolation('workspace retirement identity is invalid')
    document, digest = _manifest_identity(manifest, permit.workspace)
    uow, workspace = permit.uow, permit.workspace
    table = tables.workspace_lifecycle
    row = (await uow.session.execute(select(table).where(*_where(workspace)))).mappings().one()
    if row['state'] == 'retiring':
        if (row['retirement_id'], row['manifest_digest'], row['manifest']) != (retirement_id, digest, document):
            raise GuardViolation('workspace retirement identity differs')
        return
    if row['state'] != 'active':
        raise GuardViolation('workspace retirement is unavailable')
    await uow.session.execute(update(table).where(*_where(workspace)).values(
        revision=row['revision'] + 1, state='retiring', retirement_id=retirement_id,
        manifest_digest=digest, manifest=document, retiring_at=func.now()))
