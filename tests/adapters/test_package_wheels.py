"""04.57: reviewed bytes, wheel-only metadata and guarded acquisition."""
import hashlib
import io
import stat
from zipfile import ZipFile, ZipInfo

import pytest

from agentogami.contracts import GuardViolation
from agentogami.hosts.package_install import PackageInstaller
from agentogami.capabilities.tasks.execution_scope import TaskExecutionScope
from agentogami.testing.db import run_async
from test_web_fetch import Network, response, resolver

INDEX = 'https://packages.example.test/reviewed/'


def wheel_bytes(*, attack=None, dependency=None):
    data = io.BytesIO()
    with ZipFile(data, 'w') as archive:
        prefix = 'helper-1.0.dist-info/'
        metadata = 'Metadata-Version: 2.1\nName: helper\nVersion: 1.0\nLicense: MIT\nRequires-Python: >=3.10\n'
        if attack == 'metadata': metadata = metadata.replace('Name: helper', 'Name: confused')
        if dependency: metadata += 'Requires-Dist: '+dependency+'\n'
        archive.writestr(prefix+'METADATA', metadata+'\n')
        archive.writestr(prefix+'WHEEL', 'Wheel-Version: '+('2.0' if attack == 'wheel_version' else '1.0')+'\nRoot-Is-Purelib: true\nTag: '
            +('cp312-cp312-win_amd64' if attack == 'platform' else 'py3-none-any')+'\n')
        path = '../escaped.py' if attack == 'path' else 'helper.py'
        archive.writestr(path, 'VALUE=1\n')
        if attack == 'symlink':
            entry = ZipInfo('alias.py')
            entry.create_system = 3
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(entry, '/host/secret')
        if attack == 'pth': archive.writestr('execute.pth', 'import evil')
        if attack == 'data': archive.writestr('helper-1.0.data/scripts/effect', 'effect')
        if attack == 'duplicate': archive.writestr('HELPER.py', 'VALUE=2\n')
    return data.getvalue()


def catalog(data, *, network=None, **bounds):
    entry = {'name': 'helper', 'version': '1.0', 'sha256': hashlib.sha256(data).hexdigest(),
        'index': INDEX, 'url': INDEX+'helper-1.0-py3-none-any.whl', 'filename': 'helper-1.0-py3-none-any.whl',
        'licence': 'MIT', 'dependencies': [], 'requires_python': '>=3.10', 'imports': ['helper']}
    service = PackageInstaller(wheels=[entry], python_version=[3, 11],
        _network_backend=network, **{'max_wheel_bytes': 65536, 'max_unpacked_bytes': 65536,
            'max_files': 16, **bounds})
    return service, entry


@pytest.mark.parametrize('attack', ['hash', 'metadata', 'platform', 'path', 'symlink', 'pth', 'data', 'duplicate',
    'unreviewed_dependency', 'bytes', 'files', 'wheel_version'])
def test_installer_refuses_mutated_or_unsafe_reviewed_wheel(attack):
    data = wheel_bytes(attack=attack, dependency='unknown==9.9' if attack == 'unreviewed_dependency' else None)
    service, entry = catalog(data, **({'max_unpacked_bytes': 16} if attack == 'bytes' else
        {'max_files': 1} if attack == 'files' else {}))
    if attack == 'hash': data += b'changed bytes'
    with pytest.raises(GuardViolation):
        service.verify(entry, data)


def test_installer_dependency_lock_cannot_resolve_ranges_sources_or_confusion():
    data = wheel_bytes()
    service, entry = catalog(data)
    for dependency in ['other>=1', 'other @ https://evil.test/a.whl', 'other==1.0', 'other==1.0; extra == "x"']:
        entry['dependencies'] = [dependency]
        service = PackageInstaller(wheels=[entry], python_version=[3, 11], max_wheel_bytes=65536,
            max_unpacked_bytes=65536, max_files=16)
        scope = TaskExecutionScope.model_validate({'goal': 'test', 'image_digest': 'sha256:'+'1'*64,
            'egress_hosts': ['packages.example.test:443'], 'credential_refs': [], 'package_index': INDEX,
            'packages': [{key: entry[key] for key in ('name', 'version', 'sha256')}],
            'expires_at': '2099-01-01T00:00:00Z'})
        with pytest.raises(GuardViolation, match='dependency'):
            service.plan({'packages': [p.model_dump(mode='json') for p in scope.packages], 'index': INDEX}, scope)


@pytest.mark.parametrize('attack', ['redirect', 'private', 'mixed', 'changed_bytes'])
def test_installer_acquisition_checks_redirect_address_and_exact_bytes(monkeypatch, attack):
    data = wheel_bytes()
    answers = [['127.0.0.1']] if attack == 'private' else [['93.184.216.34', '10.0.0.1']] if attack == 'mixed' else [['93.184.216.34']]
    resolver(monkeypatch, answers)
    network = Network(response(status=302, headers=b'Location: https://127.0.0.1/private\r\n') if attack == 'redirect'
        else response(data+b'mutated' if attack == 'changed_bytes' else data))
    service, entry = catalog(data, network=network)
    checks = []
    async def prove(): checks.append('current authority')
    with pytest.raises((GuardViolation, ValueError)):
        run_async(service.download([entry], prove))
    assert network.connected == ([] if attack in {'private', 'mixed'} else [('93.184.216.34', 443)])
    assert len(checks) >= 1


def test_installer_acquisition_never_reads_proxy_auth_or_cookie_state(monkeypatch):
    data = wheel_bytes()
    resolver(monkeypatch, [['93.184.216.34']])
    monkeypatch.setenv('HTTPS_PROXY', 'http://ambient-credential:sentinel@127.0.0.1:1')
    network = Network(response(data))
    service, entry = catalog(data, network=network)
    checks = []
    async def prove(): checks.append('current authority')
    result = run_async(service.download([entry], prove))
    assert result == {'.install/wheels/helper-1.0-py3-none-any.whl': data}
    assert checks == ['current authority', 'current authority']
    request = b''.join(network.writes).lower()
    assert b'authorization' not in request and b'cookie:' not in request and b'sentinel' not in request
