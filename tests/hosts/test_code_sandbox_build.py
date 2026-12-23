"""S1 / (manager answer 1): a designed agent runs as `operator` only together with the code sandbox and an internal
audience; the profile is derived, never chosen alone, and the build card says in plain words what it means."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentogami.hosts.buildspec_destination import _SpecRefused, build_card, compile_typed_draft
from agentogami.hosts.client import load_client

ROOT = Path(__file__).resolve().parents[2]


class _Store:
    def __init__(self, profile='act', audience='customer'):
        self.profile, self.audience = profile, audience

    def build_profile(self, wid):
        return {'profile': self.profile, 'revision': 0, 'actor': None}

    def build_audience(self, wid):
        return {'audience': self.audience, 'revision': 0, 'actor': None}


def _draft(capabilities):
    spec = load_client(ROOT / 'examples' / 'assist_minimal', 'dev').spec.model_dump(mode='json')
    spec['capabilities'] = capabilities
    return SimpleNamespace(spec=spec, spec_hash='ab' * 32, evidence=None)


def _deployment():
    return load_client(ROOT / 'clients' / 'brain', 'dev').spec


@pytest.mark.parametrize('chosen', ['assist', 'act'])
def test_a_design_with_the_code_sandbox_is_built_as_operator(chosen):
    compiled, *_ = compile_typed_draft(_Store(profile=chosen), 'ws_' + 'a' * 12, _draft({'code_sandbox': {}}),
                                       _deployment(), override={'audience': 'internal'})
    assert compiled.profile.value == 'operator' and compiled.audience == 'internal'


def test_a_design_without_the_code_sandbox_keeps_the_chosen_profile():
    compiled, *_ = compile_typed_draft(_Store(profile='act'), 'ws_' + 'a' * 12, _draft({}), _deployment(),
                                       override={'audience': 'internal'})
    assert compiled.profile.value == 'act'


def test_operator_without_the_code_sandbox_is_refused():
    with pytest.raises(_SpecRefused) as refused:
        compile_typed_draft(_Store(), 'ws_' + 'a' * 12, _draft({}), _deployment(),
                            override={'profile': 'operator', 'audience': 'internal'})
    [item] = refused.value.report['refusals']
    assert item['rule'] == 'operator-without-sandbox'


def test_the_build_card_says_in_plain_words_that_the_agent_runs_code_in_its_own_sandbox():
    card = build_card({'spec': {'profile': 'operator', 'audience': 'internal'},
                       'build_profile': {'profile': 'act', 'revision': 0, 'actor': None},
                       'build_audience': {'audience': 'internal', 'revision': 1, 'actor': 'u1'}})
    assert card['profile']['value'] == 'operator' and card['profile']['allowed'] == []
    assert 'runs code in its own private sandbox' in card['profile']['words']
    assert card['profile']['words'].endswith('Anything else that needs approval waits until a person says yes.')
    assert 'as with act' not in card['profile']['words'], "the profile's internal name says nothing to the client"
    plain = build_card({'spec': {'profile': 'act', 'audience': 'internal'},
                        'build_profile': {'profile': 'act', 'revision': 1, 'actor': 'u1'},
                        'build_audience': {'audience': 'internal', 'revision': 1, 'actor': 'u1'}})
    assert 'words' not in plain['profile'] and plain['profile']['allowed'] == ['assist', 'act']


def test_the_designer_judges_a_draft_with_the_code_sandbox_as_it_will_be_built():
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.brain_designer_tools import designer_hooks
    seen = []
    check = lambda spec: seen.append(spec.profile.value) or SimpleNamespace(refusals=[], warnings=())   # reads warnings
    composer = SimpleNamespace(validate=check, validate_build=check)   # The designer runs validate_build
    routes = SimpleNamespace(bounded=lambda spec, **_: seen.append(('bounded', spec.profile.value)), composer=composer)
    client = load_client(ROOT / 'clients' / 'brain', 'dev')
    _defaults, validate, _base = designer_hooks(SimpleNamespace(routes=routes, client=client))
    spec = AgentSpec.model_validate({**_draft({'code_sandbox': {}}).spec, 'profile': 'act', 'audience': 'internal'})
    assert validate(spec) == []
    assert seen == [('bounded', 'operator'), 'operator']


def test_the_self_test_world_accepts_the_code_sandbox_and_a_case_gets_its_own_sidecar(tmp_path):
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.contracts import AgentSpec, SpecRef
    from agentogami.hosts.test_world import TestWorldHost
    from agentogami.kernel.compose.load import spec_hash
    raw = {**_draft({'code_sandbox': {}}).spec, 'profile': 'operator', 'audience': 'internal',
           'tools': {'modules': []}}
    spec = AgentSpec.model_validate(raw)
    scope = QualityScope(client_id='client-sbx', tenant_id='t1', workspace_id='w1', subject_id='u1')
    ref = SpecRef(client_id=scope.client_id, name=spec.name, version=spec.version, spec_hash=spec_hash(spec))

    async def authorize(connection, selected):
        raise AssertionError('accepting a target reaches no database')
    world = TestWorldHost(QualityHostStore(None, authorize=authorize), scope=scope, target_ref=ref)
    # a real client has a root (item C reads its connected MCP modules there); this one has no module
    world.validate_client(SimpleNamespace(spec=spec, root=tmp_path))   # refused before S1: an unsupported adapter

    from agentogami.adapters.code_sandbox.launcher import DockerSidecars, SidecarLimits
    from agentogami.hosts.code_sandbox import CodeSandboxHost
    limits = SidecarLimits(cpus=1.0, memory_bytes=256 << 20, max_processes=64, work_bytes=64 << 20)
    host = CodeSandboxHost(launcher=DockerSidecars(image='sha256:' + 'c' * 64, limits=limits, host_id='h'))
    case = host.fresh()
    assert case is not host and case._launcher is not host._launcher and case.image_digest == host.image_digest


def test_each_designed_agent_gets_its_own_sidecar_with_only_its_own_skills():
    # Review round 1, finding 3: no host-wide skills folder; compose binds the port to the spec it builds.
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.code_sandbox import CodeSandboxHost
    from agentogami.kernel.compose.composer import _agent_bound
    from agentogami.testing.db import run_async
    asked = []

    class Launcher:
        image_digest = 'sha256:' + 'd' * 64

        async def connector(self, identity, agent, skills_dir=None):
            asked.append((agent, skills_dir))
            return object()
    spec_a = AgentSpec.model_validate({**_draft({'code_sandbox': {}}).spec, 'name': 'ws_a'})
    spec_b = AgentSpec.model_validate({**_draft({'code_sandbox': {}}).spec, 'name': 'ws_b'})
    host = CodeSandboxHost(launcher=Launcher(), skills_for=lambda spec: f'/skills-of/{spec.name}')
    port_a, port_b = _agent_bound(host.port(), spec_a), _agent_bound(host.port(), spec_b)
    assert port_a._agent != port_b._agent
    run_async(host.connector_for(SimpleNamespace(), port_a._agent))
    run_async(host.connector_for(SimpleNamespace(), port_b._agent))
    assert asked == [(port_a._agent, '/skills-of/ws_a'), (port_b._agent, '/skills-of/ws_b')]


def test_the_launcher_file_refuses_a_host_wide_skills_folder(tmp_path):
    import json
    from agentogami.hosts.code_sandbox import configured_code_sandbox
    from agentogami.hosts.settings import SettingsError
    config = tmp_path / 'sandbox.json'
    config.write_text(json.dumps({'image': 'sha256:' + 'e' * 64, 'skills_dir': '/srv/all-skills', 'limits': {
        'cpus': 1.0, 'memory_bytes': 256 << 20, 'max_processes': 64, 'work_bytes': 64 << 20}}))
    with pytest.raises(SettingsError):
        configured_code_sandbox({'AGENTOGAMI_CODE_SANDBOX_CONFIG': str(config)})


def _launcher_file(tmp_path, **extra):
    import json
    config = tmp_path / 'sandbox.json'
    config.write_text(json.dumps({'image': 'sha256:' + 'e' * 64, 'limits': {
        'cpus': 1.0, 'memory_bytes': 256 << 20, 'max_processes': 64, 'work_bytes': 64 << 20}, **extra}))
    return {'AGENTOGAMI_CODE_SANDBOX_CONFIG': str(config)}


def test_the_launcher_file_takes_an_absolute_writable_staging_root(tmp_path):
    # S1 / a brain host in Docker copies an agent's skills under a folder with the same path on the host.
    from agentogami.hosts.code_sandbox import configured_code_sandbox
    folder = tmp_path / 'staging'
    folder.mkdir()
    host = configured_code_sandbox(_launcher_file(tmp_path, staging_root=str(folder), host_id='stack-1'))
    assert host._launcher.staging_root == str(folder)
    assert configured_code_sandbox(_launcher_file(tmp_path))._launcher.staging_root is None


def test_a_staging_root_without_an_explicit_host_id_is_refused(tmp_path):
    """E1 review note 1: two dockerized brain hosts of one image would derive the same id from the same config path, and one
    host's start-up reaper would remove the other's sidecars and staged copies."""
    from agentogami.hosts.code_sandbox import configured_code_sandbox
    from agentogami.hosts.settings import SettingsError
    folder = tmp_path / 'staging'
    folder.mkdir()
    for extra in ({}, {'host_id': ''}, {'host_id': '  '}, {'host_id': 7}):
        with pytest.raises(SettingsError, match='AGENTOGAMI_CODE_SANDBOX_CONFIG.*explicit host_id'):
            configured_code_sandbox(_launcher_file(tmp_path, staging_root=str(folder), **extra))


@pytest.mark.parametrize('kind', ['relative', 'missing', 'a_file', 'read_only', 'comma', 'empty', 'not_text'])
def test_the_launcher_file_refuses_a_staging_root_that_is_not_an_absolute_writable_folder(tmp_path, kind):
    import os
    from agentogami.hosts.code_sandbox import configured_code_sandbox
    from agentogami.hosts.settings import SettingsError
    folder = tmp_path / 'staging'
    folder.mkdir()
    (tmp_path / 'file').write_text('x')
    value = {'relative': 'staging', 'missing': str(tmp_path / 'nowhere'), 'a_file': str(tmp_path / 'file'),
             'read_only': str(folder), 'comma': str(tmp_path / 'a,b'), 'empty': '', 'not_text': 7}[kind]
    if kind == 'comma':
        (tmp_path / 'a,b').mkdir()
    if kind == 'read_only':
        if os.geteuid() == 0:
            pytest.skip('root can write any folder')
        folder.chmod(0o500)
    try:
        with pytest.raises(SettingsError, match='AGENTOGAMI_CODE_SANDBOX_CONFIG.*staging_root'):
            configured_code_sandbox(_launcher_file(tmp_path, staging_root=value, host_id='stack-1'))
    finally:
        folder.chmod(0o700)


# A deployment that cannot run the code sandbox says so at design time, on the card, and at the build -----------------
# Live run bc1-uc09-r1 (Stack 2: the task sandbox, no code sandbox): the designer said "validated", two cards for the same hash
# were approved, and each build ended in "capability code_sandbox: invalid build or capability parts".
def _composer_without_the_code_sandbox():
    """A real Composer on the example's dev deploy whose host has only the task sandbox (no code sandbox binding)."""
    import sys
    sys.path.insert(0, str(ROOT / 'tests' / 'kernel' / 'compose'))
    sys.path.insert(0, str(ROOT / 'tests' / 'kernel' / 'budget'))
    from compose_harness import EXAMPLE, composer
    from test_design_build_check import _task_sandbox_only
    from agentogami.capabilities.catalog import CATALOG
    made = composer(None, catalog=dict(CATALOG), client_root=EXAMPLE)
    made._execution = _task_sandbox_only()
    return made


