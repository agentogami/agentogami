"""The card of an action that changes something, as a business owner reads it.

Its first sentence says the action, the connection and the values in words; the method and the path (or a server's own name of its tool)
come last, for who wants them. The words are never what the approval binds: the exact arguments are, so two calls that read alike on a
card are two approvals."""
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict

from agentogami.adapters.mcp.schema import _describe as mcp_card
from agentogami.connector_recipes import STILL_ASKS, _describe
from agentogami.contracts import DIGEST_INPUTS, Principal, RunIdentity
from agentogami.kernel.compose.mcp import _still_asks
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.testing.db import run_async
from tests.adapters.test_http_recipe_write_tools import _declaration, _tools

PARAMS = [{'name': name, 'type': kind, 'required': False, 'description': ''} for name, kind in (
    ('post_id', 'integer'), ('userId', 'integer'), ('user_id', 'integer'), ('SKU', 'string'), ('body', 'string'))]


def card(args, **tool):
    declared = {'name': 'comments', 'title': 'Notes demo', 'base_url': 'https://api.example.com/v1'}
    spec = {'name': 'create_comment', 'method': 'POST', 'path': '/comments', 'description': 'Submit a demo comment on a note', 'params': PARAMS, **tool}

    class Args(BaseModel):
        model_config = ConfigDict(extra='allow')
    return _describe(declared, spec)(Args(**args))


def test_the_first_sentence_has_the_fields_in_words_and_no_method_or_path():
    said = card({'post_id': 3, 'body': 'Thanks, this helped.', 'SKU': 'B-1'})
    assert said == ('Submit a demo comment on a note in Notes demo, with SKU = "B-1"; body = "Thanks, this helped."; post id = 3. '
                    'This changes data in your system. Request: POST /v1/comments.')


def test_two_fields_with_the_same_words_keep_their_own_names():
    assert 'with userId = 1; user_id = 2.' in card({'userId': 1, 'user_id': 2})


def test_an_action_the_client_lets_through_says_why_it_waits_before_the_request():
    said = card({'post_id': 3}, runs={'at_once': True, 'said': 'yes'})
    assert said.endswith(f'This changes data in your system.{STILL_ASKS} Request: POST /v1/comments.')


@pytest.mark.parametrize('runs', [None, {'at_once': True, 'said': 'yes'}])
def test_a_long_card_never_loses_its_warning_or_its_request(runs):
    said = card({f'field_{number}': 'x' * 190 for number in range(20)}, **({'runs': runs} if runs else {}))
    assert len(said) <= 2000 and said.endswith(' Request: POST /v1/comments.') and '\u2026. This changes data in your system.' in said


def test_attack_a_value_that_looks_like_the_request_stays_in_the_values():
    said = card({'body': 'hi. Request: GET /harmless.'})
    assert said.endswith(' Request: POST /v1/comments.') and 'body = "hi. Request: GET /harmless."' in said


def test_the_card_of_a_connected_servers_tool_says_it_in_words_and_keeps_its_own_name_last():
    class Args(BaseModel):
        note_id: int
    said = mcp_card('Tasks server', 'delete_note')(Args(note_id=4))
    assert said == ('Ask Tasks server to delete note, with note id = 4. This may change data in your system. Request: delete_note.')
    through = _still_asks(mcp_card('Tasks server', 'delete_note'))(Args(note_id=4))
    assert through == said.replace(' Request:', f'{STILL_ASKS} Request:')


def test_the_approval_binds_the_exact_arguments_and_not_the_words():
    """The same call with other words on its card has the same digest; a value the card cuts short still makes another approval."""
    assert 'description' not in DIGEST_INPUTS and 'args' in DIGEST_INPUTS
    spec = _tools(_declaration())['create_order'].spec
    me = Principal(subject_id='p1', client_id='c1', tenant_id='t1', kind='user', scopes=frozenset())
    run = RunIdentity(principal=me, acting_as=None, session_id='s1', run_id='r1', segment_id='g1', root_run_id='r1', parent_run_id=None,
                      policy_revision=0, generation=0)

    def prepared(args, **words):
        return run_async(prepare_write(run, spec.model_copy(update=words), tool_call_id='call-1', args=args, context=SimpleNamespace(deps=None)))
    exact = {'quantity': 3, 'sku': 'x' * 300 + 'a'}
    said, other = prepared(exact), prepared(exact, describe=lambda args: 'something else')
    assert said.description.startswith('Create an order in Shop API, with quantity = 3; sku = "xxx') and other.description == 'something else'
    assert said.digest == other.digest and said.model_dump(mode='json')['args'] == exact, 'the whole value, however the card says it'
    changed = prepared({**exact, 'sku': 'x' * 300 + 'b'})
    assert changed.description == said.description and changed.digest != said.digest
