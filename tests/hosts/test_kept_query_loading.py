"""04.88 source repair: reserved declarations never execute module objects."""
import sys
import json
from dataclasses import replace
from types import ModuleType

import pytest
import yaml

from test_kept_query_candidates import fixed_query
from test_client_export_guards import export_inputs
from agentogami.adapters.sql.kept import kept_read
from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.hosts.buildspec_candidate import kept_query_candidate
from agentogami.hosts.check import check_client
from agentogami.hosts.kept_queries import check_module_sources, query_source
from agentogami.kernel.compose.tools import collect_bindings, collect_volatile


def _package(root):
    binding, query = fixed_query()
    candidate = kept_query_candidate(binding, query)
    name = 'agentogami_kept_' + candidate['version']
    package = root / 'src' / name
    package.mkdir(parents=True)
    source = package / '__init__.py'
    source.write_bytes(query_source(candidate).encode('utf-8'))
    return name, candidate, source


@pytest.mark.parametrize('walk', ['bindings', 'volatile'])
def test_kept_query_cached_alternate_cannot_supply_binding_or_volatile(tmp_path, monkeypatch, walk):
    from agentogami.kernel.context.volatile import volatile
    name, candidate, _ = _package(tmp_path)
    binding, query = fixed_query()
    alternate = ModuleType(name)
    alternate.__file__ = str(tmp_path / 'elsewhere' / '__init__.py')
    alternate.query = kept_read(kept_query_candidate(binding, replace(query, row_cap=1))['declaration'])

    @volatile
    async def stale_state(identity, messages):
        return 'alternate'

    alternate.stale_state = stale_state
    monkeypatch.setitem(sys.modules, name, alternate)
    monkeypatch.syspath_prepend(str(tmp_path / 'src'))
    assert check_module_sources(tmp_path, (name,))
    if walk == 'bindings':
        [loaded] = collect_bindings((name,), _client_root=tmp_path)
        assert loaded.spec.version == candidate['version']
        assert loaded is not alternate.query
    else:
        assert collect_volatile((name,), _client_root=tmp_path) is None
    assert sys.modules[name] is alternate


def test_kept_query_loader_requires_selected_root_and_ignores_search_path(tmp_path, monkeypatch):
    name, candidate, _ = _package(tmp_path)
    shadow = tmp_path / 'shadow' / name
    shadow.mkdir(parents=True)
    (shadow / '__init__.py').write_bytes(b'extra = 1\n')
    monkeypatch.syspath_prepend(str(tmp_path / 'shadow'))
    [loaded] = collect_bindings((name,), _client_root=tmp_path)
    assert loaded.spec.version == candidate['version']
    with pytest.raises(SpecRejected):
        collect_bindings((name,))
    with pytest.raises(SpecRejected):
        collect_bindings((name,), _client_root=tmp_path / 'missing')
    assert name not in sys.modules


def test_kept_query_check_refuses_changed_source_before_loading(tmp_path, monkeypatch, export_inputs):
    spec, deploy = export_inputs
    name, _, source = _package(tmp_path)
    # Harmless assignment: the regression observes generic import without a payload.
    source.write_text(source.read_text(encoding='utf-8') + 'extra = 1\n', encoding='utf-8')
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': [name]}})
    (tmp_path / 'agent.yaml').write_text(yaml.safe_dump(spec.model_dump(mode='json')), encoding='utf-8')
    (tmp_path / 'deploy').mkdir()
    (tmp_path / 'deploy' / 'dev.yaml').write_text(yaml.safe_dump(deploy.model_dump(mode='json')), encoding='utf-8')
    import agentogami.kernel.compose.tools as tools
    original = tools.importlib.import_module
    imported = []

    def observe(module, *args, **kwargs):
        if module == name:
            imported.append(module)
        return original(module, *args, **kwargs)

    monkeypatch.setattr(tools.importlib, 'import_module', observe)
    report = check_client(tmp_path, 'dev')
    assert imported == []
    assert not report.ok
    assert report.composition is None
    assert any(name in refusal.message for refusal in report.validation.refusals)


@pytest.mark.parametrize('configured', [False, True])
def test_kept_query_operator_preflight_keeps_client_root_and_explicit_backend(
        tmp_path, monkeypatch, export_inputs, configured):
    from agentogami.hosts import __main__ as entry
    from agentogami.hosts.check import _client_importable
    spec, deploy = export_inputs
    name, _, _ = _package(tmp_path)
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'profile': 'operator',
        'audience': 'internal', 'tools': {'modules': [name]}})
    (tmp_path / 'agent.yaml').write_text(yaml.safe_dump(spec.model_dump(mode='json')), encoding='utf-8')
    (tmp_path / 'deploy').mkdir()
    (tmp_path / 'deploy' / 'dev.yaml').write_text(yaml.safe_dump(deploy.model_dump(mode='json')), encoding='utf-8')
    digest = 'sha256:' + 'a' * 64
    config = tmp_path / 'sandbox.json'
    config.write_text(json.dumps({'image_digest': digest, 'image': 'python@' + digest,
        'staging_root': str(tmp_path), 'limits': {'cpus': 1.0, 'memory_bytes': 64 * 1024 * 1024,
        'max_processes': 24, 'wall_time_s': 20.0, 'output_bytes': 4096},
        'scratch_quota_bytes': 5 * 1024 * 1024, 'manifest_limit_bytes': 65536,
        'sandbox_python': 'python'}), encoding='utf-8')
    environ = {'AGENTOGAMI_CLIENT_ID': 'client', 'AGENTOGAMI_CLIENT_ROOT': str(tmp_path),
        'AGENTOGAMI_ARTIFACTS_DIR': str(tmp_path / 'blobs')}
    if configured:
        environ['AGENTOGAMI_TASK_SANDBOX_CONFIG'] = str(config)
    started = []

    def before_runtime(operation):
        # Exercise real preflight without entering the database or a sandbox.
        operation.close()
        started.append(True)

    monkeypatch.setattr(entry, 'run_host', before_runtime)
    with _client_importable(tmp_path, (name,)):
        assert entry.main(environ) == (0 if configured else 2)
    assert started == ([True] if configured else [])