def _sandbox_design():
    from agentogami.contracts import AgentSpec
    raw = _draft({'code_sandbox': {}}).spec
    return AgentSpec.model_validate({**raw, 'profile': 'act', 'audience': 'internal', 'tools': {'modules': []}})


def test_the_designer_refuses_the_code_sandbox_where_the_deployment_cannot_run_it():
    from agentogami.hosts.brain_designer_tools import designer_hooks
    routes = SimpleNamespace(bounded=lambda spec, **_: None, composer=_composer_without_the_code_sandbox())
    _defaults, validate, _base = designer_hooks(SimpleNamespace(routes=routes, client=load_client(ROOT / 'clients' / 'brain', 'dev')))
    [refusal] = validate(_sandbox_design())
    assert refusal['rule'] == 'execute' and refusal['where'] == 'capabilities.code_sandbox', refusal
    assert 'cannot run on this deployment' in refusal['message'] and 'remove_capability code_sandbox' in refusal['hint']


def test_the_refusal_names_what_the_designer_can_do_here_and_the_design_without_it_passes():
    """Live builds: the hint ended "(its operator sets that up)", and the designer told the client to wait for an operator. A
    client has none. The hint says what can be done on this installation, and the same design without the capability passes."""
    from agentogami.hosts.brain_designer_tools import designer_hooks
    routes = SimpleNamespace(bounded=lambda spec, **_: None, composer=_composer_without_the_code_sandbox())
    _defaults, validate, _base = designer_hooks(SimpleNamespace(routes=routes, client=load_client(ROOT / 'clients' / 'brain', 'dev')))
    [refusal] = validate(_sandbox_design())
    assert 'operator' not in refusal['hint'].lower(), refusal['hint']
    assert 'tell the client plainly that this installation does not offer it' in refusal['hint'], refusal['hint']
    assert validate(_sandbox_design().model_copy(update={'capabilities': {}})) == []


