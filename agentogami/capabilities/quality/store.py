"""04.95 / design8.1: quality-owned persistence; no model-selected connection."""
from contextlib import asynccontextmanager

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from agentogami.contracts import GuardViolation
from .models import (ApprovedFixture, ApprovedSet, QualityScope, SetManifest, WorldRecord,
    WorldReservation, canonical, digest, normalize_case, normalize_fixture, visible_case)
from .tables import (build_tasks, candidates, drafts, evaluation_attempt_states, evaluation_attempts, evaluation_jobs,
    evaluation_reports, feedback, source_captures, versions, workspaces, worlds)


def workspace_scope(table, scope):
    """`scope`'s filter on a quality table (client, tenant and workspace), for a caller outside this module; it refuses any
    scope that is not a trusted QualityScope, as every read here does."""
    return _scope(table, scope)


def _scope(table, scope):
    if type(scope) is not QualityScope:
        raise GuardViolation('quality requires a trusted workspace scope')
    return (table.c.client_id==scope.client_id,table.c.tenant_id==scope.tenant_id,
            table.c.workspace_id==scope.workspace_id)


def _world(row, scope):
    return WorldRecord.model_validate({**{key:row[key] for key in WorldReservation.model_fields},
        'scope':scope,'revision':row['revision'],'phase':row['phase']})


async def _approved_fixture(conn, scope, version_id, sha256):
    """Private read inside the caller's already-authorized, root-locked UoW."""
    row = (await conn.execute(select(versions).where(*_scope(versions,scope),
        versions.c.version_key==digest([scope.workspace_id,'fixture',version_id]),
        versions.c.version_id==version_id,versions.c.sha256==sha256,
        versions.c.kind=='fixture',versions.c.state=='approved'))).mappings().first()
    if row is None or digest(row['payload'])!=sha256:
        raise GuardViolation('approved quality fixture is unavailable')
    try:
        payload = normalize_fixture(row['payload'])
        return ApprovedFixture(scope=scope,version_id=version_id,sha256=sha256,payload=payload)
    except ValueError:
        raise GuardViolation('approved quality fixture is unavailable') from None


async def read_approved_fixture(conn, scope, version_id, sha256):
    """Public spelling of `_approved_fixture` for a read-only projection (a status line, a report's facts) on a connection the
    caller owns and has not root-locked: it returns the approved world or raises GuardViolation, and writes nothing. A caller that
    decides something from the world (an admission) holds the root lock through its COMMIT and uses the store's own readers."""
    return await _approved_fixture(conn, scope, version_id, sha256)


TAKEN_OUT = ('retired', 'quarantined')   # The states of a case that was approved and that the client took out of the test since


def _unavailable(text):
    """The store's refusal of a test set that cannot be read as it was approved; the mark lets the admission name its cause."""
    error = GuardViolation(text)
    error.set_unavailable = True
    return error


async def taken_out_cases(conn, scope, version_id):
    """The ids of the set's cases the client took out since it was approved, in the set's order. A question about their state only:
    `_approved_set` still proves each one's content."""
    manifest = (await conn.execute(select(versions.c.payload).where(*_scope(versions,scope),
        versions.c.version_key==digest([scope.workspace_id,'set',version_id]),versions.c.kind=='set'))).scalar_one_or_none()
    pins = [pin['version_id'] for pin in (manifest or {}).get('cases',())]
    out = set((await conn.execute(select(versions.c.version_id).where(*_scope(versions,scope),versions.c.kind=='case',
        versions.c.version_id.in_(pins),versions.c.state.in_(TAKEN_OUT)))).scalars())
    return tuple(pin for pin in pins if pin in out)


