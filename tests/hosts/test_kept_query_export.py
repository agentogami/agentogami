"""04.88(5): only approved canonical fixed query source crosses export."""
import io
import json
import os
import subprocess
import sys
import zipfile

import pytest

from test_client_export_guards import export_inputs
from test_kept_query_candidates import fixed_query
from agentogami.contracts import AgentSpec, EffectClass, Principal, PrincipalKind, SpecRef
from agentogami.hosts.buildspec_candidate import stage_kept_query
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ExportRefused, render_project
from agentogami.hosts.product import ProductServices
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.compose.tools import gather_bindings


def _stage(tmp_path):
    folder = tmp_path / 'staging'
    folder.mkdir(exist_ok=True)
    return folder


def test_kept_query_export_contains_exact_canonical_package_and_reloads_read(export_inputs, tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp('ke')
    spec, deploy = export_inputs
    binding, query = fixed_query()
    actor = Principal(client_id='client', tenant_id='tenant', subject_id='owner',
                      kind=PrincipalKind.USER, scopes=frozenset({'workspace.build'}))
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(actor)
    root = tmp_path / 'client'
    root.mkdir()
    record = stage_kept_query(products, actor, wid, root, binding, query, version=1)
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': [record['module']]}})
    ref = SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    data = render_project(spec, deploy, (), client='kept-export', audience='customer',
        channels=('authenticated_api',), spec_ref=ref, staging=_stage(tmp_path), kept_queries=(record,))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.read('src/' + record['module'] + '/__init__.py').decode() == record['source']
        assert json.loads(archive.read('export-report.json'))['structural_ok'] is True
        # 05.44: the query's own database login is a required reference too, listed by name and never by value.
        assert b'AGENTOGAMI_SECRET_ORDERS_DB=\n' in archive.read('.env.example')
        assert json.loads(archive.read('export-report.json'))['inventory']['credential_refs'].count('orders_db') == 1
        assert not any('workspaces/' in name or 'script' in name for name in archive.namelist())
        archive.extractall(tmp_path / 'unpacked')
    loaded = load_client(tmp_path / 'unpacked', 'dev')
    assert loaded.spec == spec
    monkeypatch.syspath_prepend(str(tmp_path / 'unpacked' / 'src'))
    bindings, problems = gather_bindings(loaded.spec.tools.modules, _client_root=tmp_path / 'unpacked')
    assert not problems
    [read] = bindings
    assert read.spec.effect is EffectClass.READ
    assert read.spec.version == record['version']
    assert set(read.spec.input_model.model_fields) == {'label'}
    built = subprocess.run([sys.executable, '-m', 'pip', 'wheel', '.', '--no-deps', '--no-build-isolation',
        '--no-index', '--quiet', '-w', str(tmp_path / 'dist')], cwd=tmp_path / 'unpacked',
        capture_output=True, text=True, timeout=120,
        env={**os.environ, 'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'PIP_NO_INPUT': '1'})
    assert built.returncode == 0, built.stdout + built.stderr
    [wheel] = (tmp_path / 'dist').glob('*.whl')
    with zipfile.ZipFile(wheel) as packaged:
        assert packaged.read(record['module'] + '/__init__.py').decode() == record['source']


@pytest.mark.parametrize('change', ['source', 'module', 'declaration'])
def test_kept_query_export_refuses_unapproved_source_or_identity(export_inputs, tmp_path, change):
    from agentogami.hosts.kept_queries import query_source
    from agentogami.hosts.buildspec_candidate import kept_query_candidate
    spec, deploy = export_inputs
    binding, query = fixed_query()
    candidate = kept_query_candidate(binding, query)
    record = {**candidate, 'registered_version': 1, 'module': 'agentogami_kept_' + candidate['version'],
              'source': query_source(candidate)}
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': [record['module']]}})
    if change == 'source':
        record['source'] += 'print("unapproved code")\n'
    elif change == 'module':
        record['module'] = 'arbitrary_domain_module'
    else:
        record['declaration']['query']['row_cap'] = 5
    with pytest.raises(ExportRefused):
        render_project(spec, deploy, (), client='kept-export', audience='customer',
            channels=('authenticated_api',), spec_ref=SpecRef(client_id='client', name=spec.name,
                version=spec.version, spec_hash=spec_hash(spec)), staging=_stage(tmp_path), kept_queries=(record,))


def _kept_export(export_inputs, tmp_path, sql):
    from dataclasses import replace
    from agentogami.adapters.sql import NamedQuery
    spec, deploy = export_inputs
    binding, query = fixed_query()
    query = NamedQuery(query.name, sql, query.parameters, query.tenant_scoped, query.tenant_column,
                       query.row_cap, query.timeout_ms)
    actor = Principal(client_id='client', tenant_id='tenant', subject_id='owner',
                      kind=PrincipalKind.USER, scopes=frozenset({'workspace.build'}))
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(actor)
    root = tmp_path / 'client'
    root.mkdir()
    record = stage_kept_query(products, actor, wid, root, binding, query, version=1)
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': [record['module']]}})
    folder = tmp_path / 'staging'
    folder.mkdir()
    return record, render_project(spec, deploy, (), client='kept-export', audience='customer',
        channels=('authenticated_api',), staging=folder, kept_queries=(record,),
        spec_ref=SpecRef(client_id='client', name=spec.name, version=spec.version, spec_hash=spec_hash(spec)))


def test_kept_query_sql_with_a_secret_shaped_literal_refuses_naming_the_module_not_the_content(export_inputs, tmp_path):
    literal = 'sk-' + 'abcdefghijklmnopqrstuvwxyz0123456789'
    with pytest.raises(ExportRefused, match='agentogami_kept_.*secret-shaped literal') as refused:
        _kept_export(export_inputs, tmp_path, f"SELECT tenant_id,total FROM orders WHERE label=%(label)s AND k='{literal}'")
    assert literal not in str(refused.value)


def test_kept_query_export_lists_the_identity_each_query_was_approved_under(export_inputs, tmp_path):
    record, data = _kept_export(export_inputs, tmp_path, fixed_query()[1].sql)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert json.loads(archive.read('export-report.json'))['inventory']['queries'] == [{
            'module': record['module'], 'name': 'orders', 'client_id': 'client', 'tenant_id': 'tenant', 'subject_id': 'owner'}]
