"""04.90 read-only consumer of 04.53's original-input publication attestation.

No path exemption: current manifest equals exact historical inputs plus the
producer's two declared output refs, at its single published revision. Missing
attestation, unknown operations and recovery-only observations never pass.
"""
import hashlib

from sqlalchemy import select

from agentogami.capabilities.exec.journal import journal, _observation
from agentogami.contracts import ArtifactMissing, BlobRef, ExecFile
from agentogami.hosts.task_schema import files
from agentogami.kernel.dispatch.capability import _clean
from agentogami.kernel.dispatch.receipt import receipt_parts
from agentogami.kernel.state.repositories import in_scope
from agentogami.kernel.state.tables import operations


async def sandbox_evidence(uow,task_id,state,argv,artifacts):
    if state is None:
        return None
    # A sandbox publication creates exactly two history rows in one revision.
    # An ordinary later write, even identical bytes, cannot match this revision.
    outputs = (await uow.session.execute(select(files).where(*in_scope(files,uow.scope),
        files.c.task_id==task_id,files.c.files_revision==state['files_revision']))).mappings().all()
    if len(outputs)!=2 or outputs[0]['receipt']!=outputs[1]['receipt']:
        return None
    receipt = outputs[0]['receipt']
    proof = receipt.get('execution')
    if (not isinstance(proof,dict) or proof.get('input_files_revision')!=state['files_revision']-1
            or receipt.get('files_revision')!=state['files_revision']):
        return None
    op_id = proof.get('op_id')
    operation = (await uow.session.execute(select(operations).where(*in_scope(operations,uow.scope),
        operations.c.op_id==op_id,operations.c.tool=='run_in_sandbox',operations.c.status=='succeeded',
        operations.c.effect=='execute'))).mappings().first()
    if (operation is None or operation['args'].get('task')!=task_id
            or operation['args'].get('argv')!=list(argv)
            or operation['resource_key']!='exec:task:'+task_id or operation['receipt'] is None):
        return None
    row = (await uow.session.execute(select(journal).where(*in_scope(journal,uow.scope),
        journal.c.op_id==op_id,journal.c.run_id==operation['run_id'],
        journal.c.generation==operation['generation'],journal.c.state=='finished'))).mappings().first()
    if row is None:
        return None
    try:
        observed = _observation(row)  # producer's exact request/result/hash validation
    except (ValueError,TypeError,PermissionError):
        return None
    request,result = observed.request,observed.result
    if (request.argv!=tuple(argv) or proof.get('input_files')!=[f.model_dump(mode='json') for f in request.files]
            or result is None):
        return None
    presented = result.model_copy(update={'stdout_excerpt':_clean(result.stdout_excerpt),
                                         'stderr_excerpt':_clean(result.stderr_excerpt)})
    if receipt_parts(operation['receipt'])[0]!=presented.model_dump(mode='json'):
        return None
    prefix = '.execution/'+hashlib.sha256(op_id.encode()).hexdigest()
    paths = {prefix+'/stdout.txt',prefix+'/stderr.txt'}
    if {f['path'] for f in outputs}!=paths:
        return None
    original = proof.get('input_manifest')
    # 04.24: the same trusted output producer attests separately to exact
    # compose-pinned script refs. They are immutable execution inputs rather
    # than editable task files. No path-prefix exemption: require every exact
    # attested ref in the journal and verify its complete immutable blob.
    try:
        skill_inputs = tuple(ExecFile.model_validate(f) for f in proof.get('skill_inputs', []))
    except (TypeError, ValueError):
        return None
    skill_paths = {f.path for f in skill_inputs}
    if (len(skill_paths)!=len(skill_inputs) or any(f not in request.files for f in skill_inputs)
            or not isinstance(original,dict) or set(original)&skill_paths
            or set(original)!={f.path for f in request.files if f.path not in skill_paths}
            or set(original)&paths or skill_paths&paths):
        return None
    for file in skill_inputs:
        try:
            raw = await artifacts.open(file.ref)
        except ArtifactMissing:
            return None
        if type(raw) is not bytes or len(raw)!=file.ref.size or hashlib.sha256(raw).hexdigest()!=file.ref.sha256:
            return None
    expected = {**original,**{f['path']:f['file_id'] for f in outputs}}
    if state['manifest']!=expected:
        return None
    # Validate the full historical input manifest, including file identity, not
    # only a maximum revision or same-byte content-address equality.
    refs = {f.path:f.ref for f in request.files}
    output_refs = {f.path:f.ref for f in result.scratch_files if f.path in paths}
    if len(output_refs)!=2:
        return None
    refs.update(output_refs)
    current = (await uow.session.execute(select(files).where(*in_scope(files,uow.scope),
        files.c.task_id==task_id,files.c.file_id.in_(tuple(expected.values()))))).mappings().all()
    if len(current)!=len(expected):
        return None
    for file in current:
        ref = refs.get(file['path'])
        if (file['deleted'] or expected.get(file['path'])!=file['file_id'] or ref is None
                or ref!=BlobRef(name=file['blob_name'],sha256=file['sha256'],size=file['size'])
                or file['path'] in paths and file['write_key']!='execution-output:'+op_id
                or file['path'] not in paths and file['files_revision']>proof['input_files_revision']):
            return None
        try:
            await artifacts.open(ref)
        except ArtifactMissing:
            return None
    return {'result':'failed' if result.timed_out or result.exit_code!=0 else 'passed',
        'references':[{'op_id':op_id,'journal_ref':result.journal_ref,'result_hash':row['result_hash'],
            'input_files_revision':proof['input_files_revision'],'files_revision':state['files_revision'],
            'outputs':[f.model_dump(mode='json') for f in result.scratch_files if f.path in paths]}]}
