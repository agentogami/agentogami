"""04.53 / design8.1,8.3; narrow host-only task output promotion.

Workspace.write_many remains the one workspace commit algorithm, and the
namespace transaction remains its SQL writer. Generic EXECUTE namespace/artifact
writes stay forbidden. This private adapter can save only two op-owned outputs.
"""
import asyncio
from contextlib import asynccontextmanager
import hashlib

from sqlalchemy import or_, select

from agentogami.adapters.execution import ExecutionNotStarted
from agentogami.capabilities.tasks.workspace import Workspace, _copy, _file_id, _path, mask_credentials
from agentogami.contracts import (BlobRef, CapabilityStoreContext, EffectClass, ExecFile,
    GuardViolation, RunFence, Scope)
from agentogami.hosts.task_artifacts import publish_owned, write_owned
from agentogami.hosts.task_schema import files, task_tables, tasks, workspaces
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.state import tables
from agentogami.kernel.state.namespaces import NamespaceStore, _NamespaceTransaction
from agentogami.kernel.state.repositories import in_scope


class SandboxOutputs:
    """Constructor-bound host service; never handed to a capability/client.

    Caller supplies raw host artifacts, units and runtime fence. The current
    redeemed EXECUTE and admitted row, rather than callback arguments, authorize
    the fixed task/op paths. Scratch is offered only, never applied to `files`.
    """
    def __init__(self, *, units, fence, artifacts, task, image_digest, execution_scope=None, skill_files=None, writes=None,
                 manifest_limit=None):
        self.units, self.fence, self.artifacts = units, fence, artifacts
        # The host's owned write port (None for a custom store: the bytes-first path is kept) and the
        # task-output blobs written but not yet published by their `files` insert.
        self.writes, self._written = writes, {}
        self.task, self.image_digest = task, image_digest
        self._inputs = {}  # private, one original snapshot per live execution
        self.execution_scope = execution_scope
        self._code_request = None
        # Constructor-only exact compose snapshots. Never supplied by a model,
        # scratch offer, task path or callback after the pin verification.
        self._skill_files = {} if skill_files is None else dict(skill_files)
        self._skill_refs = None
        # A workbench run's read-only copy-free view of the client's uploads (hosts/workbench_inputs.py): the staged
        # ExecFiles, {path: (artifact_id, ref)} of each upload, and the listing's bytes; read once per execution. They fit in
        # the operator's `manifest_limit_bytes` (the backend's own ceiling, given by the route); None stages none.
        self._input_refs, self._input_docs, self._listing = None, {}, None
        # The try transcripts a workbench run stages (those that fit) and the listing of the rest, (ExecFile, bytes) or None
        self._try_refs, self._try_listing = (), None
        self.manifest_limit = manifest_limit

    def _live(self, *, expected=None, monitor=False):
        authority, call = namespace_context()
        action = authorized_action()
        if (authority is None or call is None or not authority.active or not call.active
                or call.authority is not authority or call.task.done()
                or (not monitor and call.task is not asyncio.current_task())
                or authority.capability != 'exec' or authority.effect is not EffectClass.EXECUTE
                or authority.cancelled() or authority.deps.stop.is_set() or action is None
                or action.prepared.tool not in {'run_in_sandbox', 'run_code', 'install_packages', 'test_scaffold'} or action.prepared.effect is not EffectClass.EXECUTE
                # Guard keys use the SDK run ID; prepared/operation keys use
                # the durable runtime ID. The redeemed authority binds both.
                or action.prepared.call_key != (authority.deps.identity.run_id, authority.key[1])
                or action.generation != authority.deps.identity.generation
                or action.prepared.args.get('task') != self.task
                or action.prepared.resource_key != 'exec:task:' + self.task
                or expected is not None and (authority, call, action) != expected):
            raise GuardViolation('sandbox output requires its live redeemed execution')
        return authority, call, action

    async def _proof(self, uow, active, *, monitor=False, nested=False):
        if nested:
            authority, call, action = active
            if (not authority.active or not call.active or call.task.done()
                    or call.authority is not authority or authority.cancelled() or authority.deps.stop.is_set()
                    or action.prepared.tool != 'run_code'):
                raise GuardViolation('run_code parent authority has ended')
        else:
            authority, _, action = self._live(expected=active, monitor=monitor)
        identity = authority.deps.identity
        run = await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if self.execution_scope is not None:
            from agentogami.kernel.policy.revisions import current_revision
            await current_revision(uow)  # before operation/task locks, also on monitor rechecks
        if (run.principal != identity.principal or run.session_id != identity.session_id
                or run.cancel_requested or run.status.value != 'running'):
            raise GuardViolation('sandbox output run changed')
        row = (await uow.session.execute(select(tables.operations).where(
            *in_scope(tables.operations, uow.scope), tables.operations.c.op_id == action.prepared.op_id,
            tables.operations.c.run_id == identity.run_id).with_for_update())).mappings().first()
        prepared = action.prepared.model_dump(mode='json')
        if (row is None or row['status'] != 'admitted' or row['generation'] != identity.generation
                or row['tool_call_id'] != action.prepared.call_key[1]
                or any(row[key] != prepared[key] for key in ('tool', 'tool_version', 'effect', 'args',
                    'resource_key', 'preconditions', 'digest'))):
            raise GuardViolation('sandbox output differs from admitted execution')
        principal = identity.principal
        task = (await uow.session.execute(select(tasks).where(*in_scope(tasks, uow.scope),
            tasks.c.task_id == self.task, or_(tasks.c.owner_subject_id == principal.subject_id,
                tasks.c.members.contains([principal.subject_id]))).with_for_update())).mappings().first()
        if task is None:
            raise GuardViolation('sandbox output task is unavailable')
        if self.execution_scope is not None:
            tool = self.execution_scope.registry.resolve(action.prepared.tool)
            # RF-19 review round 2, R2: `running` is `check()` for every task but the workbench, whose recheck reads only what
            # can change after admission, in constant work per staged file (hosts/task_execution.py).
            recheck = getattr(self.execution_scope, 'running', None) or self.execution_scope.check
            await recheck(uow, run, action.prepared, tool)
        elif action.prepared.preconditions.get('scope_operation') is not None:
            raise GuardViolation('sandbox task scope authority is unavailable')
        if not nested:
            self._live(expected=active, monitor=monitor)
        return run

    def _request(self, principal, req, active):
        authority, _, action = active
        if action.prepared.tool in {'run_code', 'install_packages', 'test_scaffold'} and (self._code_request is None
                or req.model_copy(update={'files': ()}) != self._code_request):
            raise GuardViolation('run_code sandbox request changed')
        if (principal != authority.deps.identity.principal or req.op_id != action.prepared.op_id
                or req.image_digest != self.image_digest
                or req.egress_hosts != tuple(action.prepared.preconditions.get('egress_hosts', ()))
                or req.egress_hosts and self.execution_scope is None
                or 'image_digest' in action.prepared.preconditions
                    and action.prepared.preconditions['image_digest'] != req.image_digest
                or action.prepared.tool == 'run_in_sandbox' and tuple(action.prepared.args['argv']) != req.argv):
            raise GuardViolation('sandbox output request changed')

    async def manifest(self, principal, req):
        """Authoritative current files, read once per new call; never scratch paths."""
        active = self._live()
        self._request(principal, req, active)
        store = _OutputStore(self, active, {})
        files, revision, manifest = await _manifest(Workspace(store, artifacts=self.artifacts), self.task)
        files = _staged(files, active[2])
        # A tool's own tests (test_scaffold) see the client's uploads too, so a test can run the tool on the real sample
        fitting = (_workbench(active) and active[2].prepared.tool in ('run_code', 'run_in_sandbox', 'test_scaffold')
                   and self.manifest_limit is not None)
        transcripts = ()
        if fitting:
            # The platform's try transcripts are staged after the designer's own files and the uploads, as far as the
            # room allows (hosts/try_files.fit); they never take a run past the sandbox's ceiling (live run par-s2-p14-0202)
            from agentogami.hosts.try_files import in_tries
            transcripts = tuple(f for f in files if in_tries(f.path))
            files = tuple(f for f in files if not in_tries(f.path))
        if self._skill_refs is None:
            refs = []
            for path, data in sorted(self._skill_files.items()):
                _path(path)
                if path in manifest or type(data) is not bytes:
                    raise GuardViolation('skill inputs collide with current task files')
                refs.append(ExecFile(path=path, ref=await self._put(active, data)))
            self._skill_refs = tuple(refs)
        if set(manifest) & {f.path for f in self._skill_refs}:
            raise GuardViolation('skill inputs collide with current task files')
        if fitting:
            if self._input_refs is None:
                used = sum(_cost(f) for f in (*files, *self._skill_refs))
                self._input_refs = await self._workbench_inputs(active, manifest, self.manifest_limit - used)
                used += sum(_cost(f) for f in self._input_refs)
                self._try_refs = await self._fit_transcripts(active, transcripts, self.manifest_limit - used)
            if set(manifest) & {f.path for f in self._input_refs}:
                raise WorkbenchInputsMoved('a workbench file took the name of a staged upload before launch')
            transcripts = self._try_refs
        inputs = self._input_refs or ()
        files = tuple(sorted((*files, *self._skill_refs, *inputs, *transcripts), key=lambda f:f.path))
        proof = {'op_id': req.op_id, 'input_files_revision': revision,
            'input_manifest': manifest, 'input_files': [f.model_dump(mode='json') for f in files]}
        if self._skill_refs:
            proof['skill_inputs'] = [f.model_dump(mode='json') for f in self._skill_refs]
        if inputs:
            proof['workbench_inputs'] = [f.model_dump(mode='json') for f in inputs]
        prior = self._inputs.setdefault(req.op_id, proof)
        if prior != proof:
            if _workbench(active):
                raise WorkbenchInputsMoved('workbench files changed before launch')
            raise GuardViolation('sandbox input manifest revision changed during execution')
        return files

    async def _workbench_inputs(self, active, manifest, room):
        """The uploads of this workbench's workspace, staged read-only under work/inputs/ with the listing
        (hosts/workbench_inputs.py). The workspace is the host-made workbench task's own; the uploads are read in the run's
        client and tenant, for its person, from this workspace's design conversations only."""
        from agentogami.capabilities.tasks.workbench import is_workbench
        from agentogami.hosts import workbench_inputs
        identity = active[0].deps.identity
        principal = identity.principal
        scope = Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        async with self.units(scope) as uow:
            await self._proof(uow, active)
            task = (await uow.session.execute(select(tasks).where(*in_scope(tasks, scope),
                tasks.c.task_id == self.task))).mappings().first()
            if task is None or not is_workbench(dict(task)):
                raise GuardViolation('workbench inputs require the host-made workbench task')
            documents = await workbench_inputs.read_documents(uow, principal, task['source_message']['workspace_id'],
                                                              identity.session_id)
        staged, skipped, self._listing = workbench_inputs.plan(documents, existing_paths=set(manifest), room=room)
        if self._listing is None:   # no uploads, or no room for even the listing: the run stages none
            return ()
        listed = await self._put(active, self._listing)
        self._input_docs = {item['path']: (item['artifact_id'], item['ref']) for item in staged}
        return (ExecFile(path=workbench_inputs.LISTING, ref=listed),
                *(ExecFile(path=item['path'], ref=item['ref']) for item in staged))

    async def _fit_transcripts(self, active, transcripts, room):
        """The try transcripts that fit in `room` (newest first) and, when some do not, the listing that names them
        (hosts/try_files.fit), saved as the run's own artifact like the uploads' listing. The transcripts themselves are
        workbench files, staged and read as every workbench file is. Only the host writes under work/tries/, and only
        `<n>.json` (hosts/try_files.py), so the listing's name is never a workbench file's; were it one, the sandbox refuses the
        two by name (adapters/execution._manifest_paths)."""
        from agentogami.hosts import try_files
        staged, listing = try_files.fit(transcripts, room)
        if listing is None:
            return staged
        file = ExecFile(path=try_files.NOT_STAGED, ref=await self._put(active, listing))
        self._try_listing = (file, listing)
        return (*staged, file)

    async def _input_blob(self, uow, active, file):
        """The bytes of one staged upload or of the listing, only while the upload is still this person's in this scope."""
        from agentogami.hosts.workbench_inputs import LISTING
        if file.path == LISTING:
            data = await self.artifacts.open(file.ref)
            if data != self._listing:
                raise GuardViolation('workbench input listing changed')
            return data
        artifact_id, ref = self._input_docs[file.path]
        principal = active[0].deps.identity.principal
        sources, artifacts = tables.attachment_sources, tables.artifacts
        found = (await uow.session.execute(select(sources.c.artifact_id).join(artifacts,
            (artifacts.c.artifact_id == sources.c.artifact_id) & (artifacts.c.client_id == sources.c.client_id)
            & (artifacts.c.tenant_id == sources.c.tenant_id)).where(*in_scope(sources, uow.scope),
            sources.c.artifact_id == artifact_id, sources.c.owner == principal.subject_id,
            artifacts.c.owner == principal.subject_id, artifacts.c.name == ref.name, artifacts.c.sha256 == ref.sha256,
            artifacts.c.size == ref.size))).first()
        if found is None or ref != file.ref:
            raise UploadRemoved('a staged upload is no longer the workspace\'s before launch')
        data = await self.artifacts.open(file.ref)
        if hashlib.sha256(data).hexdigest() != ref.sha256 or len(data) != ref.size:
            raise GuardViolation('workbench input bytes differ from the upload')
        return data

    async def authorize(self, req):
        # Docker's retained monitor inherits this call's context. It can only
        # recheck this immutable request while the original redeemed call lives;
        # output writes still require the original asyncio task.
        active = self._live(monitor=True)
        if active[1].task is not asyncio.current_task():
            principal = active[0].deps.identity.principal
            self._request(principal, req, active)
            snapshot = self._inputs.get(req.op_id)
            if snapshot is None or snapshot['input_files'] != [f.model_dump(mode='json') for f in req.files]:
                raise GuardViolation('sandbox monitor lacks its original manifest')
            async with self.units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
                await self._proof(uow, active, monitor=True)
            return principal
        principal = self._live()[0].deps.identity.principal
        if req.files != await self.manifest(principal, req):
            if _workbench(self._live()):
                raise WorkbenchInputsMoved('workbench files changed before launch')
            raise GuardViolation('sandbox files differ from the authoritative manifest')
        return principal

    async def approve_egress(self, req, principal):
        from datetime import datetime
        from agentogami.adapters.egress_broker import Policy
        active = self._live(monitor=True)
        self._request(principal, req, active)
        if self.execution_scope is None:
            raise GuardViolation('sandbox egress lacks task scope authority')
        scope = active[2].prepared.preconditions.get('execution_scope')
        if scope is None:
            raise GuardViolation('sandbox egress requires an approved task scope')
        async with self.units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            await self._proof(uow, active, monitor=True)
        return Policy(tuple(req.egress_hosts), datetime.fromisoformat(scope['expires_at'].replace('Z', '+00:00')).timestamp())

    async def read_blob(self, principal, file):
        active = self._live()
        if principal != active[0].deps.identity.principal:
            raise GuardViolation('sandbox manifest principal changed')
        scope = Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        async with self.units(scope) as uow:
            await self._proof(uow, active)
            if self._try_listing is not None and file == self._try_listing[0]:   
                data = await self.artifacts.open(file.ref)
                if data != self._try_listing[1]:
                    raise GuardViolation('workbench transcript listing changed')
                await self._proof(uow, active)
                return data
            if self._input_refs is not None and file in self._input_refs:
                data = await self._input_blob(uow, active, file)
                await self._proof(uow, active)
                return data
            if self._skill_refs is not None and file in self._skill_refs:
                data = await self.artifacts.open(file.ref)
                if data != self._skill_files[file.path]:
                    raise GuardViolation('skill input blob differs from its exact pin snapshot')
                await self._proof(uow, active)
                return data
            state = (await uow.session.execute(select(workspaces.c.manifest).where(
                *in_scope(workspaces, scope), workspaces.c.task_id == self.task))).scalar_one_or_none()
            key = None if state is None else state.get(file.path)
            row = (await uow.session.execute(select(files).where(*in_scope(files, scope),
                files.c.task_id == self.task, files.c.file_id == key, files.c.path == file.path,
                files.c.blob_name == file.ref.name, files.c.sha256 == file.ref.sha256,
                files.c.size == file.ref.size, files.c.deleted.is_(False)))).mappings().first()
            if row is None:
                if _workbench(active):   # a parallel write replaced it while this run was staging (RF-19b)
                    raise WorkbenchInputsMoved('a staged workbench file changed before launch')
                raise GuardViolation('sandbox file is not a current owned task file')
            data = await self.artifacts.open(file.ref)
            await self._proof(uow, active)
        return data

    @staticmethod
    def mask(data):
        """The runner calls this on stdout and stderr before it hands them to `promote` (P1-02): output the
        code already produced is stored with its credential-looking lines withheld, never refused, and bytes that are
        not UTF-8 are replaced, so storing it cannot end the operation unknown. Replacing can make a stream larger,
        so the runner (`sandbox_runner._masked_outputs`) cuts the two together back to the 5,000,000-byte ceiling
        `promote` enforces and marks the result truncated. `promote` itself stays strict."""
        return mask_credentials(data.decode('utf-8', errors='replace')).encode('utf-8')

    async def promote(self, principal, req, outputs, scratch):
        active = self._live()
        self._request(principal, req, active)
        prefix = '.execution/' + hashlib.sha256(req.op_id.encode()).hexdigest()
        expected = {prefix + '/stdout.txt', prefix + '/stderr.txt'}
        if (set(outputs) != expected or any(type(data) is not bytes for data in outputs.values())
                or sum(map(len, outputs.values())) > 5_000_000):  # OBSERVED Hermes spill ceiling.
            raise GuardViolation('sandbox output plan refused')
        # Strict UTF-8; never replace bytes and claim that the spill is exact.
        changes = {path: {'content': data.decode('utf-8'), 'base_hash': None} for path, data in outputs.items()}
        store = _OutputStore(self, active, outputs, request=req)
        workspace = Workspace(store, artifacts=_OutputArtifacts(self, active, outputs))
        write_key = 'execution-output:' + req.op_id
        await workspace.write_many(self.task, changes, write_key=write_key)
        # A later approved edit must neither change this immutable receipt nor
        # be overwritten by replay. The original history row owns these bytes.
        refs = []
        async with store.transaction() as tx:
            for path, data in sorted(outputs.items()):
                row = await tx.get('files', _file_id(self.task, write_key, path))
                if (row is None or row['task_id'] != self.task or row['path'] != path
                        or row['sha256'] != hashlib.sha256(data).hexdigest() or row['size'] != len(data)):
                    raise GuardViolation('sandbox output receipt is unavailable')
                refs.append(ExecFile(path=path, ref=BlobRef(name=row['blob_name'], sha256=row['sha256'], size=row['size'])))
        for path, data in scratch.items():
            _path(path)
            if path in expected or type(data) is not bytes:
                raise GuardViolation('sandbox scratch offer refused')
            ref = await self._put(active, data)
            refs.append(ExecFile(path=path, ref=ref))
        return tuple(refs)

    async def _put(self, active, data, *, publish=True):
        """Save `data` and return its BlobRef. With the owned port the intent is committed and the bytes are
        written before this returns; `publish=False` leaves the intent pending for the caller's metadata unit
        (`_OutputTransaction.insert` of a `files` row, whose COMMIT checks the live execution again), otherwise
        it publishes in the post-write `_proof` unit. A refusal or cancel in between leaves it pending."""
        principal = active[0].deps.identity.principal
        scope = Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        if self.writes is None:
            async with self.units(scope) as uow:
                await self._proof(uow, active)
                ref = await self.artifacts.put(scope, data, 'application/octet-stream')
                await self._proof(uow, active)
            return ref

        async def authority(uow):
            await self._proof(uow, active)
        blob = await write_owned(self.writes, self.units, scope, active[0].deps.identity, data, authority)
        if not publish:
            self._written[blob.ref.name] = blob
            return blob.ref
        async with self.units(scope) as uow:
            await self._proof(uow, active)
            await publish_owned(uow, blob)
        return blob.ref


