"""The host writes one file of the brain's workbench, the transcript of a `try_agent` try (hosts/agent_trial.py).

The file goes through the tasks capability's own writer (`capabilities/tasks/workspace.Workspace.write_many`, the single writer
of `cap_tasks.files` and `cap_tasks.workspaces`), under the brain's LIVE `try_agent` dispatch call, in the call's own task: the
store's authority is that call's (an admitted WRITE_RECONCILABLE operation of this run), never a boot-time or a model-named one.
Pattern of hosts/skill_task.py (`_SkillTaskStore`: a host's exact plan in place of the generic write permission):

* the plan is exactly one path under `work/tries/` with exactly these bytes; any other insert or manifest change is refused;
* each unit first fences the brain's run (`Runtime.fence`: lease generation, the run still running and not stopping), then checks
  that the task is THIS conversation's workbench and the person is still client staff in a person-started turn
  (`workbench.check_bound`), then the folder's room (`check_room`);
* the bytes follow the owned-write steps (intent, write, publish in the files row's unit) where the host has the owned port, so
  workspace deletion erases the file with the workbench;
* the write key is the try's, so a replay of the same try returns the first write's receipt and never a second file.
"""
from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager

from sqlalchemy import select

from agentogami.contracts import CapabilityStoreContext, GuardViolation, RunFence
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.namespaces import NamespaceStore, _NamespaceTransaction

TOOL = 'try_agent'
PREFIX = 'work/tries/'
# The folder is the host's alone, as work/inputs/ is the client's uploads (hosts/task_files.workbench_path refuses both
# to ws_write, ws_edit and run_code's file bridge), so a replay or a lookup never vouches for a file the brain wrote there
TRIES_REFUSAL = ("work/tries/ holds the platform's own transcripts of try_agent, read-only: read them there (run_code, ws_read), "
                 "and write your own files elsewhere under work/, for example work/notes/try-1.md.")


def in_tries(path) -> bool:
    """True for work/tries itself or anything under it, in any case."""
    folded = str(path).casefold()
    return folded == PREFIX[:-1] or folded.startswith(PREFIX)


# What a workbench run stages of the transcripts when they do not all fit in the sandbox's room for files. The name cannot
# be a try's (`<n>.json`), and nothing else writes under work/tries/ (TRIES_REFUSAL), so it never hides a workbench file.
NOT_STAGED = PREFIX + '_not_staged.txt'


def _cost(path, size):
    return size + len(path.encode('utf-8'))   # as adapters/execution._manifest_paths counts a staged file


def _newest_first(file):
    stem = file.path[len(PREFIX):].removesuffix('.json')
    return (0, -int(stem), file.path) if stem.isdigit() else (1, 0, file.path)


def fit(transcripts, room):
    """(staged, listing bytes or None) of the try transcripts `transcripts` (ExecFiles under work/tries/) in `room` bytes:
    newest first (the highest try number), each while it fits; when one does not, the listing (NOT_STAGED: names and sizes,
    never contents) is staged beside them if it fits, the oldest staged transcript making room for it if needed. Pure."""
    if sum(_cost(f.path, f.ref.size) for f in transcripts) <= room:
        return tuple(transcripts), None
    staged, skipped, total = [], [], 0
    for file in sorted(transcripts, key=_newest_first):
        cost = _cost(file.path, file.ref.size)
        if total + cost <= room:
            staged.append(file)
            total += cost
        else:
            skipped.append(file)
    while True:
        text = _listing(skipped)
        if total + _cost(NOT_STAGED, len(text)) <= room or not staged:
            break
        last = staged.pop()
        total -= _cost(last.path, last.ref.size)
        skipped.insert(0, last)
    if total + _cost(NOT_STAGED, len(text)) > room:
        return tuple(staged), None
    return tuple(sorted(staged, key=lambda f: f.path)), text


def _listing(skipped):
    lines = ["try_agent transcripts not staged in this run: the run's room for files is full. Read them with ws_read.", '']
    lines += [f"{f.path[len(PREFIX):]}  {f.ref.size:,} bytes" for f in sorted(skipped, key=_newest_first)]
    return ('\n'.join(lines) + '\n').encode('utf-8')


async def write_work_file(trials, path, text, *, write_key):
    """Write `text` at `path` (under work/tries/) of the workbench of `trials`' run (a `draft_trial.DraftTrials`); replaces the file
    a path already holds. Raises on any refusal; nothing is half written."""
    from agentogami.capabilities.tasks.workbench import workbench_task_id
    from agentogami.capabilities.tasks.workspace import Workspace
    from agentogami.hosts.task_artifacts import owned_artifact_writes
    from agentogami.hosts.workbench import ensure_workbench
    if not isinstance(path, str) or not path.startswith(PREFIX) or '..' in path.split('/'):
        raise GuardViolation('a try writes only its own transcript under work/tries/')
    principal = trials.identity.principal
    task = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, trials.workspace_id)
    async with trials.source.host.units(scope_of(principal)) as uow:
        run = await uow.runs.get(trials.identity.run_id)
        if not await ensure_workbench(uow, run, task, authority=trials.authority, tool=TOOL):
            raise GuardViolation('this conversation has no workbench')
    store = _TryStore(trials, task, path, text)
    store.writes = owned_artifact_writes(trials.source.host.artifacts, trials.products)
    base = await store.current_hash()
    workspace = Workspace(store, artifacts=_TryArtifacts(store))
    return await workspace.write_many(task, {path: {'content': text, 'base_hash': base}}, write_key=write_key)


