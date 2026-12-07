"""04.24: a published pointer exposes only an intact immutable complete package."""
import os
import hashlib
import subprocess

import pytest

from agentogami.capabilities.skills import scan_skill
from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.hosts.skill_packages import SkillPackageStore


def published(tmp_path):
    store = SkillPackageStore(WorkspaceStore(tmp_path/'p'))
    wid = store.create('owner', principal=('client','tenant','owner'))
    package = scan_skill('report', {'SKILL.md':'---\nname: report\ndescription: A report\n---\nUse the sandbox.\n',
        'scripts/report.py':"print('report')\n"})
    result = store.skill_commit(wid,package,expected_version=None,key='one',run_id='run',
        approval_id='approval',check=lambda:None)
    return store,wid,package,result


@pytest.mark.parametrize('damage',['empty-unknown-directory','manifest-hardlink','pointer-name','extra-temp'])
def test_published_skill_reader_refuses_noncanonical_or_linked_package(tmp_path,damage):
    store,wid,_,_ = published(tmp_path)
    root = store.skill_package_root(wid,'report')
    if damage == 'empty-unknown-directory':
        (root/'references').mkdir()
    elif damage == 'manifest-hardlink':
        os.link(root.with_suffix('.json'),root.parent/'linked.json')
    elif damage == 'extra-temp':
        (root/'scripts'/'.write-deadbeef0000.tmp').write_text('untrusted',encoding='utf-8')
    else:
        status = store.status(wid)
        status['skill_packages']['renamed'] = status['skill_packages'].pop('report')
        store._write_status(wid,status)
    with pytest.raises((WorkspaceError,ValueError),match='skill'):
        store.skill_packages(wid)


def test_skill_package_crash_before_pointer_retains_old_complete_pin(tmp_path,monkeypatch):
    from agentogami.hosts import skill_packages as workspace
    store,wid,package,old = published(tmp_path)
    changed = scan_skill('report',{**package['files'],'scripts/report.py':"print('changed')\n"})
    atomic = workspace._atomic_write
    def fail(path,text,**kwargs):
        if path.name == 'status.json':
            raise OSError('before atomic pointer publication')
        return atomic(path,text,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(workspace,'_atomic_write',fail)
        with pytest.raises(OSError,match='before atomic'):
            store.skill_commit(wid,changed,expected_version=old['version'],key='two',run_id='run-2',
                approval_id='approval-2',check=lambda:None)
    [current] = store.skill_packages(wid)
    assert current['pin'] == old['pin'] and current['files'] == package['files']
    assert store.skill_receipt(wid,changed,'two') is None
    committed = store.skill_commit(wid,changed,expected_version=old['version'],key='two',run_id='run-2',
        approval_id='approval-2',check=lambda:None)
    assert committed['pin'] == changed['pin'] and len(store.skill_packages(wid)) == 1
    assert store.skill_receipt(wid,package,'one')['pin'] == old['pin']


@pytest.mark.parametrize('interrupted',['SKILL.md','report.py','manifest'])
def test_skill_package_retry_recovers_temp_created_before_replace(tmp_path,monkeypatch,interrupted):
    from brain.ext import workspace
    store,wid,package,old = published(tmp_path)
    changed = scan_skill('report',{**package['files'],'scripts/report.py':"print('changed')\n"})
    version = hashlib.sha256(b'two').hexdigest()
    root = store._skill_location(wid,'report',version)
    target = root.with_suffix('.json') if interrupted == 'manifest' else (
        root/'SKILL.md' if interrupted == 'SKILL.md' else root/'scripts'/'report.py')
    replace = workspace.os.replace
    leftovers = []
    def crash(source,destination):
        if destination == target:
            assert source.is_file() and source.stat().st_size > 0
            if interrupted != 'manifest':
                relative = 'SKILL.md' if interrupted == 'SKILL.md' else 'scripts/report.py'
                assert source.read_bytes() == changed['files'][relative].encode('utf-8')
            leftovers.append(source)
            raise OSError('temp created before replace')
        return replace(source,destination)
    with monkeypatch.context() as patch:
        patch.setattr(workspace.os,'replace',crash)
        with pytest.raises(OSError,match='temp created before replace'):
            store.skill_commit(wid,changed,expected_version=old['version'],key='two',run_id='run-2',
                approval_id='approval-2',check=lambda:None)
    assert len(leftovers) == 1 and leftovers[0].is_file()
    assert store.skill_receipt(wid,changed,'two') is None
    assert store.skill_packages(wid)[0]['pin'] == old['pin']
    publications = []
    def count(source,destination):
        if destination.name == 'status.json':
            publications.append(destination)
        return replace(source,destination)
    with monkeypatch.context() as patch:
        patch.setattr(workspace.os,'replace',count)
        for _ in range(2):
            saved = store.skill_commit(wid,changed,expected_version=old['version'],key='two',run_id='run-2',
                approval_id='approval-2',check=lambda:None)
            assert saved['files'] == changed['files'] and saved['pin'] == changed['pin']
    assert len(publications) == 1
    assert store.skill_receipt(wid,changed,'two') == saved
    assert store.skill_receipt(wid,package,'one')['pin'] == old['pin']
    assert store.skill_packages(wid) == (saved,)


def test_skill_package_refuses_linked_parent_before_any_outside_write(tmp_path):
    store,wid,package,old = published(tmp_path)
    root=store._skill_location(wid,'report',hashlib.sha256(b'two').hexdigest(),create=True)
    root.mkdir()
    outside=tmp_path/'outside'
    outside.mkdir()
    link=root/'scripts'
    if os.name=='nt':
        subprocess.run(['cmd','/c','mklink','/J',str(link),str(outside)],capture_output=True,check=True)
    else:
        link.symlink_to(outside,target_is_directory=True)
    try:
        with pytest.raises((ValueError,OSError)):
            store.skill_commit(wid,package,expected_version=old['version'],key='two',run_id='run-2',
                approval_id='approval-2',check=lambda:None)
        assert not (outside/'report.py').exists(), 'linked script parent received bytes before refusal'
    finally:
        assert outside.resolve().is_relative_to(tmp_path.resolve())
        from pathlib import Path
        parent=Path(str(link.parent.resolve()).removeprefix('\\\\?\\'))
        container=Path(str(tmp_path.resolve()).removeprefix('\\\\?\\'))
        assert parent.is_relative_to(container)
        link.rmdir() if os.name=='nt' else link.unlink()


def test_skill_proposal_preserves_hermes_safe_dot_and_underscore_names(tmp_path):
    name='report_v1.2'
    package=scan_skill(name,{'SKILL.md':'---\nname: '+name+'\ndescription: A report\n---\nReport procedure.\n'})
    store=SkillPackageStore(WorkspaceStore(tmp_path/'p'))
    wid=store.create('owner',principal=('client','tenant','owner'))
    store.skill_commit(wid,package,expected_version=None,key='one',run_id='run',approval_id='approval',check=lambda:None)
    [saved]=store.skill_packages(wid)
    assert saved['name']==name and saved['files']==package['files']
