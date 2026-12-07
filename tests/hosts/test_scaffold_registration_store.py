"""04.95: real filesystem worker boundaries, independently of SQL authority.

The native journey proves admission and backend evidence. These tests exercise
the worker's actual writer and atomic pointer with an already trusted check.
"""
from types import SimpleNamespace

import pytest

from agentogami.contracts import Principal, PrincipalKind
from brain.ext.scaffold import approval_hash, scaffold_tool
from agentogami.hosts.product import ProductServices
from agentogami.hosts.scaffold_registration import ScaffoldRegistrationHost


def registration_store(tmp_path):
    principal=Principal(client_id='client',tenant_id='tenant',subject_id='owner',kind=PrincipalKind.USER,
        scopes=frozenset({'workspace.propose'}))
    products=ProductServices(tmp_path/'p')
    wid=products.create(principal)
    store=products.owned(principal,wid)
    return principal,products,wid,store,ScaffoldRegistrationHost(products,units=None,clock=None)


def source(store,wid,version):
    scaffold_tool(store,wid,'example','def double(value): return value * 2\n',
        'def test_happy(): assert double(2) == 4\ndef test_reject_bad(): assert double(0) == 0\n',
        dict(name='example',version=version,purpose='double',side_effects=False,secret_refs=[],egress=[],
            dependencies=[],reads=[],writes=[],traces_to=[]))
    payload={'tool':'example','version':version,'op_id':'test-'+str(version)}
    store.record_event(wid,'sandbox_tests_started',payload)
    store.record_event(wid,'sandbox_tests_passed',payload)
    args=dict(workspace_id=wid,name='example',version=version,approval_hash=approval_hash(store,wid,'example',version),
        test_op_id='test-'+str(version))
    return SimpleNamespace(prepared=SimpleNamespace(args=args,call_key=('run-'+str(version),'call'),
        op_id='registration-'+str(version),digest='a'*64),approval_id='approval-'+str(version),
        idempotency_key='registration-'+str(version))


def checked(snapshot,receipt):
    return {'run_id':'test-run','op_id':receipt['op_id']}


@pytest.mark.parametrize('crash',['before','after'])
def test_0495_scaffold_pointer_crash_keeps_active_and_same_key_receipt_together(tmp_path,monkeypatch,crash):
    from agentogami.hosts import scaffold_registration as module
    principal,products,wid,store,host=registration_store(tmp_path)
    first_action=source(store,wid,1)
    first=host._publish(principal,first_action,checked)
    second_action=source(store,wid,2)
    original=module._atomic_write
    publications=[]
    def interrupted(path,text,**options):
        assert options.get('durable') is True
        if path.name=='status.json':
            publications.append(path)
            if crash=='before':
                raise OSError('before pointer')
            original(path,text,**options)
            raise OSError('after pointer before reply')
        return original(path,text,**options)
    with monkeypatch.context() as patch:
        patch.setattr(module,'_atomic_write',interrupted)
        with pytest.raises(OSError,match=crash+' pointer'):
            host._publish(principal,second_action,checked)
    second=host._receipt(store,wid,second_action.prepared.args,second_action.idempotency_key)
    assert (second is None)==(crash=='before')
    assert store._tool_registry(wid)['example']['version']==(1 if crash=='before' else 2)
    assert host._receipt(store,wid,first_action.prepared.args,first_action.idempotency_key)==first
    saved=host._publish(principal,second_action,checked)
    assert saved['version']==2 and host._receipt(store,wid,second_action.prepared.args,second_action.idempotency_key)==saved
    assert host._receipt(store,wid,first_action.prepared.args,first_action.idempotency_key)==first
    def forbidden(*args):
        raise AssertionError('a committed receipt must not revalidate or republish')
    with monkeypatch.context() as patch:
        patch.setattr(module,'_atomic_write',forbidden)
        assert host._publish(principal,second_action,forbidden)==saved
    assert len(publications)==1


def test_0495_scaffold_concurrent_versions_serialize_without_losing_old_receipts(tmp_path,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    import threading
    principal,products,wid,store,host=registration_store(tmp_path)
    first_action=source(store,wid,1)
    entered,release,waiting=threading.Event(),threading.Event(),threading.Event()
    original=store.writer
    thread={}
    @contextmanager
    def writer(*args,**kwargs):
        if threading.get_ident()==thread.get('second'):
            waiting.set()
        with original(*args,**kwargs):
            yield
    monkeypatch.setattr(store,'writer',writer)
    def check(snapshot,receipt):
        entered.set()
        assert release.wait(10), 'first registration writer was not released'
        return checked(snapshot,receipt)
    def second():
        thread['second']=threading.get_ident()
        action=source(store,wid,2)
        return action,host._publish(principal,action,checked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one=pool.submit(host._publish,principal,first_action,check)
        assert entered.wait(10)
        two=pool.submit(second)
        try:
            assert waiting.wait(10)
            assert not two.done()
        finally:
            release.set()
        first=one.result(timeout=10)
        second_action,saved=two.result(timeout=10)
    assert saved['version']==2 and store._tool_registry(wid)['example']==saved
    assert host._receipt(store,wid,first_action.prepared.args,first_action.idempotency_key)==first
    assert host._receipt(store,wid,second_action.prepared.args,second_action.idempotency_key)==saved


@pytest.mark.parametrize('damage',['linked','changed'])
def test_0495_scaffold_receipt_refuses_linked_or_changed_immutable_evidence(tmp_path,damage):
    import os
    from brain.ext.workspace import WorkspaceError
    principal,products,wid,store,host=registration_store(tmp_path)
    action=source(store,wid,1)
    saved=host._publish(principal,action,checked)
    path=host._location(store,wid,saved['registration_id'])
    if damage=='linked':
        os.link(path,path.with_name('linked.json'))
    else:
        import json
        document=json.loads(path.read_bytes())
        document['test_evidence']['run_id']='changed'
        path.write_bytes(json.dumps(document).encode('utf-8'))
    with pytest.raises(WorkspaceError,match='manifest|registration'):
        host._receipt(store,wid,action.prepared.args,action.idempotency_key)


def test_0495_scaffold_latest_started_success_ignores_known_older_completions(tmp_path):
    from agentogami.hosts.scaffold_registration import _latest_test
    principal,products,wid,store,host=registration_store(tmp_path)
    first={'tool':'example','version':1,'op_id':'first','action_digest':'a'*64,'snapshot':{}}
    second={**first,'op_id':'second','action_digest':'b'*64}
    for kind,payload in [('sandbox_tests_started',first),('sandbox_tests_started',second),
            ('sandbox_tests_passed',second),('sandbox_tests_passed',first)]:
        store.record_event(wid,kind,payload)
    assert _latest_test(store,wid,'example',1)['op_id']=='second'
