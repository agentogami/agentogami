"""04.88(5): exact, inert fixed-query candidates for the existing build approval."""
from dataclasses import replace

import pytest

from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
from agentogami.adapters.sql.tools import query_version
from agentogami.contracts import SecretRef
from agentogami.hosts import buildspec_candidate
from agentogami.hosts.product import ProductServices
from agentogami.contracts import Principal, PrincipalKind


def fixed_query():
    return (
        SqlBinding('client', 'tenant', 'owner', SecretRef(secret='orders_db'), '3',
                   SqlDestination('db.test', 5432, 'orders', 'public')),
        NamedQuery('orders', 'SELECT tenant_id,total FROM orders WHERE label=%(label)s',
                   {'label': str}, True, 'tenant_id', 100, 1000),
    )


def test_kept_query_draft_is_inert_exact_data_with_parameter_only_identity():
    binding, query = fixed_query()
    candidate = buildspec_candidate.kept_query_candidate(binding, query)
    assert candidate['version'] == query_version(binding, query)
    assert candidate['declaration'] == {
        'binding': {
            'client_id': 'client', 'tenant_id': 'tenant', 'subject_id': 'owner',
            'credential': 'orders_db', 'credential_version': '3',
            'destination': {'host': 'db.test', 'port': 5432, 'database': 'orders',
                            'schema': 'public', 'driver': 'postgresql'}, 'ssh': None,
        },
        'query': {'name': 'orders', 'sql': query.sql, 'parameters': {'label': 'str'},
                  'tenant_scoped': True, 'tenant_column': 'tenant_id',
                  'row_cap': 100, 'timeout_ms': 1000},
    }
    assert set(candidate) == {'name', 'version', 'declaration'}
    assert candidate['name'] == 'orders'
    assert all(not callable(value) for value in candidate.values())
    assert query.parameters == {'label': str}


@pytest.mark.parametrize('change', ['sql', 'type', 'predicate', 'cap', 'timeout', 'destination', 'revision'])
def test_kept_query_candidate_identity_changes_for_every_approved_input(change):
    binding, query = fixed_query()
    first = buildspec_candidate.kept_query_candidate(binding, query)
    if change == 'sql':
        query = replace(query, sql=query.sql + ' ORDER BY total')
    elif change == 'type':
        query = replace(query, parameters={'label': int})
    elif change == 'predicate':
        query = replace(query, tenant_column='account_id')
    elif change == 'cap':
        query = replace(query, row_cap=5)
    elif change == 'timeout':
        query = replace(query, timeout_ms=500)
    elif change == 'destination':
        binding = replace(binding, destination=replace(binding.destination, port=5433))
    else:
        binding = replace(binding, credential_version='4')
    second = buildspec_candidate.kept_query_candidate(binding, query)
    assert second['version'] != first['version']
    assert second['declaration'] != first['declaration']


def test_kept_query_staging_is_immutable_owned_and_does_not_activate(tmp_path):
    from brain.ext.workspace import WorkspaceError
    binding, query = fixed_query()
    actor = Principal(client_id='client', tenant_id='tenant', subject_id='owner',
                      kind=PrincipalKind.USER, scopes=frozenset({'workspace.build'}))
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(actor)
    store = products.owned(actor, wid)
    root = tmp_path / 'client'
    root.mkdir()
    before = store.status(wid)
    staged = buildspec_candidate.stage_kept_query(products, actor, wid, root, binding, query, version=1)
    assert store.status(wid) == before
    assert staged['module'] == 'agentogami_kept_' + query_version(binding, query)
    source = root / 'src' / staged['module'] / '__init__.py'
    assert source.read_text(encoding='utf-8') == staged['source']
    assert buildspec_candidate.stage_kept_query(products, actor, wid, root, binding, query, version=1) == staged
    with pytest.raises(WorkspaceError, match='immutable'):
        buildspec_candidate.stage_kept_query(products, actor, wid, root,
            binding, replace(query, row_cap=1), version=1)
    with pytest.raises(WorkspaceError, match='owner'):
        buildspec_candidate.stage_kept_query(products, actor, wid, root,
            replace(binding, subject_id='someone-else'), query, version=2)
    assert store.status(wid) == before


