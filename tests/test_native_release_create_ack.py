"""Lost creation replies at the bounded Docker subprocess boundary."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

from agentogami.testing import native_release as native


class CreateAckDaemon:
    def __init__(self, owned, kind, error, change=None):
        self.owned, self.kind, self.error, self.change = owned, kind, error, change
        self.objects, self.calls, self.removed = {}, [], []

    def run(self, argv, **kwargs):
        assert kwargs['timeout'] <= 30
        self.calls.append(argv)
        args = argv[1:]
        if args[:2] == ['image', 'inspect']:
            item = dict(Id='sha256:' + 'd' * 64, Os='linux', Architecture='amd64', RepoDigests=[native.MYSQL_IMAGE])
            return subprocess.CompletedProcess(argv, 0, json.dumps([item]), '')
        kind = 'network' if args[0] == 'network' else 'container'
        if args[:2] == ['network', 'create'] or args[0] == 'create':
            labels = dict(arg.split('=', 1) for i, arg in enumerate(args) if args[i - 1] == '--label')
            if kind == 'network':
                item = dict(Id='c' * 64, Name=self.owned.network, Internal=True, Driver='bridge', Labels=labels)
            else:
                image_index = args.index(native.MYSQL_IMAGE)
                item = dict(Id='b' * 64, Name='/' + self.owned.name, Image='sha256:' + 'd' * 64,
                    State=dict(Status='created', Running=False),
                    Config=dict(Image=native.MYSQL_IMAGE, Labels=labels, Cmd=args[image_index + 1:],
                        Env=['MYSQL_ROOT_PASSWORD_FILE=/run/agentogami-private/root-password.txt']),
                    HostConfig=dict(Memory=1073741824, MemorySwap=1073741824, NanoCpus=1000000000,
                        NetworkMode=self.owned.network_id, PortBindings={}, Privileged=False,
                        Tmpfs=dict(arg.split(':', 1) for i, arg in enumerate(args) if args[i - 1] == '--tmpfs'),
                        Mounts=[dict(Type='bind', Source=str(self.owned.root / suffix), Target=target, ReadOnly=True)
                            for suffix, target in [('', '/run/agentogami-private'), ('tls', '/run/agentogami-tls')]]),
                    NetworkSettings=dict(Networks={self.owned.network: {'NetworkID': ''}}))
            self.objects[kind] = item
            if kind == self.kind:
                if self.change:
                    self.change(item)
                raise self.error
            return subprocess.CompletedProcess(argv, 0, item['Id'], '')
        if len(args) > 1 and args[1] == 'inspect':
            kind = args[0]
            item = self.objects.get(kind)
            if not item:
                return subprocess.CompletedProcess(argv, 1, '', 'daemon unavailable')
            assert args[2] in {item['Id'], item['Name'].lstrip('/')}
            return subprocess.CompletedProcess(argv, 0, json.dumps([deepcopy(item)]), '')
        if args[0] == 'rm' or args[:2] == ['network', 'rm']:
            kind = 'container' if args[0] == 'rm' else 'network'
            assert args[-1] == self.objects[kind]['Id'], 'removal must capture an immutable ID'
            if kind == 'network' and 'container' in self.objects:
                return subprocess.CompletedProcess(argv, 1, '', 'active endpoints')
            self.removed.append(kind)
            del self.objects[kind]
            return subprocess.CompletedProcess(argv, 0, '', '')
        raise AssertionError(argv)


@pytest.mark.parametrize('kind', ['network', 'container'])
@pytest.mark.parametrize('interrupted', [False, True])
def test_native_create_ack_effect_before_reply_is_reconciled(monkeypatch, tmp_path, kind, interrupted):
    owned = native.OwnedMySQL(tmp_path / 'private')
    error = KeyboardInterrupt('handled interrupt') if interrupted else subprocess.TimeoutExpired(['docker'], 30)
    daemon = CreateAckDaemon(owned, kind, error)
    monkeypatch.setattr(subprocess, 'run', daemon.run)
    with pytest.raises(KeyboardInterrupt if interrupted else RuntimeError):
        with owned:
            pytest.fail('lost acknowledgement must not yield')
    assert daemon.objects == {}, 'effect-before-response left an owned resource behind'
    assert daemon.removed == (['container', 'network'] if kind == 'container' else ['network'])
    assert not owned.root.exists()
    assert sum(c[1] == 'create' for c in daemon.calls) == (kind == 'container')
    assert not any('ls' in c or 'prune' in c for c in daemon.calls)


@pytest.mark.parametrize('kind', ['network', 'container'])
@pytest.mark.parametrize('mismatch', ['owner', 'invocation', 'name', 'configuration'])
def test_native_create_ack_foreign_or_changed_identity_is_never_removed(monkeypatch, tmp_path, kind, mismatch):
    owned = native.OwnedMySQL(tmp_path / 'private')

    def change(item):
        labels = item['Labels'] if kind == 'network' else item['Config']['Labels']
        if mismatch == 'owner':
            labels[native.LABEL] = 'foreign'
        elif mismatch == 'invocation':
            labels['agentogami.test-invocation'] = 'f' * 32
        elif mismatch == 'name':
            item['Name'] += '-reused'
        elif kind == 'network':
            item['Internal'] = False
        else:
            item['Config']['Image'] = 'mysql:mutable'

    daemon = CreateAckDaemon(owned, kind, subprocess.TimeoutExpired(['docker'], 30), change)
    monkeypatch.setattr(subprocess, 'run', daemon.run)
    with pytest.raises((RuntimeError, ValueError)):
        with owned:
            pytest.fail('foreign object must not yield')
    assert kind in daemon.objects and kind not in daemon.removed
    assert not getattr(owned, 'cleanup_complete', True), 'unknown cleanup cannot be reported as success'


def test_native_create_ack_inspect_failure_stays_unknown(monkeypatch, tmp_path):
    owned = native.OwnedMySQL(tmp_path / 'private')
    daemon = CreateAckDaemon(owned, 'container', subprocess.TimeoutExpired(['docker'], 30))

    def unavailable(argv, **kwargs):
        if argv[1:3] == ['container', 'inspect']:
            raise subprocess.TimeoutExpired(argv, 30)
        return daemon.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, 'run', unavailable)
    with pytest.raises(RuntimeError, match='cleanup'):
        with owned:
            pytest.fail('unknown create must not yield')
    assert 'container' in daemon.objects and owned.root.exists()
    assert not owned.cleanup_complete


def test_native_create_ack_reinspect_id_catches_replacement(monkeypatch, tmp_path):
    owned = native.OwnedMySQL(tmp_path / 'private')
    daemon = CreateAckDaemon(owned, 'network', subprocess.TimeoutExpired(['docker'], 30))

    def replaced(argv, **kwargs):
        result = daemon.run(argv, **kwargs)
        if argv[1:3] == ['network', 'inspect'] and argv[-1] == owned.network:
            daemon.objects['network']['Id'] = 'e' * 64
        return result

    monkeypatch.setattr(subprocess, 'run', replaced)
    with pytest.raises((RuntimeError, ValueError)):
        with owned:
            pytest.fail('replaced identity must not yield')
    assert daemon.removed == []
    assert not getattr(owned, 'cleanup_complete', True)


@pytest.mark.parametrize('change', ['image_id', 'command', 'env', 'memory', 'network', 'mount', 'tmpfs'])
def test_native_create_ack_reconciliation_requires_requested_container_configuration(monkeypatch, tmp_path, change):
    owned = native.OwnedMySQL(tmp_path / 'private')

    def modify(item):
        if change == 'image_id':
            item['Image'] = 'sha256:' + 'e' * 64
        elif change == 'command':
            item['Config']['Cmd'] = ['foreign']
        elif change == 'env':
            item['Config']['Env'].append('MYSQL_ROOT_PASSWORD_FILE=/foreign')
        elif change == 'memory':
            item['HostConfig']['Memory'] = 0
        elif change == 'network':
            item['NetworkSettings']['Networks'][owned.network]['NetworkID'] = 'e' * 64
        elif change == 'mount':
            item['HostConfig']['Mounts'][0]['Source'] = '/foreign'
        else:
            item['HostConfig']['Tmpfs'] = {}

    daemon = CreateAckDaemon(owned, 'container', subprocess.TimeoutExpired(['docker'], 30), modify)
    monkeypatch.setattr(subprocess, 'run', daemon.run)
    with pytest.raises(RuntimeError, match='reconciliation unknown'):
        with owned:
            pytest.fail('changed creation configuration must not yield')
    assert daemon.removed == [] and not owned.cleanup_complete


def test_native_create_ack_same_owner_concurrent_invocation_is_foreign(monkeypatch, tmp_path):
    owned = native.OwnedMySQL(tmp_path / 'private')
    concurrent = native.OwnedMySQL(tmp_path / 'other-private', owner=owned.owner)
    assert concurrent.name == owned.name

    def foreign(item):
        item['Labels'][native.INVOCATION_LABEL] = concurrent.invocation

    daemon = CreateAckDaemon(owned, 'network', subprocess.TimeoutExpired(['docker'], 30), foreign)
    monkeypatch.setattr(subprocess, 'run', daemon.run)
    with pytest.raises(RuntimeError, match='reconciliation unknown'):
        with owned:
            pytest.fail('same owner cannot establish invocation ownership')
    assert daemon.removed == [] and not owned.cleanup_complete


@pytest.mark.parametrize('change', ['invocation', 'configuration'])
def test_native_create_ack_reinspection_revalidates_current_authority(monkeypatch, tmp_path, change):
    owned = native.OwnedMySQL(tmp_path / 'private')
    daemon = CreateAckDaemon(owned, 'network', subprocess.TimeoutExpired(['docker'], 30))

    def changed(argv, **kwargs):
        result = daemon.run(argv, **kwargs)
        if argv[1:3] == ['network', 'inspect'] and argv[-1] == owned.network:
            if change == 'invocation':
                daemon.objects['network']['Labels'][native.INVOCATION_LABEL] = 'f' * 32
            else:
                daemon.objects['network']['Internal'] = False
        return result

    monkeypatch.setattr(subprocess, 'run', changed)
    with pytest.raises(ValueError, match='ownership'):
        with owned:
            pytest.fail('stale reconciliation cannot authorize removal')
    assert daemon.removed == [] and not owned.cleanup_complete


def test_native_create_ack_remove_failure_is_explicit_and_preserves_private_inputs(monkeypatch, tmp_path):
    owned = native.OwnedMySQL(tmp_path / 'private')
    daemon = CreateAckDaemon(owned, 'container', subprocess.TimeoutExpired(['docker'], 30))

    def refused(argv, **kwargs):
        if argv[1] == 'rm':
            return subprocess.CompletedProcess(argv, 1, '', 'private daemon diagnostic')
        return daemon.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, 'run', refused)
    with pytest.raises(RuntimeError, match='Owned cleanup failed: container cleanup') as caught:
        with owned:
            pytest.fail('failed cleanup cannot yield')
    assert 'private daemon diagnostic' not in str(caught.value)
    assert daemon.removed == [] and owned.root.exists() and not owned.cleanup_complete


def test_native_create_ack_cli_receipt_reports_unknown_cleanup_as_false(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/native_release_checks.py'
    spec = importlib.util.spec_from_file_location('native_create_ack_cli', script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setenv('AGENTOGAMI_REQUIRE_POSTGRES', '1')
    monkeypatch.setenv('AGENTOGAMI_TEST_DATABASE_URL', 'explicit-test-only')
    monkeypatch.setattr(cli, 'verify_sandbox_context', lambda *a: None)
    monkeypatch.setattr(cli, 'docker', lambda *a: None)
    monkeypatch.setattr(cli, 'load_sandbox_archive', lambda *a, **k: {'pinned': 'owned@sha256:' + 'a' * 64})
    monkeypatch.setattr(cli, 'remove_owned_image', lambda *a: None)
    monkeypatch.setattr(cli, 'verify_pytest_report', lambda report, count: count)

    class UnknownCreation(native.OwnedMySQL):
        def start(self):
            self.creation_intents['network'] = {'name': self.network}
            self.pending_creates.add('network')
            raise RuntimeError('creation outcome unknown')

    monkeypatch.setattr(cli, 'OwnedMySQL', UnknownCreation)

    def completed(argv, **kwargs):
        for arg in argv:
            if arg.startswith('--junitxml='):
                Path(arg.split('=', 1)[1]).write_text('<testsuites/>', encoding='utf-8')
        return subprocess.CompletedProcess(argv, 0, '', '')

    monkeypatch.setattr(subprocess, 'run', completed)
    output = tmp_path / 'output'
    assert cli.main(['--output-dir', str(output), '--sandbox-inputs', str(tmp_path),
        '--sandbox-base', str(tmp_path), '--sandbox-archive', str(tmp_path / 'unused.tar')]) == 1
    receipt = json.loads((output / 'receipt.json').read_bytes())
    assert receipt['status'] == 'failed' and receipt['cleanup']['mysql'] is False
    assert receipt['error_type'] == 'RuntimeError'
