"""04.57/D182; design7.3,8.3: reviewed wheels, never a package resolver.

NET-NEW multi-user glue: the operator's immutable catalog is necessary but never
sufficient authority. TaskExecutionAuthority binds it to current staff approval;
SandboxOutputs rechecks that proof at every I/O and result admission. Reuse the
existing guarded web transport, execution intent and bounded scratch artifacts.
The initial installer supports universal pure-Python wheels with exact metadata
dependencies only; unsupported tags/markers/ranges fail closed, never build.
"""
import hashlib
import io
import json
import re
import stat
from email.parser import BytesParser
from types import MappingProxyType
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

import httpx
from pydantic import ConfigDict, Field

from agentogami.adapters.execution import _manifest_path
from agentogami.adapters.http.web import checked_url, create_web_client
from agentogami.capabilities.exec.packages import PackagePin
from agentogami.contracts import ExecFile, GuardViolation, Scope
from agentogami.hosts.sandbox_outputs import SandboxOutputs


class ReviewedWheel(PackagePin):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    index: str
    url: str
    filename: str
    licence: str
    dependencies: list[str]
    requires_python: str | None
    imports: list[str] = Field(min_length=1, max_length=32)


def _index(value):
    target = checked_url(value)
    parsed = urlsplit(value)
    if (target.scheme != 'https' or parsed.query or parsed.fragment or not parsed.path.endswith('/')
            or unquote(parsed.path) != parsed.path or any(p in {'.', '..'} for p in parsed.path.split('/'))):
        raise GuardViolation('package index requires a canonical credential-free HTTPS path')
    return value


