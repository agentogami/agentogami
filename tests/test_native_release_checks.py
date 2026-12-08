"""Portable explicit native prerequisites: identity and lifecycle refusals."""
from copy import deepcopy
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from agentogami.testing.native_release import validate_mysql_resource
from agentogami.testing import native_release as native


MYSQL_IMAGE = 'mysql@sha256:1f8411cc085d2f2f92060fca926746cbf97f87b76c3008e9741ad62e604c4ffa'


def mysql_observations():
    owner = 'native-release-' + 'a' * 32
    name = 'agentogami-' + owner
    resource = dict(schema=1, owner=owner, name=name, network=name + '-net', image=MYSQL_IMAGE,
        container_id='b' * 64, network_id='c' * 64, image_id='sha256:' + 'd' * 64,
        ca_file='/private/ca.pem', admin_options='/tmp/agentogami-admin.cnf', port=12345,
        phase='tls-enabled', actual_handshake_client_ssl=True)
    actual = dict(Id=resource['container_id'], Name='/' + name, State=dict(Running=True),
        Image=resource['image_id'], Config=dict(Image=MYSQL_IMAGE, Labels={'agentogami.test-owner': owner}),
        HostConfig=dict(Memory=1073741824, NanoCpus=1000000000, Tmpfs={'/var/lib/mysql': 'rw'},
            PortBindings={}), Mounts=[],
        NetworkSettings=dict(Networks={resource['network']: {'NetworkID': resource['network_id']}}))
    network = dict(Id=resource['network_id'], Name=resource['network'], Internal=True,
        Labels={'agentogami.test-owner': owner})
    return resource, actual, network


def test_native_release_manifest_accepts_only_observed_owned_identity():
    resource, actual, network = mysql_observations()
    assert validate_mysql_resource(resource, actual, network) == resource
    legacy, legacy_seen, legacy_net = deepcopy((resource, actual, network))
    legacy.pop('schema')
    legacy.pop('owner')
    legacy.update(name='agentogami-test-mysql-0407', network='agentogami-test-mysql-0407-net')
    legacy_seen['Name'] = '/' + legacy['name']
    legacy_seen['Config']['Labels']['agentogami.test-owner'] = 'lane9-0407-d190-20261015'
    legacy_seen['NetworkSettings']['Networks'] = {legacy['network']: {'NetworkID': legacy['network_id']}}
    legacy_net.update(Name=legacy['network'], Labels={'agentogami.test-owner': 'lane9-0407-d190-20261015'})
    assert validate_mysql_resource(legacy, legacy_seen, legacy_net) == legacy
    for target, key, value in [
        ('resource', 'image', 'mysql:8.4'), ('resource', 'port', True),
        ('resource', 'owner', 'foreign'), ('resource', 'container_id', 'foreign'),
        ('actual', 'Name', '/reused-name'), ('actual', 'Id', 'f' * 64),
        ('network', 'Id', 'e' * 64), ('network', 'Internal', False),
    ]:
        candidate, seen, net = deepcopy((resource, actual, network))
        {'resource': candidate, 'actual': seen, 'network': net}[target][key] = value
        with pytest.raises(ValueError):
            validate_mysql_resource(candidate, seen, net)
    for change in [lambda a: a['Config']['Labels'].update({'agentogami.test-owner': 'foreign'}),
                   lambda a: a['NetworkSettings']['Networks'][resource['network']].update(NetworkID='e' * 64),
                   lambda a: a['Mounts'].append({'Type': 'volume'}),
                   lambda a: a['HostConfig'].update(PortBindings={'3306/tcp': [{}]})]:
        seen = deepcopy(actual)
        change(seen)
        with pytest.raises(ValueError):
            validate_mysql_resource(resource, seen, network)


