"""Item C2: the brain connects a client's MCP server with a key in a header or a sign-in, and is told, in plain words,
that the client signs in on a card and never in the chat. Unit level: a stub store, the real draft destination."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from brain.connector_drafts import BrainConnectorDestination, ConnectorArgs


class Store:
    def __init__(self):
        self.files = {}
        self.events = []

    def _proposal_path(self, wid, rel):
        from pathlib import Path
        return Path('/nonexistent-c2') / wid / rel

    def _proposal_replace(self, path, content):
        self.files[str(path)] = content

    def _emit(self, *a, **k):
        pass

    def record_event(self, *a, **k):
        self.events.append(a)


def _destination(calls):
    def stager(bound, name, url, **kw):
        calls.append((name, url, kw))
        kind = kw.get('auth_kind', 'bearer')
        return {'module': 'agentogami_mcp_' + 'a' * 64, 'name': name, 'ref': f'mcp_{name}_' + ('oauth' if kind == 'oauth' else 'key'),
                'host': 'mcp.example', 'url': url, 'auth': kind, 'header': kw.get('header')}
    bound = SimpleNamespace(store=Store(), workspace_id='ws_1')
    destination = BrainConnectorDestination(bound, mcp_stager=stager)
    return destination


def _run(destination, **args):
    parsed = ConnectorArgs.model_validate({'name': 'crm', 'source': 'mcp', 'text': 'https://mcp.example/mcp', **args})
    document = {'drafts': {}, 'applied': []}
    return destination._mcp(parsed, document, 'k1', 'r1', None)


def test_a_header_key_and_a_sign_in_reach_the_stager_as_what_they_are():
    calls = []
    destination = _destination(calls)
    _run(destination, auth={'kind': 'header', 'header': 'X-Api-Key'})
    _run(destination, auth={'kind': 'oauth_sign_in', 'scope': 'read write'})
    _run(destination)
    assert [kw for _, _, kw in calls] == [{'auth_kind': 'header', 'header': 'X-Api-Key', 'scope': None},
                                           {'auth_kind': 'oauth', 'header': None, 'scope': 'read write'},
                                           {'auth_kind': 'bearer', 'header': None, 'scope': None}]


def test_the_note_for_a_sign_in_sends_the_client_to_the_sign_in_button_and_never_asks_for_a_key_in_the_chat():
    result = json.loads(_run(_destination([]), auth={'kind': 'oauth_sign_in'}).model_result)
    note = result['note']
    assert result['ref'] == 'mcp_crm_oauth' and 'Sign in' in note and 'never' in note
    assert 'test_connection' not in note and 'API key' not in note       # a sign-in has no key to enter or to test
    keyed = json.loads(_run(_destination([])).model_result)['note']
    assert 'API key' in keyed and 'test_connection' in keyed             # unchanged for a bearer key
    header = json.loads(_run(_destination([]), auth={'kind': 'header', 'header': 'X-Api-Key'}).model_result)['note']
    assert 'X-Api-Key' in header and 'test_connection' in header


@pytest.mark.parametrize('auth', [{'kind': 'basic'}, {'kind': 'query', 'parameter': 'k'}, {'kind': 'none', 'header': 'X-Api-Key'}, {'kind': 'header'},
                                  {'kind': 'oauth_sign_in', 'header': 'X-Api-Key'}, {'kind': 'bearer', 'scope': 'read'}])
def test_an_mcp_server_takes_no_other_kind_of_key_and_each_kind_only_its_own_fields(auth):
    destination = _destination([])
    outcome = _run(destination, auth=auth)
    assert 'error' in json.loads(outcome.model_result) and json.loads(outcome.model_result)['ok'] is False


def test_a_sign_in_is_for_an_mcp_server_only():
    with pytest.raises(ValidationError):
        ConnectorArgs.model_validate({'name': 'shop', 'source': 'openapi', 'text': '{}', 'auth': {'kind': 'oauth_sign_in'}})