async def _approved_set(conn, scope, version_id, sha256, left_out=()):
    """Private protected read; the caller retains the root lock through COMMIT. `left_out`: the cases the evaluation leaves out because
    the client took them out before it started (`EvaluationClaim.retired_cases`): only these may be in a state of TAKEN_OUT, and their
    content is proved like every other's. Any other case that is not approved makes the set unavailable."""
    async def read(kind, pins):
        # One read for all of them: the starter makes it under the client's task lock, at every step of every question
        rows = {row['version_id']: row for row in (await conn.execute(select(versions).where(*_scope(versions,scope),
            versions.c.version_key.in_([digest([scope.workspace_id,kind,version]) for version,_ in pins]),
            versions.c.kind==kind,versions.c.state.in_(('approved',*TAKEN_OUT))))).mappings()}
        if any(version not in rows or rows[version]['sha256']!=sha or digest(rows[version]['payload'])!=sha
               or rows[version]['state']!='approved' and not (kind=='case' and version in left_out) for version,sha in pins):
            raise _unavailable('approved quality set is unavailable')
        return [rows[version]['payload'] for version,_ in pins]
    try:
        manifest = SetManifest.model_validate_json(canonical((await read('set',[(version_id,sha256)]))[0]))
        cases = tuple([normalize_case(payload) for payload in
                       await read('case',[(pin.version_id,pin.sha256) for pin in manifest.cases])])
        return ApprovedSet(scope=scope,version_id=version_id,sha256=sha256,manifest=manifest,cases=cases)
    except ValueError:
        raise _unavailable('approved quality set is unavailable') from None


async def approved_case_versions(conn, scope):
    """G1: the owner's approved case versions, as the coverage report reads them (a read, no lock). No root yet is no versions.

    Same ownership rule as evaluation_rows.read_job: the workspace root must be this owner's and
    active. Draft, quarantined and retired versions are never returned.
    """
    root = (await conn.execute(select(workspaces.c.owner_subject_id,workspaces.c.state).where(
        *_scope(workspaces,scope)))).mappings().first()
    if root is None:
        return ()   # the root is created at the first staging: no root means no approved case yet
    if root['owner_subject_id']!=scope.subject_id or root['state']!='active':
        raise GuardViolation('quality workspace is unavailable')
    rows = (await conn.execute(select(versions).where(*_scope(versions,scope),versions.c.kind=='case',
        versions.c.state=='approved').order_by(versions.c.version_id))).mappings().all()
    if any(digest(row['payload'])!=row['sha256'] for row in rows):
        raise _unavailable('approved quality case is unavailable')
    return tuple({'state':row['state'],'case':row['payload']} for row in rows)


