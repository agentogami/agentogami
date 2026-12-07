"""D153 private declarations: immutable SQL identity and exact endpoint partition."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
from agentogami.adapters.sql.tools import named_read
from agentogami.contracts import EffectClass, SecretRef
from agentogami.hosts.sql_tools import SqlTools
from agentogami.testing.db import run_async
import base64
import json
from agentogami.adapters.sql import safe_result, SqlRefused, SqlResult
from agentogami.contracts import Secret


def declaration():
    return (SqlBinding('c','t','u',SecretRef(secret='db'),'0',SqlDestination('db.test',5432,'db','data')),
        NamedQuery('orders','SELECT tenant_id,total FROM orders WHERE label=%(label)s',{'label':str},True,'tenant_id',100,1000))


def test_sql_tool_declaration_exposes_only_reviewed_typed_parameters_and_version():
    binding, query = declaration()
    read = named_read(binding, query, None)
    assert read.spec.effect is EffectClass.READ and read.spec.untrusted
    assert set(read.spec.input_model.model_fields) == {'label'}
    assert read.spec.input_model.model_config['extra'] == 'forbid'
    assert named_read(binding, query, None).spec.version == read.spec.version
    for changed in (replace(query, sql=query.sql+' ORDER BY total'), replace(query,row_cap=2),
            replace(query,timeout_ms=500)):
        assert named_read(binding, changed, None).spec.version != read.spec.version
    assert named_read(replace(binding, credential_version='1'),query,None).spec.version != read.spec.version
    assert named_read(replace(binding,destination=replace(binding.destination,port=5433)),query,None).spec.version != read.spec.version


def test_sql_tool_registry_never_promotes_unreviewed_or_shadowed_queries():
    binding, query = declaration()
    with pytest.raises(ValueError):
        SqlTools(credentials=None,declarations=((binding,query),(binding,query)))
    with pytest.raises(ValueError):
        SqlTools(credentials=None,declarations=((binding,'SELECT 1'),))


def test_sql_tool_endpoint_partition_keeps_other_ports_and_never_falls_back_without_refs():
    binding, query = declaration()
    source = SqlTools(credentials=None,declarations=((binding,query),))
    bound = source.bind(SimpleNamespace(),fence=None)
    scope = SimpleNamespace(credential_refs=[])
    hosts = ['db.test:5432','db.test:443','other.test:5432']
    assert run_async(bound.sandbox_hosts(None,None,scope,hosts)) == ['db.test:443','other.test:5432']
    with pytest.raises(ValueError):
        SqlDestination('db.test:5432',5432,'db','data')


@pytest.mark.parametrize('encoder,padding', [(base64.b64encode,True),(base64.b64encode,False),
    (base64.urlsafe_b64encode,True),(base64.urlsafe_b64encode,False)])
def test_sql_tool_results_refuse_short_base64_secret_fingerprints(encoder, padding):
    password = 'small? \u00ff'
    credential = Secret(json.dumps({'user':'bridge-user','password':password}))
    encoded = encoder(password.encode()).decode()
    if not padding:
        encoded = encoded.rstrip('=')
    assert len(encoded) < 40
    with pytest.raises(SqlRefused, match='result_credential_refused'):
        safe_result(SqlResult(True,rows=({'value':encoded},),columns=('value',)),credential)


@pytest.mark.parametrize('host,alias,other', [
    ('db.test', 'DB.TEST.:5432', 'db.test.:443'),
    ('2001:db8::1', '[2001:0db8:0:0:0:0:0:1]:5432', '[2001:db8::1]:443'),
])
def test_sql_tool_partition_excludes_broker_equivalent_named_endpoints(host, alias, other):
    binding, query = declaration()
    binding = replace(binding, destination=replace(binding.destination, host=host))
    bound = SqlTools(credentials=None, declarations=((binding, query),)).bind(SimpleNamespace(), fence=None)
    assert run_async(bound.sandbox_hosts(None, None, SimpleNamespace(credential_refs=[]),
        [alias, other, 'other.test:5432'])) == [other, 'other.test:5432']


def test_sql_tool_ssh_version_and_partition_bind_exact_companion_and_bastion():
    from agentogami.adapters.sql import SqlSshRoute
    key = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + b'x' * 32).decode()
    binding, query = declaration()
    route = SqlSshRoute(SecretRef(secret='ssh'), '0', 'bastion.test', 22, key, '10.1.2.3')
    binding = replace(binding, ssh=route)
    version = named_read(binding, query, None).spec.version
    assert named_read(replace(binding, ssh=replace(route, credential_version='1')), query, None).spec.version != version
    assert named_read(replace(binding, ssh=replace(route, credential=SecretRef(secret='other'))), query, None).spec.version != version
    bound = SqlTools(credentials=None, declarations=((binding, query),)).bind(SimpleNamespace(), fence=None)
    assert run_async(bound.sandbox_hosts(None, None, SimpleNamespace(credential_refs=[]),
        ['db.test.:5432', 'BASTION.TEST.:22', 'bastion.test:443'])) == ['bastion.test:443']