class WorkbenchInputsMoved(ExecutionNotStarted):
    """RF-19b (final review M3): another design conversation of the same workspace changed the workbench's files while this
    workbench run was being prepared. Raised by the manifest, file and authority rechecks, which also run after the launch
    intent (adapters/execution._launch rechecks authority after journal.begin). Only BEFORE the intent is it true that
    nothing was journaled or started: there it is a clean no-effect refusal the model can act on (an ExecutionNotStarted).
    Raised after the intent, _launch turns it into a GuardViolation, so the journal and the recovery rule decide (review F1;
    I7). Every other task keeps its GuardViolation here."""
    model_reason = ("Another call changed the workbench's files while this run was being prepared, so nothing ran. Run it "
                    "again; calls on one workbench go best one after another.")


class UploadRemoved(WorkbenchInputsMoved):
    """One of the client's uploads staged for this workbench run was removed (or is no longer this person's) while the
    run was being prepared: it is read again under the person's tenancy as it is staged, before the launch intent, so nothing
    ran."""
    model_reason = ("One of the client's uploaded files was removed while this run was being prepared, so nothing ran. Run it "
                    "again; ws_list on the workbench shows the uploaded files there now.")


def _cost(file):
    return file.ref.size + len(file.path.encode('utf-8'))   # as adapters/execution._manifest_paths counts a staged file