class QualityHostStore:
    """Private host journal. Never exposed in BuildContext or a model tool.

    ports KnowledgeStore's engine injection and static scoped SQL. The
    trusted host authorizer must validate current workspace ownership/recovery
    authority using this connection; it runs before locks/work and at COMMIT.
    It must retain the applicable current-authority/recovery serialization locks
    on this connection through COMMIT. Two observations alone are not a fence.
    It must not perform external side effects. Resource lifecycle belongs to97.
    """
    def __init__(self, engine, *, authorize):
        if not callable(authorize):
            raise TypeError('quality requires a trusted host authorizer')
        self._engine, self._authorize = engine, authorize

    @asynccontextmanager
    async def _transaction(self, scope, *, create=False, deleting=False, reading=False):
        """The authorized, root-locked unit. The authority is proved again before COMMIT, because a writer's own work took time;
        `reading`: the body only reads this store's rows, under the locks the first proof took, so one proof covers it."""
        _scope(workspaces,scope)
        async with self._engine.begin() as conn:
            await self._authorize(conn,scope)
            if create:
                await conn.execute(insert(workspaces).values(client_id=scope.client_id,
                    tenant_id=scope.tenant_id,workspace_id=scope.workspace_id,
                    owner_subject_id=scope.subject_id,revision=0,state='active').on_conflict_do_nothing())
            root = (await conn.execute(select(workspaces).where(*_scope(workspaces,scope),
                workspaces.c.owner_subject_id==scope.subject_id).with_for_update())).mappings().first()
            if root is None or (not deleting and root['state']!='active'):
                raise GuardViolation('quality workspace is unavailable')
            yield conn
            if not reading:
                await self._authorize(conn,scope)

    async def import_copied(self, scope, *, versions_rows, job=None, report=None, connection):
        """Issue #111 (spec copy-agent section 1, section 6): write a copied workspace's quality root, approved versions and carried job and
        report on the caller's connection. Only `hosts/agent_copy.py` calls this, inside its target unit. The root is created and
        locked first (the journal's order); a pre-existing root of this workspace id refuses, so a copy never lands on anything."""
        if type(scope) is not QualityScope:
            raise GuardViolation('quality requires a trusted workspace scope')
        created = (await connection.execute(insert(workspaces).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
            workspace_id=scope.workspace_id, owner_subject_id=scope.subject_id, revision=0, state='active')
            .on_conflict_do_nothing().returning(workspaces.c.revision))).first()
        if created is None:
            raise GuardViolation('a copied workspace cannot land on an existing quality root')
        (await connection.execute(select(workspaces).where(*_scope(workspaces,scope)).with_for_update())).mappings().one()
        for row in versions_rows:
            await connection.execute(insert(versions).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
                workspace_id=scope.workspace_id, **row))
        if job is not None:
            await connection.execute(insert(evaluation_jobs).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
                workspace_id=scope.workspace_id, **job))
        if report is not None:
            await connection.execute(insert(evaluation_reports).values(client_id=scope.client_id, tenant_id=scope.tenant_id,
                workspace_id=scope.workspace_id, **report))

    async def reserve_world(self, scope, reservation):
        if (type(reservation) is not WorldReservation
                or reservation.agent_spec_ref.client_id!=scope.client_id):
            raise GuardViolation('quality world requires a validated host reservation')
        async with self._transaction(scope,create=True) as conn:
            prior = (await conn.execute(select(worlds).where(*_scope(worlds,scope),
                worlds.c.world_id==reservation.world_id))).mappings().first()
            if prior is not None:
                if any(prior[key]!=value for key,value in reservation.model_dump(mode='json').items()):
                    raise GuardViolation('quality world reservation binding changed')
                return _world(prior,scope)
            row = (await conn.execute(insert(worlds).values(**reservation.model_dump(mode='json'),
                client_id=scope.client_id,tenant_id=scope.tenant_id,workspace_id=scope.workspace_id,
                revision=0,phase='reserved').returning(worlds))).mappings().one()
            return _world(row,scope)

    async def compare_world(self, scope, expected, phase):
        allowed = {'reserved':{'ready','cleanup_pending'},'ready':{'cleanup_pending'},
                   'cleanup_pending':{'dropped'},'dropped':set()}
        if (type(expected) is not WorldRecord or expected.scope!=scope
                or phase not in allowed.get(expected.phase,set())):
            raise GuardViolation('quality world transition is unavailable')
        async with self._transaction(scope,deleting=phase in {'cleanup_pending','dropped'}) as conn:
            identity = expected.model_dump(mode='json',exclude={'scope','revision','phase'})
            row = (await conn.execute(update(worlds).where(*_scope(worlds,scope),
                *(worlds.c[key]==value for key,value in identity.items()),
                worlds.c.revision==expected.revision,worlds.c.phase==expected.phase)
                .values(phase=phase,revision=expected.revision+1).returning(worlds))).mappings().first()
            return None if row is None else _world(row,scope)

    async def unfinished_worlds(self, scope, *, limit=100, after_world_id=None):
        if type(limit) is not int or not 1<=limit<=100:
            raise ValueError('quality list limit must be between 1 and 100')
        if after_world_id is not None and (type(after_world_id) is not str or not 1<=len(after_world_id)<=128):
            raise ValueError('quality world cursor must be a bounded identifier')
        async with self._transaction(scope,deleting=True) as conn:
            rows = (await conn.execute(select(worlds).where(*_scope(worlds,scope),
                worlds.c.phase!='dropped',*([] if after_world_id is None else [worlds.c.world_id>after_world_id]))
                .order_by(worlds.c.world_id).limit(limit))).mappings().all()
            return tuple(_world(row,scope) for row in rows)

    async def approved_fixture(self, scope, version_id, sha256):
        async with self._transaction(scope,reading=True) as conn:
            return await _approved_fixture(conn,scope,version_id,sha256)

    async def approved_set(self, scope, version_id, sha256):
        """Private trusted grader reader. The public/test runner gets visible_set."""
        async with self._transaction(scope,reading=True) as conn:
            return await _approved_set(conn,scope,version_id,sha256)

    async def visible_set(self, scope, version_id, sha256):
        protected = await self.approved_set(scope,version_id,sha256)
        return tuple(visible_case(case) for case in protected.cases)

    async def workspace_revision(self, scope):
        async with self._transaction(scope,deleting=True) as conn:
            return (await conn.execute(select(workspaces.c.revision).where(*_scope(workspaces,scope),
                workspaces.c.owner_subject_id==scope.subject_id))).scalar_one()

    async def begin_deletion(self, scope, *, expected_revision):
        if type(expected_revision) is not int or expected_revision<0:
            raise ValueError('quality revision must be non-negative')
        async with self._transaction(scope,deleting=True) as conn:
            root = (await conn.execute(select(workspaces).where(*_scope(workspaces,scope),
                workspaces.c.owner_subject_id==scope.subject_id))).mappings().one()
            if root['state']=='deleting' and root['revision']==expected_revision+1:
                return root['revision']
            return (await conn.execute(update(workspaces).where(*_scope(workspaces,scope),
                workspaces.c.owner_subject_id==scope.subject_id,workspaces.c.revision==expected_revision,
                workspaces.c.state=='active').values(state='deleting',revision=expected_revision+1)
                .returning(workspaces.c.revision))).scalar_one_or_none()

    async def purge_payloads(self, scope, *, expected_revision):
        """Private lifecycle hook; erase bytes, retain only the creation fence.

        The caller supplies trusted deletion/recovery authority. This is not a
        public workspace deletion route and does not cancel or drop resources.
        """
        if type(expected_revision) is not int or expected_revision<0:
            raise ValueError('quality revision must be non-negative')
        async with self._transaction(scope,deleting=True) as conn:
            root = (await conn.execute(select(workspaces).where(*_scope(workspaces,scope),
                workspaces.c.owner_subject_id==scope.subject_id))).mappings().one()
            if root['state']!='deleting':
                raise GuardViolation('quality workspace is not deleting')
            if root['revision']!=expected_revision:
                if root['revision']==expected_revision+1:
                    empty = True
                    for table in (build_tasks,candidates,drafts,source_captures,versions,worlds,evaluation_attempt_states,
                                  evaluation_reports,evaluation_attempts,evaluation_jobs,feedback):
                        empty = empty and (await conn.execute(select(table).where(*_scope(table,scope))
                            .limit(1))).first() is None
                    if empty:
                        return root['revision']
                return None
            # 05.55: a workspace's feedback rows hold customers' words and are erased by their own custodian
            # (hosts/feedback_custody.py: census, frozen manifest, purge after COMMIT). This purge never deletes them,
            # so rows outside the frozen manifest are not erased here; it refuses while any remains.
            if (await conn.execute(select(feedback.c.feedback_id).where(*_scope(feedback,scope)).limit(1))).first() is not None:
                raise GuardViolation('quality workspace feedback must be erased by its custodian first')
            unfinished = (await conn.execute(select(worlds.c.world_id).where(*_scope(worlds,scope),
                worlds.c.phase!='dropped').limit(1))).first()
            if unfinished is not None:
                raise GuardViolation('quality worlds must be dropped before payload erasure')
            # D256: registered capability writer, static tables and exact locked
            # scope. No generic delete port or model-selected table is exposed.
            # One scoped statement removes a workspace's whole parent chain (self FK is checked at statement end).
            # Evaluation journal (0025, 0031): claims, outcomes and reports hold case inputs, expected answers
            # and evidence. Children first; the same locked root orders them against every journal writer.
            for table in (evaluation_attempt_states,evaluation_reports,evaluation_attempts,evaluation_jobs):
                await conn.execute(delete(table).where(*_scope(table,scope)))
            await conn.execute(delete(build_tasks).where(*_scope(build_tasks,scope)))
            await conn.execute(delete(candidates).where(*_scope(candidates,scope)))
            await conn.execute(delete(drafts).where(*_scope(drafts,scope)))
            await conn.execute(delete(source_captures).where(*_scope(source_captures,scope)))
            await conn.execute(delete(versions).where(*_scope(versions,scope)))
            await conn.execute(delete(worlds).where(*_scope(worlds,scope)))
            return (await conn.execute(update(workspaces).where(*_scope(workspaces,scope),
                workspaces.c.owner_subject_id==scope.subject_id,workspaces.c.revision==expected_revision,
                workspaces.c.state=='deleting').values(revision=expected_revision+1)
                .returning(workspaces.c.revision))).scalar_one()