def test_the_same_unbuildable_build_is_refused_before_any_card_each_time_it_is_asked(monkeypatch):
    """Rules 1 and 3 of the card's preparation runs the same check, so asking again for the same hash is refused again,
    with the same cause, and no card (no approval) exists either time."""
    from agentogami.hosts import buildspec_destination as destination_module
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    compiled = _sandbox_design().model_copy(update={'profile': type(_sandbox_design().profile)('operator')})
    monkeypatch.setattr(destination_module, 'compile_typed_draft', lambda *a, **kw: (compiled, 'sha256:' + 'a' * 64, {}, {}))
    monkeypatch.setattr(_KernelBuildDestination, '_compaction', lambda self, source: True)
    monkeypatch.setattr(_KernelBuildDestination, '_fallbacks', lambda self, source: None)   # No workspace store here either
    built = object.__new__(_KernelBuildDestination)
    built.routes = SimpleNamespace(bounded=lambda spec, **_: None, composer=_composer_without_the_code_sandbox())
    built.client, built.store, built.workspace_id = SimpleNamespace(spec=_deployment()), None, 'ws'
    reasons = []
    for _ in range(2):
        with pytest.raises(_SpecRefused) as refused:
            built._typed_manifest(SimpleNamespace(spec_hash='a' * 64))
        reasons.append(refused.value.model_reason)
    assert reasons[0] == reasons[1] and 'code_sandbox cannot run on this deployment' in reasons[0], reasons


def test_a_refused_build_says_its_cause_in_words():
    from agentogami.hosts.buildspec_destination import _build_refusal
    text = _build_refusal({'refusals': [{'rule': 'execute', 'where': 'capabilities.code_sandbox',
                                         'message': 'capability code_sandbox: code_sandbox cannot run on this deployment',
                                         'hint': 'send remove_capability code_sandbox'}]})
    assert text == ('build refused: capability code_sandbox: code_sandbox cannot run on this deployment '
                    '(fix: send remove_capability code_sandbox)')
