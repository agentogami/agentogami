"""04.54 / brain-growth 4.2: exact task evidence and immutable artifact bytes.

Reuse 04.92's authoritative task reader, never a run aggregate or model verdict.
Caller retains this transaction until it has captured its approval plan. Lock
order is run (if applicable), exclusive policy, task, then artifact I/O.
"""
from dataclasses import dataclass
import hashlib
import json
from types import SimpleNamespace

from sqlalchemy import select

from agentogami.contracts import ArtifactMissing, BlobRef, GuardViolation, VerificationStatus
from agentogami.hosts.task_schema import files
from agentogami.hosts.verification_evidence_reader import task_evidence
from agentogami.kernel.policy.revisions import lock_exclusive
from agentogami.kernel.state.repositories import in_scope


@dataclass(frozen=True)
class PrSnapshot:
    proof_json: str
    files: tuple
    deleted: tuple

    @property
    def proof(self):
        return json.loads(self.proof_json)


async def verified_snapshot(verification, uow, actor, task_id, *, spec_ref):
    # Same admission-phantom barrier and lock order as TaskCompletion.complete.
    # A verification may not become admitted between the evidence read and our
    # captured snapshot while the caller retains this transaction.
    await lock_exclusive(uow)
    observed = await task_evidence(verification, uow, actor, task_id, required_spec_ref=spec_ref)
    if observed.status is not VerificationStatus.PASSED or not observed.total or observed.passed != observed.total:
        raise GuardViolation('PR requires current passing verification')
    task, state = await verification.snapshot(uow, SimpleNamespace(principal=actor), task_id, locked=True)
    if state is None or not task['repository'] or not task['base_revision']:
        raise GuardViolation('PR task requires an exact repository, base and files revision')
    manifest = dict(state['manifest'])
    rows = (await uow.session.execute(select(files).where(*in_scope(files, uow.scope),
        files.c.task_id == task_id, files.c.file_id.in_(list(manifest.values()))))).mappings().all()
    if len(rows) != len(manifest):
        raise GuardViolation('PR task manifest is incomplete')
    content, identities = [], []
    for row in sorted(rows, key=lambda row: row['path']):
        if row['deleted'] or manifest.get(row['path']) != row['file_id']:
            raise GuardViolation('PR task file differs from its authoritative manifest')
        ref = BlobRef(name=row['blob_name'], sha256=row['sha256'], size=row['size'])
        try:
            data = await verification.artifacts.open(ref)
        except ArtifactMissing:
            raise GuardViolation('PR verified artifact is unavailable') from None
        if type(data) is not bytes or len(data) != ref.size or hashlib.sha256(data).hexdigest() != ref.sha256:
            raise GuardViolation('PR verified artifact changed')
        content.append((row['path'], data))
        identities.append({'path': row['path'], 'file_id': row['file_id'], 'blob': ref.model_dump(mode='json')})
    # Only the latest authoritative tombstone counts. Working-copy absence alone
    # never removes any file from the immutable base repository.
    latest = (await uow.session.execute(select(files.c.path, files.c.deleted, files.c.file_id)
        .where(*in_scope(files, uow.scope), files.c.task_id == task_id)
        .distinct(files.c.path).order_by(files.c.path, files.c.files_revision.desc(), files.c.file_id))).mappings().all()
    deleted = tuple(row['path'] for row in latest if row['deleted'] and row['path'] not in manifest)
    facts = await verification.facts(uow, SimpleNamespace(principal=actor), task_id)
    proof = {**facts, 'repository': task['repository'], 'base_revision': task['base_revision'],
        'owner_subject_id': task['owner_subject_id'], 'files': identities,
        'deleted': [{'path': row['path'], 'file_id': row['file_id']} for row in latest
            if row['deleted'] and row['path'] not in manifest]}
    return PrSnapshot(json.dumps(proof, sort_keys=True, separators=(',', ':'), ensure_ascii=False),
        tuple(content), deleted)
