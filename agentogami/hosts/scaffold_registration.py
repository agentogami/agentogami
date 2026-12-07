"""04.95 / product-ux 05.38; design 7.3, 8.3: atomic source registration.

Reuse ScaffoldExecution's owned capture/writer and shielded worker lifetime,
QualityHost's native approval fence, and SkillPackageStore's immutable bytes
followed by ONE status pointer containing both active records and receipts.
This publishes metadata. It imports or executes no generated module.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path

from agentogami.contracts import EffectClass, GuardViolation, OperationStatus, RunFence, ToolOutcome
from brain.ext.scaffold import ScaffoldManifest, manifest_hash
from brain.ext.workspace import WorkspaceError, _atomic_write, _canonical_json, _fsync_directory, _MAX_STATUS_BYTES
from agentogami.hosts.scaffold_execution import capture, argv, tests_passed
from agentogami.hosts.skill_packages import SkillPackageStore
from agentogami.kernel.policy import scope_of
from agentogami.capabilities.quality.service import busy_refusal
from agentogami.kernel.state.advisory import LockBusy
from agentogami.kernel.state.repositories import OperationRepository, RunRepository


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def reviewed_hash(snapshot):
    
    # Preserve ext.scaffold.approval_hash's text reads, file order and separators.
    # WorkspaceStore.read_file uses universal newlines on Windows. Native test
    # evidence separately binds raw per-file hashes, so that text compatibility
    # cannot let line-ending or byte changes inherit an earlier execution pass.
    digest = hashlib.sha256()
    for relative in ('manifest.json','tool.py','test_tool.py'):
        digest.update(relative.encode('utf-8')+b'\0')
        text = snapshot['files'][relative]['content'].replace('\r\n','\n').replace('\r','\n')
        digest.update(text.encode('utf-8')+b'\0')
    return 'sha256:'+digest.hexdigest()


def _latest_test(store, wid, name, version):
    # Attempts are ordered by their serialized START, not by completion time.
    # A slow older backend cannot replace a newer failed/unfinished attempt.
    known,started,terminal = set(),None,None
    for event in store._events(wid):
        payload = event.get('payload') or {}
        if (payload.get('tool') != name or event['type'] not in {
                'sandbox_tests_started','sandbox_tests_failed','sandbox_tests_passed'}):
            continue
        op_id = payload.get('op_id')
        if event['type'] == 'sandbox_tests_started':
            started,terminal = payload,None
            if op_id:
                known.add(op_id)
        elif started is not None and op_id and op_id == started.get('op_id'):
            terminal = event
        elif op_id not in known:
            # Legacy or mismatched outcomes cannot inherit any native pass.
            started,terminal = None,None
    if (started is None or terminal is None or terminal['type'] != 'sandbox_tests_passed'
            or started.get('version') != version or not started.get('op_id')
            or any(started.get(key) != terminal['payload'].get(key)
                for key in ('tool','version','op_id','action_digest','snapshot'))):
        raise GuardViolation('scaffold registration requires the latest native successful test')
    return terminal['payload']


class ScaffoldRegistrationHost:
    def __init__(self, products, *, units, clock):
        self.products,self.units,self.clock = products,units,clock

    async def _evidence(self, binding, uow, run, action, snapshot, receipt):
        """Read the journal in this UOW without another run-lock order.

        The writer serializes started/finished scaffold receipts. Reuse the
        journal's exact request/result/hash validator; no journal mutation,
        recovery, launch or synthetic EXECUTE preflight is available here.
        """
        from agentogami.capabilities.exec.journal import ExecutionJournal, _observation
        from agentogami.capabilities.tasks.adapter import plain
        from agentogami.kernel.dispatch.replay import stored_action
        from agentogami.kernel.runtime.workspace_reads import verified_workspace
        args = action.prepared.args
        op = await OperationRepository(uow.session,uow.scope).get(args['test_op_id'])
        tested = await RunRepository(uow.session,uow.scope).get(op.run_id)
        tool = binding.registry.resolve('test_scaffold')
        workspace = await verified_workspace(uow,tested)
        if (tool is None or op.tool != 'test_scaffold' or op.effect is not EffectClass.EXECUTE
                or op.status is not OperationStatus.SUCCEEDED or op.completed_at is None
                or tested.principal != run.principal or workspace is None
                or workspace.workspace_id != args['workspace_id']
                or op.generation is None or op.approval_id is None or op.grant_id is not None
                or op.args.get('name') != args['name'] or op.args.get('version') != args['version']
                or plain(op.preconditions.get('scaffold')) != snapshot):
            raise GuardViolation('scaffold registration test operation or snapshot changed')
        identity = binding.live(action,monitor=True).deps.identity.model_copy(update={
            'principal':tested.principal,'run_id':tested.run_id,'generation':op.generation})
        prepared = stored_action(op,identity,tool,op.tool_call_id,op.model_dump(mode='json')['args'])
        journal = ExecutionJournal(self.units,principal=tested.principal,run_id=tested.run_id,
            generation=op.generation,clock=self.clock)
        row = await journal._row(uow,op.op_id)
        if row is None or row['generation'] != op.generation:
            raise GuardViolation('scaffold registration backend journal unavailable')
        observed = _observation(row)
        result,request = observed.result,observed.request
        hashes = {name:value['sha256'] for name,value in snapshot['files'].items()}
        files = {item.path:item.ref for item in request.files}
        if (observed.state != 'finished' or result is None or not tests_passed(result, op.op_id)
                or receipt.get('op_id') != op.op_id or receipt.get('action_digest') != prepared.digest
                or receipt.get('journal_ref') != observed.journal_ref
                or receipt.get('result_hash') != _sha(result.model_dump_json().encode('utf-8'))
                or receipt.get('snapshot') != hashes or tuple(request.argv[1:]) != argv('python', op.op_id)[1:]
                or request.image_digest != op.preconditions['execution_scope']['image_digest']
                or list(request.egress_hosts) != snapshot['egress_hosts']
                or any('.scaffold/'+name not in files or files['.scaffold/'+name].sha256 != source['sha256']
                    or files['.scaffold/'+name].size != source['size'] for name,source in snapshot['files'].items())):
            raise GuardViolation('scaffold registration requires exact finished successful backend evidence')
        return {'run_id':tested.run_id,'op_id':op.op_id,'generation':op.generation,
            'action_digest':prepared.digest,'journal_ref':observed.journal_ref,'result_hash':receipt['result_hash'],
            'request':request.model_dump(mode='json'),'result':result.model_dump(mode='json')}

    def _receipt(self, store, wid, args, key):
        prior = store.status(wid).get('scaffold_receipts',{}).get(key)
        if prior is None:
            return None
        if prior['fingerprint'] != _sha(_canonical_json(args).encode('utf-8')):
            raise WorkspaceError('scaffold receipt binding changed')
        record = prior['record']
        path = self._location(store,wid,record['registration_id'])
        raw = SkillPackageStore._skill_manifest_bytes(path)
        data = json.loads(raw)
        if _sha(raw) != record['registration_sha256'] or data['record'] != {
                k:v for k,v in record.items() if k != 'registration_sha256'}:
            raise WorkspaceError('scaffold immutable registration differs from its receipt')
        return record

    @staticmethod
    def _location(store, wid, registration_id, *, create=False):
        import re
        from agentogami.kernel.compose.skill_pins import _source_directory
        if type(registration_id) is not str or re.fullmatch(r'[0-9a-f]{64}',registration_id) is None:
            raise WorkspaceError('scaffold registration identity refused')
        root = store._find(wid)/'tools'/'registrations'
        _source_directory(root.parent)
        if create and not root.exists():
            root.mkdir()
            _fsync_directory(root.parent)
        _source_directory(root)
        # Same native extended-path handling as SkillPackageStore._skill_location:
        # retain the full immutable identity under long trusted deployment roots.
        if os.name == 'nt':
            root = Path('\\\\?\\'+str(root.resolve()))
        return root/(registration_id+'.json')

    def _publish(self, principal, action, check):
        
        # with changes: this pointer publishes source metadata and native test evidence.
        from agentogami.capabilities.tasks.adapter import plain
        args = plain(action.prepared.args)
        wid,name,version = args['workspace_id'],args['name'],args['version']
        store = self.products.owned(principal,wid)
        with store.writer(wid):
            # A prior exact committed receipt is observation, never permission
            # to overwrite a newer registration or to resurrect revoked state.
            prior = self._receipt(store,wid,args,action.idempotency_key)
            if prior is not None:
                return prior
            snapshot = capture(self.products,principal,wid,name,version)
            if reviewed_hash(snapshot) != args['approval_hash']:
                raise GuardViolation('scaffold reviewed approval hash changed')
            latest = _latest_test(store,wid,name,version)
            evidence = check(snapshot,latest)
            status = store.status(wid)
            manifest = ScaffoldManifest.from_dict(json.loads(snapshot['files']['manifest.json']['content']))
            record = {'name':name,'version':version,'approval_hash':args['approval_hash'],
                'manifest_hash':manifest_hash(manifest),'side_effects':manifest.side_effects,
                'needs_permission':manifest.side_effects,'secret_refs':list(manifest.secret_refs),
                'egress':list(manifest.egress),'purpose':manifest.purpose,'revoked':False,
                'approval_id':action.approval_id,'run_id':action.prepared.call_key[0],
                'op_id':action.prepared.op_id,'action_digest':action.prepared.digest,
                'test_op_id':args['test_op_id'],'test_run_id':evidence['run_id'],
                'registration_id':_sha(action.idempotency_key.encode('utf-8'))}
            document = _canonical_json({'record':record,'snapshot':snapshot,'test_evidence':evidence})
            path = self._location(store,wid,record['registration_id'],create=True)
            if path.exists():
                if SkillPackageStore._skill_manifest_bytes(path) != document.encode('utf-8'):
                    raise WorkspaceError('immutable scaffold registration changed')
            else:
                _atomic_write(path,document,durable=True)
            if SkillPackageStore._skill_manifest_bytes(path) != document.encode('utf-8'):
                raise WorkspaceError('immutable scaffold registration changed before publication')
            record = {**record,'registration_sha256':_sha(document.encode('utf-8'))}
            status.setdefault('scaffold_registry',{})[name] = record
            status.setdefault('scaffold_receipts',{})[action.idempotency_key] = {
                'fingerprint':_sha(_canonical_json(args).encode('utf-8')),'record':record}
            text = _canonical_json(status)
            if len(text.encode('utf-8')) > _MAX_STATUS_BYTES:
                raise WorkspaceError('scaffold registration pointer exceeds byte limits')
            def current():
                self.products.owned(principal,wid)
                if capture(self.products,principal,wid,name,version) != snapshot:
                    raise GuardViolation('scaffold source changed before registration')
                if check(snapshot,_latest_test(store,wid,name,version)) != evidence:
                    raise GuardViolation('scaffold test evidence changed before registration')
                self.products.owned(principal,wid)
            current()
            _atomic_write(store._find(wid)/'status.json',text,durable=True,pre_replace=current)
            return record

    async def publish(self, binding, action):
        authority = binding.live(action,observation=True)
        identity = authority.deps.identity
        args = action.prepared.model_dump(mode='json')['args']
        store = await asyncio.to_thread(self.products.owned,identity.principal,args['workspace_id'])
        known = await asyncio.to_thread(self._receipt,store,args['workspace_id'],args,action.idempotency_key)
        if known is not None:
            return ToolOutcome.success(receipt=known,model_result=known)
        binding.live(action)
        checked = False
        try:
            async with self.units(scope_of(identity.principal)) as uow:
                fence = RunFence(run_id=identity.run_id,generation=identity.generation)
                await binding.check(uow,fence)
                checked = True
                loop = asyncio.get_running_loop()
                async def recheck(snapshot,receipt):
                    run = await binding.check(uow,fence,_registration_monitor=True)
                    evidence = await self._evidence(binding,uow,run,action,snapshot,receipt)
                    # Journal/provenance reads await. Their completion cannot keep
                    # an owner or staff check that became stale during those reads.
                    await binding.check(uow,fence,_registration_monitor=True)
                    return evidence
                def check(snapshot,receipt):
                    return asyncio.run_coroutine_threadsafe(recheck(snapshot,receipt),loop).result()
                worker = asyncio.create_task(asyncio.to_thread(self._publish,identity.principal,action,check))
                
                try:
                    result = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # Retain SQL authority fences until the actual writer ends.
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if not worker.cancelled():
                        worker.exception()
                    raise
        except LockBusy as refused:
            if checked:
                raise
            # reference run 9: the unit's first check met a busy lock before the writer thread started, and the
            # unit rolled back: nothing was written (`capabilities.quality.service.busy_refusal`).
            return busy_refusal(refused)
        return ToolOutcome.success(receipt=result,model_result=result)