def test_native_release_partial_setup_cleans_only_created_ids_and_refuses_foreign(monkeypatch, tmp_path):
    calls = []
    resource, actual, network = mysql_observations()

    def docker(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ['image', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([dict(Id=resource['image_id'],
                Os='linux', Architecture='amd64', RepoDigests=[MYSQL_IMAGE])]), '')
        if argv[1:3] == ['network', 'create']:
            return subprocess.CompletedProcess(argv, 0, resource['network_id'] + '\n', '')
        if argv[1] == 'create':
            return subprocess.CompletedProcess(argv, 0, resource['container_id'], '')
        if argv[1] == 'start':
            raise KeyboardInterrupt('interrupted after the owned IDs were captured')
        if argv[1:3] == ['container', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([actual]), '')
        if argv[1] == 'rm':
            return subprocess.CompletedProcess(argv, 0, resource['container_id'], '')
        if argv[1:3] == ['network', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([network]), '')
        if argv[1:3] == ['network', 'rm']:
            return subprocess.CompletedProcess(argv, 0, resource['network_id'], '')
        raise AssertionError(argv)

    monkeypatch.setattr(subprocess, 'run', docker)
    factory = getattr(native, 'OwnedMySQL', None)
    assert callable(factory), 'owned MySQL lifecycle is missing'
    owned = factory(tmp_path / 'private', owner=resource['owner'])
    with pytest.raises(KeyboardInterrupt):
        with owned:
            pytest.fail('interrupted setup must not yield')
    assert [c for c in calls if c[1:3] == ['network', 'rm']] == [
        ['docker', 'network', 'rm', resource['network_id']]]
    assert not any('prune' in c or 'ls' in c or 'rm' in c and resource['name'] in c for c in calls)
    # A receipt alone is never permission to destroy a foreign resource.
    network['Labels']['agentogami.test-owner'] = 'foreign'
    calls.clear()
    owned.network_id = resource['network_id']
    with pytest.raises(ValueError, match='ownership'):
        owned.close()
    assert not any('rm' in c for c in calls)


def test_native_release_tls_phase_restores_after_plaintext_check_interrupts():
    calls = []
    factory = getattr(native, 'run_mysql_phases', None)
    assert callable(factory), 'native TLS phase runner is missing'

    class Owned:
        def phase(self, enabled):
            calls.append(('phase', enabled))

    def run(selection):
        calls.append(('run', selection))
        if selection == 'plaintext':
            raise KeyboardInterrupt('test interrupted')

    with pytest.raises(KeyboardInterrupt):
        factory(Owned(), run)
    assert calls == [('phase', True), ('run', 'tls'), ('phase', False),
        ('run', 'plaintext'), ('phase', True)]


def test_native_release_existing_private_directory_is_never_removed(tmp_path):
    root = tmp_path / 'existing'
    root.mkdir()
    with pytest.raises(FileExistsError):
        with native.OwnedMySQL(root):
            pytest.fail('must refuse reuse')
    assert root.is_dir(), 'pre-existing resource directory was removed'


def test_native_release_server_tls_mount_preserves_private_host_credentials(monkeypatch, tmp_path):
    resource, actual, network = mysql_observations()
    observed = []

    def docker(argv, **kwargs):
        if argv[1:3] == ['image', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([dict(Id=resource['image_id'],
                Os='linux', Architecture='amd64', RepoDigests=[MYSQL_IMAGE])]), '')
        if argv[1:3] == ['network', 'create']:
            return subprocess.CompletedProcess(argv, 0, resource['network_id'], '')
        if argv[1] == 'create':
            observed.extend(argv)
            assert any('target=/run/agentogami-tls,readonly' in arg for arg in argv), 'TLS requires its own traversable mount'
            assert '--ssl-key=/run/agentogami-tls/server-key.pem' in argv
            assert not any('password=' in arg for arg in argv)
            return subprocess.CompletedProcess(argv, 0, resource['container_id'], '')
        if argv[1] == 'start':
            raise KeyboardInterrupt('stop before server startup')
        if argv[1:3] == ['container', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([actual]), '')
        if argv[1] == 'rm':
            return subprocess.CompletedProcess(argv, 0, resource['container_id'], '')
        if argv[1:3] == ['network', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([network]), '')
        if argv[1:3] == ['network', 'rm']:
            return subprocess.CompletedProcess(argv, 0, resource['network_id'], '')
        raise AssertionError(argv)

    monkeypatch.setattr(subprocess, 'run', docker)
    owned = native.OwnedMySQL(tmp_path / 'private', owner=resource['owner'])
    with pytest.raises(KeyboardInterrupt):
        with owned:
            pytest.fail('must not yield')
    assert observed and not owned.root.exists()


def test_native_release_readiness_sends_stdin_only_to_created_immutable_id(monkeypatch, tmp_path):
    resource, actual, network = mysql_observations()
    observations = []

    def docker(argv, **kwargs):
        if argv[1:3] == ['image', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([dict(Id=resource['image_id'],
                Os='linux', Architecture='amd64', RepoDigests=[MYSQL_IMAGE])]), '')
        if argv[1:3] == ['network', 'create']:
            return subprocess.CompletedProcess(argv, 0, resource['network_id'], '')
        if argv[1] == 'create':
            return subprocess.CompletedProcess(argv, 0, resource['container_id'], '')
        if argv[1:3] == ['container', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([actual]), '')
        if argv[1:3] == ['network', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([network]), '')
        if argv[1] == 'exec':
            assert argv[:4] == ['docker', 'exec', '-i', resource['container_id']], 'readiness stdin was not forwarded'
            assert kwargs['input'] == 'SELECT VERSION();'
            observations.append(argv)
            raise KeyboardInterrupt('stop at first bounded readiness query')
        assert argv[1] in {'start', 'rm'} or argv[1:3] == ['network', 'rm']
        return subprocess.CompletedProcess(argv, 0, '', '')

    monkeypatch.setattr(subprocess, 'run', docker)
    owned = native.OwnedMySQL(tmp_path / 'private', owner=resource['owner'])
    with pytest.raises(KeyboardInterrupt):
        with owned:
            pytest.fail('must not yield')
    assert len(observations) == 1 and not owned.root.exists()


def test_native_release_image_inputs_reject_substitution_links_and_extra_files(tmp_path):
    verify = getattr(native, 'verify_sandbox_context', None)
    assert callable(verify), 'locked offline sandbox context verification is missing'
    root = tmp_path / 'context'
    root.mkdir()
    payload = root / 'requirements.image.txt'
    payload.write_bytes(b'exact pinned wheel requirements\n')
    lock = {'files': {'requirements.image.txt': dict(sha256=hashlib.sha256(payload.read_bytes()).hexdigest(),
        bytes=payload.stat().st_size)}}
    assert verify(root, lock) is None
    payload.write_bytes(b'substituted package\n')
    with pytest.raises(ValueError, match='payload'):
        verify(root, lock)
    payload.write_bytes(b'exact pinned wheel requirements\n')
    extra = root / 'ambient.py'
    extra.write_bytes(b'not reviewed')
    with pytest.raises(ValueError, match='membership'):
        verify(root, lock)
    extra.unlink()
    alias = root / 'hardlink'
    import os
    os.link(payload, alias)
    alias.unlink()
    # Both linked files must be present for st_nlink to prove the hardlink guard.
    external = tmp_path / 'hardlink'
    os.link(payload, external)
    with pytest.raises(ValueError, match='link'):
        verify(root, lock)
    external.unlink()
    for invalid in ('../escape', '/root/escape', 'C:/escape', 'a\\b', 'a//b'):
        with pytest.raises(ValueError, match='path'):
            verify(root, {'files': {invalid: lock['files']['requirements.image.txt']}})


def test_native_release_archive_wrong_pin_refuses_before_any_docker_call(monkeypatch, tmp_path):
    load = getattr(native, 'load_sandbox_archive', None)
    assert callable(load), 'explicit immutable archive loader is missing'
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: calls.append(a))
    archive = tmp_path / 'image.tar'
    archive.write_bytes(b'unreviewed bytes')
    lock = {'approved_image': {'manifest': 'sha256:' + 'a' * 64,
        'archive': dict(sha256='b' * 64, bytes=archive.stat().st_size)}}
    with pytest.raises(ValueError, match='payload'):
        load(archive, lock['approved_image']['manifest'], lock, tmp_path, 'native-release-' + 'c' * 32)
    with pytest.raises(ValueError, match='digest'):
        load(archive, 'mutable-tag', lock, tmp_path, 'native-release-' + 'c' * 32)
    assert calls == []


