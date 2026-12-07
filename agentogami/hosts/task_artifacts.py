"""04.45 / design4.4,8.1: private task artifact guard and retention.

Only hosts bind this handle to the exact shipped tasks descriptor. Byte writes
take the run fence, never a budget/policy lock; workspace metadata commits later.
Collection remains host-only and uses the existing caller-selected grace period.

item 10 S3: `OwnedArtifactWrites` is the trusted host's owned write port
(`kernel.dispatch.write_intents.OwnedWritePort`). After dispatch committed the
write intent, ONE worker thread (`finish_thread`, drained across repeated
cancellation) enters the actual `WorkspaceStore.writer` of the run's verified
origin, rechecks the persisted owner binding (the writer itself refuses a
preparing/retiring marker after acquiring the OS lock) and only then performs
the adapter's exact planned write. No filesystem lock crosses an await. The
reference union retains every pending and published intent's final and
temporary names, so the sweep never collects bytes an intent owns.

item 10 S4b: with that port `GuardedTaskArtifacts.put` (and, through
`write_owned`/`publish_owned`, the skill-task writer) no longer holds the run
fence around the bytes. (1) A unit with the caller's real authority commits the
pending intent; (2) the port writes exactly that plan with no unit open; (3) the
caller's metadata unit publishes the SAME intent beside its `files` row. The
task path hands the written blob to its metadata unit through the live call's
ledger (`publishing` wraps the task mutation fence); a skill task publishes at
its own `files` insert. A failure anywhere after (1) leaves the intent pending.
"""
import asyncio
from dataclasses import dataclass, field

from sqlalchemy import Text, and_, any_, bindparam, or_, select
from sqlalchemy.dialects.postgresql import ARRAY

from agentogami.contracts import ArtifactStore, BlobRef, EffectClass, ExecResult, GuardViolation, RunFence, Scope
from agentogami.hosts.task_schema import files, tasks
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.write_intents import WriteIntent, insert_intent, intent_names, new_intent, publish_intent
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy.workspace_publication import read_origin
from agentogami.kernel.state.repositories import artifact_names


def task_artifact_names(units, client_id):
    """Fail-closed union of core artifacts and ALL committed task file history."""
    core = artifact_names(units,client_id)
    system = Scope.system(client_id)
    async def referenced(names):
        named = await core(names)
        if not names:
            return named
        async with units(system) as uow:
            # A pending or published write intent owns its final and temp names.
            named.update(await intent_names(uow, list(names)))
            found = await uow.session.execute(select(files.c.blob_name).where(
                files.c.client_id == system.client_id,
                files.c.blob_name == any_(bindparam("names",list(names),type_=ARRAY(Text)))))
            named.update(found.scalars())
            # 04.53 scratch offers are not workspace writes. Their sole durable
            # owner is the execution receipt. Retain only this client's offered
            # names, including historical receipts; never return foreign names.
            from agentogami.capabilities.exec.journal import journal
            candidates = await uow.session.execute(select(journal.c.result).where(
                journal.c.client_id == system.client_id, journal.c.result.is_not(None),
                or_(*(journal.c.result.contains({'scratch_files': [{'ref': {'name': name}}]}) for name in names))))
            wanted = set(names)
            for payload in candidates.scalars():
                named.update(file.ref.name for file in ExecResult.model_validate(payload).scratch_files
                    if file.ref.name in wanted)
        return named
    return referenced