class _TryStore:
    def __init__(self, trials, task, path, text):
        from agentogami.hosts.task_schema import task_tables
        self.trials, self.task, self.path, self.data = trials, task, path, text.encode('utf-8')
        self.runtime = trials.source.runtime.default
        self.writes, self.written = None, {}
        self.base = NamespaceStore('tasks', task_tables(), units=trials.source.host.units, fence=self._fence,
                                   authority=namespace_context)

    def __getattr__(self, name):
        return getattr(self.base, name)

    def _authority(self):
        """The brain's live try_agent call of this run, or a refusal."""
        from agentogami.kernel.dispatch.capability import authorized_action
        authority, call = namespace_context()
        action = authorized_action()
        identity = self.trials.identity
        if (authority is None or call is None or not authority.active or authority.cancelled() or authority.deps.stop.is_set()
                or action is None or action.prepared.tool != TOOL or authority.deps.identity.run_id != identity.run_id
                or authority.deps.identity.principal != identity.principal):
            raise GuardViolation('a try transcript is written only inside its own live try_agent call')
        return authority

    @property
    def current(self):
        deps = self._authority().deps
        return CapabilityStoreContext(principal=deps.identity.principal, session_id=deps.identity.session_id,
                                      run_id=deps.identity.run_id, scope=deps.scope)

    async def current_hash(self):
        """The sha256 of the file `path` holds now (the write replaces it), or None."""
        from agentogami.hosts.task_schema import files, workspaces
        from agentogami.kernel.state.repositories import in_scope
        async with self.trials.source.host.units(scope_of(self.trials.identity.principal)) as uow:
            manifest = (await uow.session.execute(select(workspaces.c.manifest).where(
                *in_scope(workspaces, uow.scope), workspaces.c.task_id == self.task))).scalar_one_or_none() or {}
            if self.path not in manifest:
                return None
            return (await uow.session.execute(select(files.c.sha256).where(*in_scope(files, uow.scope),
                files.c.task_id == self.task, files.c.file_id == manifest[self.path]))).scalar_one_or_none()

    async def _fence(self, uow, fence):
        from agentogami.hosts.task_schema import tasks
        from agentogami.hosts.workbench import check_bound, check_room
        from agentogami.kernel.state.repositories import in_scope
        identity = self._authority().deps.identity
        run = await self.runtime.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if run.status.value != 'running' or run.cancel_requested:
            raise GuardViolation('the try\'s brain run has ended')
        task = (await uow.session.execute(select(tasks).where(*in_scope(tasks, uow.scope), tasks.c.task_id == self.task,
            tasks.c.owner_subject_id == identity.principal.subject_id).with_for_update())).mappings().first()
        if task is None:
            raise GuardViolation('the try\'s workbench is unavailable')
        await check_bound(uow, run, dict(task), TOOL, authority=self.trials.authority)
        await check_room(uow, self.task, TOOL, adding=len(self.data), replacing=self.path)
        return run

    @asynccontextmanager
    async def transaction(self):
        authority = self._authority()
        _, call = namespace_context()
        tx = _TryTransaction(self, authority, call)
        tx._check()
        async with self.trials.source.host.units(scope_of(self.trials.identity.principal)) as uow:
            tx._unit = uow
            uow.before_commit(tx._before_commit)
            try:
                await tx._write()
                yield tx
            finally:
                tx._body_open = False
        tx._closed = True


class _TryTransaction(_NamespaceTransaction):
    """The workspace writer's own SQL; the host's one-file plan in place of a generic write permission."""

    async def insert(self, table, values):
        store = self._store
        if values.get('task_id') != store.task:
            raise GuardViolation('a try transcript changed its workbench')
        if table == 'files':
            if (values.get('path') != store.path or values.get('deleted') is not False
                    or values.get('sha256') != hashlib.sha256(store.data).hexdigest() or values.get('size') != len(store.data)):
                raise GuardViolation('a try transcript is outside its exact plan')
        elif table != 'workspaces' or set(values.get('manifest', {})) != {store.path}:
            raise GuardViolation('a try transcript cannot insert other workbench state')
        row = await super().insert(table, values)
        if table == 'files' and store.writes is not None:
            from agentogami.hosts.task_artifacts import publish_owned
            blob = store.written.pop(values.get('blob_name'), None)
            if blob is None or blob.intent.sha256 != values['sha256'] or blob.intent.size != values['size']:
                raise GuardViolation('a try transcript lacks its owned write')
            await publish_owned(self._unit, blob)
        return row

    async def compare_and_set(self, table, key, *, expected_revision, values):
        store = self._store
        if table != 'workspaces' or key != store.task:
            raise GuardViolation('a try transcript can change only its workbench manifest')
        prior = (await self.get(table, key))['manifest']
        actual = values.get('manifest', {})
        if set(actual) != set(prior) | {store.path} or any(actual[path] != value for path, value in prior.items()
                                                           if path != store.path):
            raise GuardViolation('a try transcript cannot change other workbench files')
        return await super().compare_and_set(table, key, expected_revision=expected_revision, values=values)


class _TryArtifacts:
    def __init__(self, store):
        self.store = store

    async def put(self, scope, data, media_type):
        store = self.store
        if scope != scope_of(store.trials.identity.principal) or data != store.data:
            raise GuardViolation('a try transcript artifact is outside its plan')
        if store.writes is not None:
            from agentogami.hosts.task_artifacts import write_owned

            async def authority(uow):
                await store._fence(uow, None)
            blob = await write_owned(store.writes, store.trials.source.host.units, scope, store.trials.identity, data, authority)
            store.written[blob.ref.name] = blob
            return blob.ref
        async with store.trials.source.host.units(scope) as uow:
            await store._fence(uow, None)
            return await store.trials.source.host.artifacts.put(scope, data, media_type)