def _workbench(active):
    """Whether the live execution is a workbench run (its trusted, digest-bound preconditions say so)."""
    return active[2].prepared.preconditions.get('workbench') is True


def _staged(files, action):
    """The current files staged into a run. RF-19 review round 2, R2: a workbench run gets no earlier run's saved output
    (.execution/): the brain reads a run's output from its tool result, and staging them made every run stage more. Every
    other task stages its whole folder, as before."""
    if action.prepared.preconditions.get('workbench') is True:
        return tuple(file for file in files if not file.path.startswith('.execution/'))
    return files


async def _manifest(workspace, task):
    async with workspace._store.transaction() as tx:
        state = await workspace._state(tx, task)
        result = []
        for path in sorted({} if state is None else state['manifest']):
            row = await workspace._file(tx, task, state, path)
            result.append(ExecFile(path=path, ref=BlobRef(name=row['blob_name'], sha256=row['sha256'], size=row['size'])))
        return tuple(result), 0 if state is None else state['files_revision'], {} if state is None else dict(state['manifest'])


class _OutputArtifacts:
    def __init__(self, owner, active, outputs):
        self.owner, self.active, self.outputs = owner, active, outputs

    async def put(self, scope, data, media_type):
        principal = self.active[0].deps.identity.principal
        if scope != Scope(client_id=principal.client_id, tenant_id=principal.tenant_id) or data not in self.outputs.values():
            raise GuardViolation('sandbox output artifact plan changed')
        return await self.owner._put(self.active, data, publish=False)  # published by its files insert