class PackageInstaller:
    def __init__(self, *, wheels, python_version, max_wheel_bytes, max_unpacked_bytes, max_files,
                 _network_backend=None):
        # NET-NEW limits are mandatory trusted operator inputs, never silently
        # inherited from pip, HTTPX, a wheel or an unbounded dependency graph.
        if (len(python_version) != 2 or python_version[0] != 3
                or any(type(n) is not int or n < 1 for n in python_version)
                or any(type(n) is not int or n < 1 for n in (max_wheel_bytes, max_unpacked_bytes, max_files))):
            raise ValueError('package installer requires explicit positive bounds and Python3 identity')
        entries = [ReviewedWheel.model_validate(value) for value in wheels]
        if not 1 <= len(entries) <= 32 or len({(w.name, w.version, w.sha256) for w in entries}) != len(entries):
            raise ValueError('package review catalog is empty, duplicate or unbounded')
        for wheel in entries:
            _index(wheel.index)
            checked_url(wheel.url)
            if (wheel.licence not in {'MIT', 'BSD-2-Clause', 'BSD-3-Clause', 'Apache-2.0', 'MPL-2.0'}
                    or '/' in wheel.filename or '\\' in wheel.filename
                    or wheel.filename != wheel.name.replace('-', '_')+'-'+wheel.version+'-py3-none-any.whl'
                    or wheel.url != wheel.index+wheel.filename
                    or any(not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*', n)
                           for n in wheel.imports)):
                raise ValueError('package wheel review is unsupported')
        self.wheels = MappingProxyType({(w.name, w.version, w.sha256): w for w in entries})
        self.python_version = tuple(python_version)
        self.max_wheel_bytes, self.max_unpacked_bytes, self.max_files = max_wheel_bytes, max_unpacked_bytes, max_files
        self._network_backend = _network_backend

    def plan(self, args, scope):
        if (scope is None or scope.package_index != args['index'] or not scope.packages
                or args['packages'] != [p.model_dump(mode='json') for p in scope.packages]):
            raise GuardViolation('package lock or index is outside the approved task scope')
        selected = []
        for pin in scope.packages:
            wheel = self.wheels.get((pin.name, pin.version, pin.sha256))
            if wheel is None or wheel.index != args['index']:
                raise GuardViolation('package wheel lacks its exact reviewed hash/index/licence')
            selected.append(wheel)
        versions = {w.name: w.version for w in selected}
        for wheel in selected:
            for dependency in wheel.dependencies:
                match = re.fullmatch(r'([A-Za-z0-9_-]+)\s*(?:\(==([0-9.a-z]+)\)|==([0-9.a-z]+))', dependency)
                if match is None or versions.get(match[1].lower().replace('_', '-')) != (match[2] or match[3]):
                    raise GuardViolation('package dependency is not an exact fully reviewed lock entry')
        return [w.model_dump(mode='json') for w in selected]

    def verify(self, wheel, data):
        """Parse only data on the host; never import/extract/execute a wheel."""
        wheel = ReviewedWheel.model_validate(wheel)
        if len(data) > self.max_wheel_bytes or hashlib.sha256(data).hexdigest() != wheel.sha256:
            raise GuardViolation('package wheel bytes differ from their reviewed hash')
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if len(entries) > self.max_files or sum(e.file_size for e in entries) > self.max_unpacked_bytes:
                    raise ValueError
                seen = set()
                for entry in entries:
                    path = entry.filename.rstrip('/')
                    _manifest_path(path)
                    mode = entry.external_attr >> 16
                    if (path.casefold() in seen or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)
                            or entry.flag_bits & 1 or any(p.endswith('.data') for p in path.split('/'))
                            or path.endswith('.pth')):
                        raise ValueError
                    seen.add(path.casefold())
                prefix = wheel.name.replace('-', '_')+'-'+wheel.version+'.dist-info/'
                metadata = BytesParser().parsebytes(archive.read(prefix+'METADATA'))
                kind = BytesParser().parsebytes(archive.read(prefix+'WHEEL'))
                if (metadata.get_all('Name') != [wheel.name] or metadata.get_all('Version') != [wheel.version]
                        or metadata.get_all('Requires-Dist', []) != wheel.dependencies
                        or metadata.get('Requires-Python') != wheel.requires_python
                        or (metadata.get('License-Expression') or metadata.get('License')) != wheel.licence
                        or kind.get_all('Wheel-Version') != ['1.0']
                        or 'py3-none-any' not in kind.get_all('Tag', [])
                        or not set(kind.get_all('Tag', [])) <= {'py2-none-any', 'py3-none-any'}
                        or kind.get('Root-Is-Purelib', '').lower() != 'true'):
                    raise ValueError
                # CRC validation is bounded by the reviewed unpacked-byte cap.
                if archive.testzip() is not None:
                    raise ValueError
        except (BadZipFile, KeyError, ValueError, OSError, RuntimeError, UnicodeError):
            raise GuardViolation('package wheel metadata, paths, Python or size is unsupported') from None

    async def download(self, plan, prove):
        data = {}
        async with create_web_client(max_response_bytes=self.max_wheel_bytes,
                                     network_backend=self._network_backend) as client:
            for wheel in plan:
                await prove()  # current approval/fence after every lock wait, before send
                try:
                    request = httpx.Request('GET', checked_url(wheel['url']), headers={'Accept-Encoding': 'identity'},
                        extensions={'timeout': {'connect': 10.0, 'read': 10.0, 'write': 10.0, 'pool': 10.0}})
                    # No cookie jar, merged credentials, ambient proxy or retry.
                    # Refusing every redirect is stricter than following a new
                    # destination: no redirect request is ever dispatched.
                    response = await client.send(request, follow_redirects=False)
                    await prove()
                    if response.status_code != 200:
                        raise ValueError
                    body = response.content
                    self.verify(wheel, body)
                except (httpx.HTTPError, ValueError):
                    raise GuardViolation('package download refused; outcome requires reconciliation') from None
                data['.install/wheels/'+wheel['filename']] = body
        if sum(map(len, data.values())) > self.max_unpacked_bytes:
            raise GuardViolation('package lock exceeds its total storage bound')
        return data

    def argv(self, python, plan):
        options = json.dumps({'python': self.python_version, 'imports': [n for w in plan for n in w['imports']]},
            separators=(',', ':'))
        return (python, '-I', '-B', '-u', '-c', INSTALL_SOURCE, options)


# The mechanism is the already reviewed image recipe's fixed pip invocation,
# matching pip's hash-checking/local-wheel installation path; no copied package
# code runs on host. This source runs exclusively inside the isolated container.
INSTALL_SOURCE = '''import importlib,json,os,subprocess,sys
options=json.loads(sys.argv[1])
if list(sys.version_info[:2])!=options['python']: raise RuntimeError('package Python identity differs')
env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/scratch','TMPDIR':'/scratch','PIP_CONFIG_FILE':'/dev/null','PYTHONDONTWRITEBYTECODE':'1'}
result=subprocess.run([sys.executable,'-I','-B','-m','pip','install','--no-index','--no-deps','--require-hashes','--only-binary=:all:','--no-cache-dir','--no-compile','--disable-pip-version-check','--no-input','--target=/scratch/work/.installed','-r','/workspace/.install/requirements.txt'],env=env,stdin=subprocess.DEVNULL)
if result.returncode: sys.exit(result.returncode)
sys.path.insert(0,'/scratch/work/.installed')
for name in options['imports']:
    module=importlib.import_module(name)
    if not getattr(module,'__file__','').startswith('/scratch/work/.installed/'): raise RuntimeError('package import escaped installed root')
print('reviewed packages installed offline')
'''