class OwnedArtifactWrites:
    """owned write port on the host's one FilesystemArtifactStore and the kernel's ProductServices.

    """

    def __init__(self, artifacts, products):
        if not (callable(getattr(artifacts, "_plan_owned", None)) and callable(getattr(artifacts, "_write_owned", None))):
            raise TypeError("owned writes require the native filesystem artifact store")
        self._artifacts, self._products = artifacts, products

    async def plan(self, scope, data):
        return await self._artifacts._plan_owned(scope, data)

    async def write(self, scope, workspace, intent, data):
        from agentogami.hosts.workspace_binding import finish_thread
        if not isinstance(intent, WriteIntent):
            raise GuardViolation("an owned write takes its committed intent")
        return await finish_thread(self._write_now, scope, workspace, intent, data)

    def _write_now(self, scope, workspace, intent, data):
        from agentogami.adapters.artifacts.filesystem import PlannedBlob
        if not isinstance(scope, Scope) or scope.tenant_id is None:
            raise GuardViolation("an owned write takes its run's tenant scope")
        plan = PlannedBlob(intent.blob_name, intent.temporary_name, intent.sha256, intent.size)
        if workspace is None:
            return self._artifacts._write_owned(plan, data)  # unproved origin: no workspace to fence
        if not isinstance(workspace, WorkspaceAttribution):
            raise GuardViolation("an owned write origin is verified workspace attribution")
        workspace = WorkspaceAttribution.model_validate(workspace.model_dump())
        if (workspace.client_id, workspace.tenant_id) != (scope.client_id, scope.tenant_id) or workspace.kind != "user":
            raise GuardViolation("owned write workspace scope differs")
        binding = {"client_id": workspace.client_id, "tenant_id": workspace.tenant_id,
                   "subject_id": workspace.subject_id}
        store = None if self._products is None else self._products.store()
        if store is None:
            raise GuardViolation("owned write workspace custody is unavailable")
        from brain.ext.workspace import WorkspaceError  # 05.49: only a run with a workspace has a product layer
        unreadable = (KeyError, OSError, UnicodeError, ValueError, TypeError, RecursionError)
        try:
            store.status_projection(workspace.workspace_id)  # canonical location before its lock
        except unreadable:
            raise GuardViolation("owned write workspace is unavailable") from None
        try:
            with store.writer(workspace.workspace_id):  # refuses preparing/retiring AFTER the OS lock
                try:
                    owner = store.status(workspace.workspace_id).get("principal")
                except unreadable:
                    raise GuardViolation("owned write workspace is unavailable") from None
                if owner != binding:
                    raise GuardViolation("owned write workspace owner differs")
                # Every create/write/fsync/link/unlink of the plan happens here, under this writer.
                return self._artifacts._write_owned(plan, data)
        except WorkspaceError as error:  # only the writer's entry raises it: no byte was written
            if str(error).startswith("retryable:"):
                raise  # a busy writer; the pending intent stays custody, the caller's fallback applies
            raise GuardViolation(f"owned write refused: {error}") from None
        except KeyError:
            raise GuardViolation("owned write workspace is unavailable") from None


def owned_artifact_writes(artifacts, products):
    """The native kernel's owned write port, or None for a custom store without the private plan/write port
    (its bytes stay unattributed, so that deployment cannot claim complete workspace erasure)."""
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    if type(artifacts) is not FilesystemArtifactStore:
        return None
    return OwnedArtifactWrites(artifacts, products)


@dataclass(frozen=True, slots=True)
class OwnedBlob:
    """One owned write whose bytes exist but whose intent is still pending: what step (3) publishes."""

    intent: WriteIntent
    workspace: WorkspaceAttribution | None
    run_id: str

    @property
    def ref(self):
        return self.intent.ref


async def write_owned(writes, units, scope, identity, data, authority):
    """Steps (1) and (2) of an owned write. `authority(uow)` runs first in the intent's unit and is the caller's
    real fence and checks (it must take the run fence, which stages the origin's final lifecycle guard). The
    intent commits before any byte; an exception or unknown COMMIT raises with no byte and no second name. The
    port then writes exactly that plan with NO unit open. Publication is the caller's (`publish_owned`)."""
    intent = new_intent(await writes.plan(scope, data))
    async with units(scope) as uow:
        await authority(uow)
        workspace = await read_origin(uow, identity.run_id)
        # owner_subject_id is the RUN principal's subject (a trigger or service run may not be human);
        # the proven human owner is workspace_owner_subject_id, NULL for an unproved origin.
        await insert_intent(uow, intent, owner_subject_id=identity.principal.subject_id, workspace=workspace,
                            run_id=identity.run_id)
    ref = await writes.write(scope, workspace, intent, data)  # committed: only now may a byte exist
    if ref != intent.ref:
        raise GuardViolation("the owned write returned another blob than its intent planned")
    return OwnedBlob(intent, workspace, identity.run_id)


async def publish_owned(uow, blob):
    """Step (3), in the unit that commits the metadata (it holds the run fence and the lifecycle guard): the run
    must still have the origin the intent recorded, and exactly that pending intent becomes published."""
    if await read_origin(uow, blob.run_id) != blob.workspace:
        raise GuardViolation("the run's workspace origin changed during its owned write")
    await publish_intent(uow, blob.intent, workspace=blob.workspace, run_id=blob.run_id)