def test_native_release_loaded_oci_is_explicitly_tagged_by_verified_manifest(monkeypatch, tmp_path):
    def descriptor(raw):
        return dict(digest='sha256:' + hashlib.sha256(raw).hexdigest(), size=len(raw))
    config = json.dumps(dict(os='linux', architecture='amd64', config={'User': '65534:65534',
        'WorkingDir': '/workspace'}, rootfs={'diff_ids': []})).encode()
    manifest = json.dumps(dict(config=descriptor(config), layers=[])).encode()
    digest = descriptor(manifest)['digest']
    archive = tmp_path / 'image.tar'
    with tarfile.open(archive, 'w') as stream:
        for name, raw in [('index.json', json.dumps({'manifests': [descriptor(manifest)]}).encode()),
                ('blobs/sha256/' + descriptor(config)['digest'].split(':')[1], config),
                ('blobs/sha256/' + digest.split(':')[1], manifest)]:
            member = tarfile.TarInfo(name)
            member.size = len(raw)
            stream.addfile(member, io.BytesIO(raw))
    owner = 'native-release-' + 'f' * 32
    repository = 'agentogami-' + owner
    pinned = repository + '@' + digest
    tag = repository + ':native'
    calls = []
    tagged = False

    def docker(argv, **kwargs):
        nonlocal tagged
        calls.append(argv)
        if argv[1] == 'tag':
            assert argv == ['docker', 'tag', digest, tag]
            tagged = True
            return subprocess.CompletedProcess(argv, 0, '', '')
        if argv[1:3] == ['image', 'inspect']:
            if argv[-1] == tag and not tagged:
                return subprocess.CompletedProcess(argv, 1, '', '')
            actual = dict(Id=digest, Descriptor={'digest': digest}, RepoDigests=[pinned] if tagged else [], RootFS={'Layers': []})
            return subprocess.CompletedProcess(argv, 0, json.dumps([actual]), '')
        assert argv[1] == 'load'
        return subprocess.CompletedProcess(argv, 0, '', '')

    monkeypatch.setattr(subprocess, 'run', docker)
    lock = dict(approved_image=dict(manifest=digest, archive=dict(sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        bytes=archive.stat().st_size)), base={'blobs': []})
    assert native.load_sandbox_archive(archive, digest, lock, tmp_path, owner)['pinned'] == pinned
    assert tagged, 'Docker load annotations alone do not populate RepoDigests'