class PackageOutputs(SandboxOutputs):
    """Reuse the existing artifact writer and exact redeemed execution proof."""
    def __init__(self, *, installer, extra=(), data=None, **kwargs):
        super().__init__(**kwargs)
        self.installer, self.extra, self.data = installer, tuple(extra), dict(data or {})

    async def manifest(self, principal, req):
        original = self._inputs.pop(req.op_id, None)
        base = await super().manifest(principal, req)
        if any(f.path.split('/')[0] in {'.install', '.installed'} for f in base):
            raise GuardViolation('package reserved input root collides with task files')
        if self.data and not self.extra:
            refs = []
            for path, data in sorted(self.data.items()):
                refs.append(ExecFile(path=path, ref=await self._put(self._live(), data)))
            self.extra = tuple(refs)
        combined = (*base, *self.extra)
        self._inputs[req.op_id]['input_files'] = [f.model_dump(mode='json') for f in combined]
        if original is not None and original != self._inputs[req.op_id]:
            raise GuardViolation('package original input manifest changed')
        return combined

    async def read_blob(self, principal, file):
        if file not in self.extra:
            return await super().read_blob(principal, file)
        active = self._live()
        if principal != active[0].deps.identity.principal:
            raise GuardViolation('package manifest principal changed')
        async with self.units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            await self._proof(uow, active)
            data = await self.artifacts.open(file.ref)
            await self._proof(uow, active)
        return data

    async def promote(self, principal, req, outputs, scratch):
        if self._live()[2].prepared.tool == 'install_packages':
            if (len(scratch) > self.installer.max_files
                    or sum(map(len, scratch.values())) > self.installer.max_unpacked_bytes
                    or any(not p.startswith('.installed/') for p in scratch)):
                raise GuardViolation('package installation output manifest refused')
        return await super().promote(principal, req, outputs, scratch)


async def installation_facts(uow, args, task, scope, installer):
    """Read the original successful journal; absence/unknown never grants replay."""
    from sqlalchemy import select
    from agentogami.capabilities.exec.journal import journal, _observation
    from agentogami.contracts import OperationStatus
    from agentogami.kernel.dispatch.prepare import action_digest
    from agentogami.kernel.dispatch.receipt import receipt_parts
    from agentogami.kernel.dispatch.capability import _clean
    from agentogami.kernel.state.repositories import OperationRepository, in_scope
    operation = await OperationRepository(uow.session, uow.scope).get(args['installation'])
    original = await uow.runs.get(operation.run_id)
    stored = operation.model_dump(mode='json')
    plan = installer.plan({'packages': [p.model_dump(mode='json') for p in scope.packages],
        'index': scope.package_index}, scope)
    if (operation.status is not OperationStatus.SUCCEEDED or operation.tool != 'install_packages'
            or operation.tool_version != '1' or operation.effect.value != 'execute'
            or stored['args'] != {'task': task['task_id'], 'index': scope.package_index,
                'packages': [p.model_dump(mode='json') for p in scope.packages]}
            or operation.preconditions.get('scope_operation') != task['execution_scope_operation']
            or operation.preconditions.get('image_digest') != scope.image_digest
            or stored['preconditions'].get('package_plan') != plan
            or operation.resource_key != 'exec:task:'+task['task_id']
            or operation.digest != action_digest(original.principal, tool=operation.tool,
                version=operation.tool_version, args=stored['args'], resource=operation.resource_key,
                preconditions=stored['preconditions'])):
        raise GuardViolation('package installation is not the exact current task/lock/image/scope receipt')
    row = (await uow.session.execute(select(journal).where(*in_scope(journal, uow.scope),
        journal.c.op_id == operation.op_id, journal.c.run_id == operation.run_id,
        journal.c.generation == operation.generation, journal.c.state == 'finished'))).mappings().first()
    if row is None:
        raise GuardViolation('package installation lacks a known successful journal outcome')
    observed = _observation(row)
    result = observed.result
    if (result is None or result.exit_code != 0 or result.timed_out or observed.network_mode != 'none'
            or observed.request.image_digest != scope.image_digest
            or observed.request.argv != installer.argv(observed.request.argv[0], plan)
            or operation.receipt is None or receipt_parts(stored['receipt'])[0] != result.model_copy(update={
                'stdout_excerpt': _clean(result.stdout_excerpt), 'stderr_excerpt': _clean(result.stderr_excerpt)}).model_dump(mode='json')):
        raise GuardViolation('package installation journal/result binding changed')
    files = [file for file in result.scratch_files if file.path.startswith('.installed/')]
    paths = set()
    for file in files:
        _manifest_path(file.path)
        if file.path.casefold() in paths:
            raise GuardViolation('package installed manifest has duplicate paths')
        paths.add(file.path.casefold())
    if (not files or len(files) > installer.max_files
            or sum(file.ref.size for file in files) > installer.max_unpacked_bytes):
        raise GuardViolation('package installed manifest is empty or exceeds its reviewed bounds')
    return {'op_id': operation.op_id, 'result_hash': row['result_hash'],
        'files': [file.model_dump(mode='json') for file in files]}