class _OutputStore:
    def __init__(self, owner, active, outputs, request=None):
        self.owner, self.active, self.outputs = owner, active, outputs
        self.request = request
        self.base = NamespaceStore('tasks', task_tables(), units=owner.units,
            fence=self._fence, authority=namespace_context)

    def __getattr__(self, name):
        return getattr(self.base, name)

    def _authority(self):
        return self.owner._live(expected=self.active)[0]

    @property
    def current(self):
        deps = self._authority().deps
        return CapabilityStoreContext(principal=deps.identity.principal, session_id=deps.identity.session_id,
            run_id=deps.identity.run_id, scope=deps.scope)

    async def _fence(self, uow, fence):
        return await self.owner._proof(uow, self.active)

    @asynccontextmanager
    async def transaction(self):
        authority = self._authority()
        tx = _OutputTransaction(self, authority, self.active[1])
        tx._check()
        principal = authority.deps.identity.principal
        async with self.owner.units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            tx._unit = uow
            uow.before_commit(tx._before_commit)
            try:
                await tx._write()  # replay/read still requires the current admitted operation/ACL.
                yield tx
            finally:
                tx._body_open = False
        tx._closed = True


class _OutputTransaction(_NamespaceTransaction):
    """Same SQL writer; a host-only exact plan replaces generic write permission."""
    async def _write(self):
        first = not self._fenced
        await super()._write()
        request = self._store.request
        if not first or request is None:
            return
        # 04.90: the run/operation/task locks acquired by _proof are retained
        # until this transaction commits. Read the actual workspace revision;
        # never infer it from max(file revisions), which loses empty/deleted
        # history. A replay retains its original immutable receipt.
        prior = await self.list('files', equal={'task_id': self._store.owner.task,
            'write_key': 'execution-output:'+request.op_id}, limit=2)
        self._execution_proof = None
        if prior:
            if len(prior) != 2 or prior[0]['receipt'] != prior[1]['receipt']:
                raise GuardViolation('sandbox output receipt is incomplete')
            proof = prior[0]['receipt'].get('execution')
            if proof is not None and (proof['op_id'] != request.op_id
                    or _copy(proof['input_files']) != [f.model_dump(mode='json') for f in request.files]):
                raise GuardViolation('sandbox replay input manifest changed')
            return  # Legacy receipts remain replayable, but carry no verification proof.
        # _proof holds the same task lock completion uses until this COMMIT.
        # Refuse new publication after any wait, without denying manifest/blob
        # inspection or immutable output replay. Execution may already have
        # happened: propagate refusal, retaining its unresolved journal/outcome.
        if (await self.get('tasks', self._store.owner.task))['state'] == 'done':
            raise GuardViolation('completed task workspace is immutable')
        if self._store.active[2].prepared.tool in {'run_code', 'install_packages'} or _workbench(self._store.active):
            # Nested governed writes may advance the current workspace. Preserve
            # only the immutable launch snapshot; it is never verification proof
            # for the later workspace (verification accepts run_in_sandbox only).
            # RF-19b (final review M3): a workbench run_in_sandbox takes this path too. Another design conversation of the
            # same workspace may write the workbench or save its own run's outputs while this run is in flight (calls of ONE
            # run never overlap: dispatch holds the run's admission lock to outcome COMMIT). The exact-revision comparison
            # below exists to make run_in_sandbox outputs verification evidence, which a workbench never is (no done
            # criteria; verification_execution.sandbox_evidence re-checks exact revisions itself and refuses a mismatch), and
            # it turned such a finished run uncertain. The recorded proof stays the true launch snapshot. Every other task
            # keeps the comparison unchanged.
            original = self._store.owner._inputs.get(request.op_id)
            if (original is None or original['op_id'] != request.op_id
                    or original['input_files'] != [f.model_dump(mode='json') for f in request.files]):
                raise GuardViolation('run_code launch manifest is unavailable')
            self._execution_proof = original
            return
        state = await self.get('workspaces', self._store.owner.task)
        manifest = {} if state is None else dict(state['manifest'])
        actual = []
        for path, file_id in sorted(manifest.items()):
            row = await self.get('files', file_id)
            if row is None or row['deleted'] or row['task_id'] != self._store.owner.task or row['path'] != path:
                raise GuardViolation('sandbox input manifest is unavailable')
            actual.append(ExecFile(path=path, ref=BlobRef(name=row['blob_name'], sha256=row['sha256'], size=row['size'])))
        skill_refs = self._store.owner._skill_refs or ()
        combined = tuple(sorted((*_staged(tuple(actual), self._store.active[2]), *skill_refs), key=lambda f:f.path))
        if set(manifest) & {f.path for f in skill_refs} or combined != request.files:
            raise GuardViolation('sandbox input manifest changed during execution')
        current = {'op_id': request.op_id,
            'input_files_revision': 0 if state is None else state['files_revision'],
            'input_manifest': manifest, 'input_files': [f.model_dump(mode='json') for f in request.files]}
        if skill_refs:
            current['skill_inputs'] = [f.model_dump(mode='json') for f in skill_refs]
        original = self._store.owner._inputs.get(request.op_id)
        if original is not None and original != current:
            raise GuardViolation('sandbox input manifest revision changed during execution')
        # Legacy direct promotion/recovery without the original captured revision
        # can publish outputs, but it cannot invent positive verification evidence.
        self._execution_proof = original

    def _check(self, *, write=False, commit=False):
        super()._check(commit=commit)
        self._store.owner._live(expected=self._store.active)

    async def insert(self, table, values):
        allowed = self._store.outputs
        if values.get('task_id') != self._store.owner.task:
            raise GuardViolation('sandbox output cannot change tasks')
        blob = None
        if table == 'files':
            path = values.get('path')
            data = allowed.get(path)
            if (data is None or values.get('write_key') != 'execution-output:' + self._store.active[2].prepared.op_id
                    or values.get('sha256') != hashlib.sha256(data).hexdigest() or values.get('size') != len(data)):
                raise GuardViolation('sandbox output file is outside its plan')
            if self._store.owner.writes is not None:
                blob = self._store.owner._written.pop(values.get('blob_name'), None)
                if blob is None:
                    raise GuardViolation('sandbox output file lacks its owned write')
            if self._execution_proof is not None:
                if (self._store.active[2].prepared.tool == 'run_in_sandbox' and not _workbench(self._store.active)
                        and values['receipt']['files_revision'] != self._execution_proof['input_files_revision']+1):
                    raise GuardViolation('sandbox output revision differs from its input proof')
                values = {**values, 'receipt': {**values['receipt'], 'execution': _copy(self._execution_proof)}}
        elif table != 'workspaces' or set(values.get('manifest', {})) != set(allowed):
            raise GuardViolation('sandbox output cannot insert arbitrary capability state')
        row = await super().insert(table, values)
        if table == 'files' and blob is not None:
            await publish_owned(self._unit, blob)  # the intent turns published with the files row
        return row

    async def compare_and_set(self, table, key, *, expected_revision, values):
        if table != 'workspaces' or key != self._store.owner.task:
            raise GuardViolation('sandbox output can update only its workspace index')
        before = await self.get(table, key)
        manifest = values.get('manifest', {})
        allowed = self._store.outputs
        prior = before['manifest']
        dropped = set()
        if self._store.active[2].prepared.preconditions.get('workbench') is True:
            # RF-19 review round 2, R4: the workbench's list keeps the outputs of its newest RETAINED_RUNS runs (this one
            # included). Older output entries leave the list only: their files rows, blobs and receipts stay (task file history
            # keeps every blob: hosts/task_artifacts.task_artifact_names), so no receipt breaks and the cap stays true of the list.
            dropped = await self._older_outputs(prior, allowed)
            manifest = {path: value for path, value in manifest.items() if path not in dropped}
            values = {**values, 'manifest': manifest}
        if (set(manifest) != (set(prior) - dropped) | set(allowed)
                or any(manifest[path] != value for path, value in prior.items() if path not in allowed and path not in dropped)):
            raise GuardViolation('sandbox output cannot replace other workspace files')
        return await super().compare_and_set(table, key, expected_revision=expected_revision, values=values)

    async def _older_outputs(self, prior, allowed):
        """The `.execution/` entries of `prior` beyond the newest RETAINED_RUNS - 1 earlier runs (newest by the files revision
        that saved them); the run being saved (`allowed`) is the newest."""
        from agentogami.capabilities.tasks.workbench import RETAINED_RUNS
        runs = {}
        for path, file_id in prior.items():
            if not path.startswith('.execution/') or path in allowed:
                continue
            row = await self.get('files', file_id)
            if row is None or row['task_id'] != self._store.owner.task or row['path'] != path:
                raise GuardViolation('sandbox output index is unavailable')
            folder = path.rsplit('/', 1)[0]
            runs[folder] = max(runs.get(folder, 0), row['files_revision'])
        kept = set(sorted(runs, key=lambda folder: (runs[folder], folder), reverse=True)[:RETAINED_RUNS - 1])
        return {path for path in prior if path.startswith('.execution/') and path not in allowed
                and path.rsplit('/', 1)[0] not in kept}
