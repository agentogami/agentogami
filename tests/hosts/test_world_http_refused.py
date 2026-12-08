"""04.97 / Q4: there is no HTTP test mode yet, so a world or tool request for HTTP is refused fail-closed.

The world accepts only Woo, retrieval and kept-query tools, and a connector recipe's READ tools, which the host
binds to the client's own API with the stored key (tests/hosts/test_http_recipe_selftest.py), and the web capability's
public page reads and searches, which run as in the delivered agent (tests/hosts/test_web_agent_selftest.py). Anything else (an
HTTP capability, another tool module, an unbound HTTP tool, a recorded HTTP response) is refused before any resource exists.
No live HTTP fallback is ever made.
"""
from types import SimpleNamespace

import pytest

from agentogami.adapters.test_world.replay import RecordedReads
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.contracts import (ApprovalNever, EffectClass, SpecRef, SpecRejected, ToolBinding,
    ToolOutcome, ToolSpec)
from agentogami.hosts.client import load_client
from agentogami.hosts.test_world import TestWorldHost
from agentogami.kernel.compose.load import spec_hash
from pydantic import BaseModel, ConfigDict
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml


def _spec(tmp_path):
    root = credential_root(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': []}))
    return load_client(root, 'dev').spec


def _world(spec):
    scope = QualityScope(client_id='client-http', tenant_id='t1', workspace_id='w1', subject_id='u1')
    ref = SpecRef(client_id=scope.client_id, name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    async def authorize(connection, selected):
        raise AssertionError('a refused target must not reach the database')
    return TestWorldHost(QualityHostStore(None, authorize=authorize), scope=scope, target_ref=ref)


def test_the_plain_target_is_accepted_so_the_refusals_below_are_about_http(tmp_path):
    spec = _spec(tmp_path)
    _world(spec).validate_client(SimpleNamespace(spec=spec))


def test_a_target_with_the_web_capability_is_accepted(tmp_path):
    """The web tools only read the public web, so a web agent's self-test runs them as delivered."""
    spec = _spec(tmp_path)
    changed = spec.model_copy(update={'capabilities': {**spec.capabilities, 'web': {}}})
    _world(changed).validate_client(SimpleNamespace(spec=changed, root=tmp_path))


@pytest.mark.parametrize('change', [
    {'capabilities': {'http': {}}},
    {'tools': {'modules': ['agentogami_http_get']}},
    {'mcp': {'servers': ['https://tool.example']}},
])
def test_a_target_with_an_http_capability_or_tool_module_is_refused(tmp_path, change):
    spec = _spec(tmp_path)
    changed = spec.model_copy(update={key: value if key != 'tools' else spec.tools.model_copy(update=value)
                                      for key, value in change.items()})
    with pytest.raises(SpecRejected, match='unsupported test world target or adapter'):
        _world(changed).validate_client(SimpleNamespace(spec=changed, root=tmp_path))   # item C reads connected MCP modules at the root


def test_an_unbound_http_tool_is_refused_at_bind(tmp_path):
    class Args(BaseModel):
        model_config = ConfigDict(strict=True, extra='forbid')
        url: str
    async def http_get(args, context):
        raise AssertionError('a live HTTP call')
    spec = _spec(tmp_path)
    world = _world(spec)
    tool = ToolBinding(spec=ToolSpec(name='http_get', version='1', input_model=Args, effect=EffectClass.READ,
        approval=ApprovalNever(), scopes=frozenset(), untrusted=True), fn=http_get)
    with pytest.raises(SpecRejected, match='unsupported test world tool adapter'):
        world.bind(world.target_ref, {}, (tool,))


def test_a_recorded_http_response_is_not_a_world_recording():
    record = {'tool': 'http_get', 'version': '1', 'arguments': {'url': 'https://shop.example/x'},
        'customer_id': None, 'response': ToolOutcome.success(model_result={'body': 'x'}).model_dump(mode='json')}
    with pytest.raises(ValueError, match='invalid_world_recording'):
        RecordedReads([record], {})