def test_kept_query_capture_selects_exact_revision_and_refuses_changed_source(tmp_path):
    from brain.ext.workspace import WorkspaceError
    binding, query = fixed_query()
    actor = Principal(client_id='client', tenant_id='tenant', subject_id='owner',
                      kind=PrincipalKind.USER, scopes=frozenset({'workspace.build'}))
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(actor)
    store = products.owned(actor, wid)
    root = tmp_path / 'client'
    root.mkdir()
    first = buildspec_candidate.stage_kept_query(products, actor, wid, root, binding, query, version=1)
    second = buildspec_candidate.stage_kept_query(products, actor, wid, root,
        binding, replace(query, row_cap=5), version=2)
    proposal = {'registered_tools': [{'name': 'orders', 'version': 1}]}
    assert buildspec_candidate.capture_kept_queries(store, wid, root, proposal) == (first,)
    assert buildspec_candidate.capture_kept_queries(store, wid, root,
        {'registered_tools': [{'name': 'orders', 'version': 2}]}) == (second,)
    assert buildspec_candidate.capture_kept_queries(store, wid, root, {}) == ()
    path = root / 'src' / first['module'] / '__init__.py'
    path.write_text(first['source'] + 'raise RuntimeError("unreviewed")\n', encoding='utf-8')
    with pytest.raises(WorkspaceError, match='source'):
        buildspec_candidate.capture_kept_queries(store, wid, root, proposal)


def test_kept_query_generated_module_reloads_exact_read_and_stays_inert_without_host(tmp_path, monkeypatch):
    from agentogami.contracts import EffectClass, OutcomeKind
    from agentogami.kernel.compose.tools import gather_bindings
    from agentogami.testing.db import run_async
    binding, query = fixed_query()
    actor = Principal(client_id='client', tenant_id='tenant', subject_id='owner',
                      kind=PrincipalKind.USER, scopes=frozenset({'workspace.build'}))
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(actor)
    root = tmp_path / 'client'
    root.mkdir()
    record = buildspec_candidate.stage_kept_query(products, actor, wid, root, binding, query, version=1)
    monkeypatch.syspath_prepend(str(root / 'src'))
    tools, problems = gather_bindings((record['module'],), _client_root=root)
    assert problems == [], problems
    [tool] = tools
    assert tool.spec.version == record['version']
    assert tool.spec.effect is EffectClass.READ
    assert set(tool.spec.input_model.model_fields) == {'label'}
    assert tool.spec.input_model.model_config['extra'] == 'forbid'
    assert run_async(tool.fn(None, None)).kind is OutcomeKind.NO_EFFECT_FAILURE


def test_kept_query_generated_source_passes_real_client_boundary_scan(tmp_path):
    from agentogami.hosts.kept_queries import query_source
    from agentogami.kernel.compose.scan import scan_client
    binding, query = fixed_query()
    (tmp_path / 'query.py').write_text(query_source(buildspec_candidate.kept_query_candidate(binding, query)),
                                     encoding='utf-8')
    assert scan_client(tmp_path).ok


@pytest.mark.parametrize('lost', ['package', 'init'])
def test_a_kept_query_source_gone_after_a_client_rebuild_is_a_clear_refusal_not_an_os_error(tmp_path, lost):
    """P114: a stack rebuild regenerates the client root (the old one moved aside), so an
    older workspace's kept-query package /client/src/agentogami_kept_* is gone. Every read of that build's proof (the Quality
    tab's GET /quality, export, history) then raised a raw FileNotFoundError: a 500 with a traceback per poll. It is the
    build-proof refusal (WorkspaceError, which the Quality route answers as 409 "unavailable"), for verify_kept_sources and
    for capture_kept_queries alike."""
    import shutil
    from brain.ext.workspace import WorkspaceError
    from agentogami.hosts.kept_queries import verify_kept_sources
    binding, query = fixed_query()
    actor = Principal(client_id='client', tenant_id='tenant', subject_id='owner',
                      kind=PrincipalKind.USER, scopes=frozenset({'workspace.build'}))
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(actor)
    store = products.owned(actor, wid)
    root = tmp_path / 'client'
    root.mkdir()
    record = buildspec_candidate.stage_kept_query(products, actor, wid, root, binding, query, version=1)
    package = root / 'src' / record['module']
    if lost == 'package':
        shutil.rmtree(package)
    else:
        (package / '__init__.py').unlink()
    with pytest.raises(WorkspaceError, match='kept query source is missing'):
        verify_kept_sources((record,), (record['module'],), client_root=root)
    with pytest.raises(WorkspaceError, match='kept query source is missing'):
        buildspec_candidate.capture_kept_queries(store, wid, root, {'registered_tools': [{'name': 'orders', 'version': 1}]})
