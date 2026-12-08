"""Bug-class sweep 1, P66: a credential or connection is of a kind the platform really has, and a call that names another kind is
refused up front with the call that does connect it, not accepted and left to fail later.

G6 run 1: the brain opened one generic http key for a WooCommerce shop (a card that could never be tested), and the typed
designer operation `add_connection` wrote a database or a shop into the spec's MCP servers, where only the deploy file can bind
one. Round 11D fixed the credential card; the sweep closes the two doors that were left."""
import json

import pytest
from fastapi.exceptions import RequestValidationError
from starlette.requests import Request

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts import product_routes
from agentogami.testing.db import run_async
from brain import designer_ops as ops

BOUND = ('files', 'wiki')


def _base():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec)


def _connect(name, defaults):
    request = ops.OpsRequest.model_validate({'ops': [{'op': 'add_connection', 'name': name,
        'allow': {'search': {'effect': 'read', 'scopes': ['files.read'], 'schema': 'sha256:' + 'a' * 64}}, 'evidence': {'kind': 'client_words', 'text': 'we have a database'}}]})
    return engine.apply_ops(_base(), request, defaults=defaults)


def test_add_connection_only_names_an_mcp_server_the_deployment_is_bound_to():
    defaults = ops.Defaults(mcp_servers=BOUND)
    assert 'wiki' in _connect('wiki', defaults).spec.mcp
    for name in ('postgresql', 'orders_db', 'woocommerce', 'demo_shop'):
        with pytest.raises(ops.OpsRefused) as refused:
            _connect(name, defaults)
        [finding] = refused.value.findings
        assert finding['rule'] == 'operation' and finding['kind'] == 'add_connection'
        text = finding['message']
        # the refusal is whole (the brain acts on its last sentence) and names the call for each thing it may have meant
        # W7a (B1-02): any other web API is a connector now, so the last sentence is the connector's two calls
        assert text.endswith('then switch its module on with set_tool.')
        for call in ('record_connection_need', 'propose_named_query', 'add_capability', 'woocommerce', 'files, wiki',
                     'propose_connector'):
            assert call in text


def test_add_connection_is_unchanged_when_the_host_names_no_bound_servers():
    # None = the host did not say (fixtures, older hosts): compose.validate stays the only check
    assert 'anything' in _connect('anything', ops.Defaults()).spec.mcp
    with pytest.raises(ops.OpsRefused) as refused:
        _connect('anything', ops.Defaults(mcp_servers=()))
    assert 'bound: none' in refused.value.findings[0]['message']


def _read(model_name, data):
    async def receive():
        return {'type': 'http.request', 'body': json.dumps(data).encode()}
    request = Request({'type': 'http', 'headers': [(b'content-type', b'application/json')]}, receive)
    return run_async(product_routes.read_body(request, getattr(product_routes, model_name)))


def test_a_credential_kind_is_one_of_the_vaults_kinds_and_the_misspelt_one_is_a_422_that_does_not_echo_it():
    from brain.ext.vault import _KINDS
    from typing import get_args
    assert set(get_args(product_routes.SecretKind)) == set(_KINDS), 'the route schema and the vault must list the same kinds'
    for kind in _KINDS:
        assert _read('SecretBody', {'name': 'sample', 'value': 'v', 'kind': kind}).kind == kind
    for bad in ('submitted-kind-marker', 'API_KEY', 'http', '', 'woocommerce'):
        with pytest.raises(RequestValidationError) as refused:
            _read('SecretBody', {'name': 'sample', 'value': 'v', 'kind': bad})
        [detail] = refused.value.errors()
        assert list(detail['loc']) == ['body', 'kind'] and detail['msg'] == 'Input should match a declared choice'
        assert 'submitted-kind-marker' not in json.dumps(refused.value.errors(), default=str)