def test_native_release_cli_missing_inputs_fails_without_creating_resources(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/native_release_checks.py'
    output = tmp_path / 'output'
    done = subprocess.run([sys.executable, '-I', str(script), '--output-dir', str(output)],
        capture_output=True, text=True, timeout=15)
    assert done.returncode == 1
    assert 'Explicit sandbox inputs or --download-inputs required' in done.stderr
    assert not output.exists()


def content_image(tmp_path, *, payload=b'approved', mode=0o755, user='65534:65534', base=b'approved base',
        uid=0, gid=0, path='opt/approved.txt', link_target='approved.txt', kind='file', root_mode=None):
    def descriptor(raw):
        return dict(digest='sha256:' + hashlib.sha256(raw).hexdigest(), size=len(raw))
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as layer:
        if root_mode is not None:
            root = tarfile.TarInfo('.')
            root.type, root.mode = tarfile.DIRTYPE, root_mode
            layer.addfile(root)
        member = tarfile.TarInfo(path)
        member.size, member.mode = len(payload), mode
        member.uid, member.gid = uid, gid
        if kind == 'directory':
            member.type, member.size = tarfile.DIRTYPE, 0
            layer.addfile(member)
        else:
            layer.addfile(member, io.BytesIO(payload))
        link = tarfile.TarInfo('opt/link')
        link.type, link.mode, link.linkname = tarfile.SYMTYPE, 0o777, link_target
        layer.addfile(link)
    added = buffer.getvalue()
    config = json.dumps(dict(os='linux', architecture='amd64', config={'User': user, 'WorkingDir': '/workspace'},
        rootfs={'diff_ids': ['sha256:' + 'f' * 64, 'sha256:' + 'e' * 64]})).encode()
    manifest = json.dumps(dict(config=descriptor(config), layers=[descriptor(base), descriptor(added)])).encode()
    archive = tmp_path / 'content.oci.tar'
    with tarfile.open(archive, 'w') as stream:
        contents = [('index.json', json.dumps({'manifests': [descriptor(manifest)]}).encode())]
        contents += [('blobs/sha256/' + descriptor(raw)['digest'].split(':')[1], raw)
            for raw in (config, manifest, base, added)]
        for name, raw in contents:
            member = tarfile.TarInfo(name)
            member.size = len(raw)
            stream.addfile(member, io.BytesIO(raw))
    return archive


def test_native_release_content_equivalence_refuses_content_base_config_and_mode_drift(tmp_path):
    verify = getattr(native, 'verify_image_inventory', None)
    assert callable(verify), 'reviewed final content/config/mode equivalence is missing'
    expected = {'opt/approved.txt': dict(kind='file', bytes=8, mode=0o755, uid=0, gid=0,
        sha256='2687f86ed6784b8a5fca36e6c468e12aa44dc3c7e8137e3160d1a95079bdcd02'),
        'opt/link': dict(kind='symlink', mode=0o777, uid=0, gid=0, target='approved.txt')}
    fingerprint = hashlib.sha256(json.dumps(expected, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    lock = dict(base={'blobs': [{}, {}, {'sha256': hashlib.sha256(b'approved base').hexdigest()}]},
        approved_image={'runtime_config': {'User': '65534:65534', 'WorkingDir': '/workspace'}}, added_inventory=expected)
    lock.update(added_inventory_sha256=fingerprint, added_inventory_paths=2)
    accepted = content_image(tmp_path)
    facts = native.oci_manifest(accepted)
    assert verify(accepted, facts, lock) is None
    accepted.unlink()
    for change in [dict(payload=b'modified'), dict(base=b'foreign base'), dict(user='0:0'),
            dict(mode=0o777), dict(mode=0o644), dict(uid=1), dict(gid=1),
            dict(path='opt/foreign.txt'), dict(kind='directory'), dict(link_target='/etc/passwd'), dict(root_mode=0o777)]:
        candidate = content_image(tmp_path, **change)
        with pytest.raises(ValueError):
            verify(candidate, native.oci_manifest(candidate), lock)
        candidate.unlink()


def test_native_release_native_report_refuses_skips_errors_missing_and_duplicate_cases(tmp_path):
    verify = getattr(native, 'verify_pytest_report', None)
    assert callable(verify), 'native no-skip/count proof is missing'
    report = tmp_path / 'native.xml'
    cases = '<testcase classname="native" name="one"/><testcase classname="native" name="two"/>'
    report.write_text('<testsuites><testsuite>' + cases + '</testsuite></testsuites>', encoding='utf-8')
    assert verify(report, 2) == 2
    for cases in [
        '<testcase name="one"><skipped/></testcase><testcase name="two"/>',
        '<testcase name="one"><failure/></testcase><testcase name="two"/>',
        '<testcase name="one"><error/></testcase><testcase name="two"/>',
        '<testcase name="one"/>', '', '<testcase name="one"/><testcase name="one"/>',
    ]:
        report.write_text('<testsuites><testsuite>' + cases + '</testsuite></testsuites>', encoding='utf-8')
        with pytest.raises(ValueError, match='native cases'):
            verify(report, 2)


def test_native_release_index_uses_exact_approved_bytes_despite_reviewed_tag_rename():
    select = getattr(native, 'reviewed_wheel_url', None)
    assert callable(select), 'official wheel selection for locked renamed payload is missing'
    identity = dict(sha256='a' * 64, bytes=123)
    item = dict(filename='python_dateutil-2.9.0.post0-py2.py3-none-any.whl',
        url='https://files.pythonhosted.org/approved.whl', packagetype='bdist_wheel',
        size=123, digests={'sha256': 'a' * 64})
    destination = 'python_dateutil-2.9.0.post0-py3-none-any.whl'
    assert select({'urls': [item]}, destination, identity) == item['url']
    for changes in [dict(digests={'sha256': 'b' * 64}), dict(size=124), dict(packagetype='sdist'),
            dict(filename='foreign-1.0-py3-none-any.whl'), dict(url='https://foreign.invalid/approved.whl'),
            dict(url='http://files.pythonhosted.org/approved.whl')]:
        with pytest.raises(ValueError):
            select({'urls': [dict(item, **changes)]}, destination, identity)


def test_native_release_optimized_interpreter_keeps_owned_identity_refusals():
    resource, actual, network = mysql_observations()
    actual['Config']['Labels']['agentogami.test-owner'] = 'foreign'
    root = Path(__file__).resolve().parents[1]
    code = ('import sys,json\n'
        'sys.path.insert(0, ' + repr(str(root)) + ')\n'
        'from agentogami.testing.native_release import validate_mysql_resource\n'
        'data=json.loads(' + repr(json.dumps([resource, actual, network])) + ')\n'
        'try:\n validate_mysql_resource(*data)\n'
        'except ValueError:\n sys.exit(0)\n'
        'sys.exit(42)\n')
    done = subprocess.run([sys.executable, '-I', '-B', '-O', '-c', code], capture_output=True, timeout=15)
    assert done.returncode == 0, 'optimized Python removed the ownership refusal'