@dataclass(frozen=True,slots=True)
class GuardedTaskArtifacts:
    """Private ArtifactStore implementation; no raw store/session reaches tools."""
    _raw: ArtifactStore = field(repr=False)
    _units: object = field(repr=False)
    _fence: object = field(repr=False)
    _writes: object = field(default=None, repr=False, compare=False)
    _handed: object = field(default=None, repr=False, compare=False)

    def __init__(self,raw,*,units,fence,writes=None):
        object.__setattr__(self,"_raw",raw)
        object.__setattr__(self,"_units",units)
        object.__setattr__(self,"_fence",fence)
        # The host's owned write port, or None (a custom store keeps the bytes-first path).
        object.__setattr__(self,"_writes",writes)
        object.__setattr__(self,"_handed",{})  # id(call) -> (call, [OwnedBlob]); dropped with its call

    def _live(self,*,write=False,expected=None):
        authority, call = namespace_context()
        if (authority is None or call is None or not authority.active or not call.active
                or call.authority is not authority or call.task is not asyncio.current_task()
                or authority.capability != "tasks" or authority.cancelled() or authority.deps.stop.is_set()
                or (expected is not None and (authority is not expected[0] or call is not expected[1]))):
            raise GuardViolation("task artifacts require their live redeemed same-task call")
        if write and authority.effect not in (EffectClass.WRITE_IDEMPOTENT,EffectClass.WRITE_RECONCILABLE,EffectClass.WRITE_UNSAFE):
            raise GuardViolation("task artifact writes require current write authority")
        return authority,call

    async def put(self,scope,data,media_type):
        active = self._live(write=True)
        identity = active[0].deps.identity
        principal = identity.principal
        actual = Scope(client_id=principal.client_id,tenant_id=principal.tenant_id)
        if scope != actual:
            raise GuardViolation("task artifact scope is host-owned")
        async def authority(uow):
            run = await self._fence(uow,RunFence(run_id=identity.run_id,generation=identity.generation))
            self._live(write=True,expected=active)
            if run.principal != principal or run.session_id != identity.session_id or run.cancel_requested:
                raise GuardViolation("task artifact run owner/session/cancellation changed")
        if self._writes is not None:
            blob = await write_owned(self._writes,self._units,actual,identity,data,authority)
            self._live(write=True,expected=active)  # a cancel after the bytes leaves the intent pending
            self._hand_off(active[1],blob)
            return blob.ref
        async with self._units(actual) as uow:
            await authority(uow)
            ref = await self._raw.put(actual,data,media_type)
            self._live(write=True,expected=active)
        return ref

    def _hand_off(self,call,blob):
        for key,(held,_) in list(self._handed.items()):
            if not held.active:
                del self._handed[key]  # a call that ended unpublished: its intents stay pending custody
        self._handed.setdefault(id(call),(call,[]))[1].append(blob)

    async def publish_handed_off(self,uow,run):
        """Publish this live call's written blobs in `uow`, the task unit that commits their `files` rows."""
        _,call = namespace_context()
        held = None if call is None else self._handed.get(id(call))
        if held is None or held[0] is not call:
            return
        del self._handed[id(call)]
        for blob in held[1]:
            if blob.run_id != run.run_id:
                raise GuardViolation("task artifact belongs to another run")
            await publish_owned(uow,blob)

    def publishing(self,fence):
        """`fence` (the task mutation fence) that also publishes the call's written blobs once it passed."""
        if self._writes is None:
            return fence
        async def publishing_fence(uow,run_fence):
            run = await fence(uow,run_fence)
            await self.publish_handed_off(uow,run)
            return run
        return publishing_fence

    async def _owned(self,ref,active):
        principal = active[0].deps.identity.principal
        scope = Scope(client_id=principal.client_id,tenant_id=principal.tenant_id)
        async with self._units(scope) as uow:
            found = await uow.session.execute(select(files.c.file_id).select_from(files.join(tasks,and_(
                files.c.client_id == tasks.c.client_id, files.c.tenant_id == tasks.c.tenant_id,
                files.c.task_id == tasks.c.task_id))).where(
                files.c.client_id == principal.client_id,files.c.tenant_id == principal.tenant_id,
                or_(tasks.c.owner_subject_id == principal.subject_id,tasks.c.members.contains([principal.subject_id])),
                files.c.blob_name == ref.name,files.c.sha256 == ref.sha256,files.c.size == ref.size).limit(1))
            if found.first() is None:
                raise GuardViolation("task artifact reference is unavailable")
        self._live(expected=active)

    async def open(self,ref):
        active = self._live()
        ref = BlobRef.model_validate(ref)
        await self._owned(ref,active)
        data = await self._raw.open(ref)
        self._live(expected=active)
        await self._owned(ref,active)
        return data

    async def workbench_inputs(self,task_id):
        """What `ws_list` on the person's own workbench adds: the plan of the client's uploads a run stages under
        work/inputs/ (cleaned names, sizes, not-staged reasons; hosts/workbench_inputs.shown), read in the caller's scope for
        the caller only. None on any other task or with no uploads, so every other listing is unchanged."""
        from agentogami.capabilities.tasks.workbench import is_workbench
        from agentogami.hosts import workbench_inputs
        from agentogami.hosts.task_schema import workspaces
        from agentogami.kernel.state.repositories import in_scope
        active = self._live()
        identity = active[0].deps.identity
        principal = identity.principal
        async with self._units(Scope(client_id=principal.client_id,tenant_id=principal.tenant_id)) as uow:
            row = (await uow.session.execute(select(tasks).where(*in_scope(tasks,uow.scope),tasks.c.task_id == task_id,
                tasks.c.owner_subject_id == principal.subject_id))).mappings().first()
            if row is None:   # The conversation's own workbench before its first write lists the uploads as well
                workspace_id = await self._unopened(uow,identity,task_id)
            else:
                workspace_id = row["source_message"]["workspace_id"] if is_workbench(dict(row)) else None
            if workspace_id is None:
                return None
            documents = await workbench_inputs.read_documents(uow,principal,workspace_id,identity.session_id)
            manifest = (await uow.session.execute(select(workspaces.c.manifest).where(*in_scope(workspaces,uow.scope),
                workspaces.c.task_id == task_id))).scalar_one_or_none() or {}
        self._live(expected=active)
        if not documents:
            return None
        staged,skipped,_ = workbench_inputs.plan(documents,existing_paths=set(manifest))
        return workbench_inputs.shown(staged,skipped)

    async def unopened_workbench(self,task_id):
        """True when `task_id` is the workbench of this live call's design conversation and the host has not made it yet
        (it does at the first write, hosts/workbench.ensure_workbench), from trusted state only: a listing of it is then empty,
        never "no task with that id". False for any other id, made or not."""
        from agentogami.kernel.state.repositories import in_scope
        active = self._live()
        identity = active[0].deps.identity
        principal = identity.principal
        async with self._units(Scope(client_id=principal.client_id,tenant_id=principal.tenant_id)) as uow:
            if (await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks,uow.scope),
                    tasks.c.task_id == task_id))).first() is not None:
                return False
            found = await self._unopened(uow,identity,task_id)
        self._live(expected=active)
        return found is not None

    @staticmethod
    async def _unopened(uow,identity,task_id):
        """The workspace whose workbench `task_id` is, when that is this run's design conversation's workbench id (made or
        not; hosts/task_files.conversation_task), else None."""
        from agentogami.hosts.workbench import designer_workspace, workbench_id_for
        run = await uow.runs.get(identity.run_id)
        if run.principal != identity.principal or run.session_id != identity.session_id:
            raise GuardViolation("task artifact run owner/session changed")
        workspace_id = await designer_workspace(uow,run)
        return workspace_id if workspace_id is not None and workbench_id_for(run,workspace_id) == task_id else None

    async def conversation_task(self):
        """The task a read file tool (ws_read, ws_list, ws_grep, ws_glob) takes when the call leaves `task` out: this
        conversation's (hosts/task_files.conversation_task), for the live call's own run, from trusted state only. A refusal names
        the cause (no open task, or the open ones)."""
        active = self._live()
        identity = active[0].deps.identity
        principal = identity.principal
        from agentogami.hosts.task_files import conversation_task
        async with self._units(Scope(client_id=principal.client_id,tenant_id=principal.tenant_id)) as uow:
            run = await uow.runs.get(identity.run_id)
            if run.principal != principal or run.session_id != identity.session_id:
                raise GuardViolation("task artifact run owner/session changed")
            task = await conversation_task(uow, run)
        self._live(expected=active)
        return task

    async def collect_unreferenced(self,older_than):
        raise GuardViolation("task tools cannot collect artifacts")
