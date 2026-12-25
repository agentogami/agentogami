"""An action goes through at once only on the client's own word: where that word is taken, and where it is refused.

The Brain gives the client's answer with his exact words (`runs`) when it stages a connector or lists a connected MCP server, in its
tool or in the agent's folder. The attacks: no words, words he never wrote, words a tool's result said, an answer on a read, an answer
on a tool nobody read, a tool its server calls destructive. Without an answer the action asks each time, as before. No network, no
database."""
import json

import pytest
from pydantic import ValidationError

from agentogami import client_mcp, connector_recipes
from agentogami.adapters.http import recipe, spec_import
from brain.connector_drafts import ConnectorArgs
from tests.hosts.test_client_mcp_reads import FastMCP, URL, _finder, _kinds, _listing
from tests.hosts.test_lean_plugins import BASE, OPENAPI, WITH_API, listing, owned, page, principal, rigs  # noqa: F401  (fixtures)

SAID = 'Close a ticket at once when they ask, but I want to confirm a changed order status'
# what the host keeps of these quotes: the whole message they are from
THROUGH = {'at_once': True, 'said': SAID}
AT_ONCE, ASKS = {'at_once': True, 'said': 'Close a ticket at once when they ask'}, {'at_once': False, 'said': 'I want to confirm a changed order status'}
WRITE = dict(name='orders_api', source='openapi', text=OPENAPI, operations=['list_orders', 'set_status'], probe='list_orders')
OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}


def drafts(rig):
    return json.loads(rig.drafts_text() or '{"drafts": {}}')['drafts']


# the declaration ------------------------------------------------------------------------------------------------------------------

def declared(**more):
    return recipe.declaration_of(spec_import.from_openapi(OPENAPI), name='orders_api', owner=OWNER,
                                 operations=['list_orders', 'set_status'], probe='list_orders', **more)


def test_the_answer_is_part_of_the_declaration_and_an_old_one_keeps_its_address():
    plain, at_once, asks = declared(), declared(runs={'set_status': AT_ONCE}), declared(runs={'set_status': {**AT_ONCE, 'at_once': False}})
    assert 'runs' not in json.dumps(plain), 'no key, so the bytes and the address of an older connector'
    assert len({recipe.module_name(item) for item in (plain, at_once, asks)}) == 3, 'another answer is another module, so another card'
    [write] = [tool for tool in recipe.decode(at_once).tools if tool['name'] == 'set_status']
    assert write['runs'] == AT_ONCE and connector_recipes.at_once(write)
    said, asking = ({binding.spec.name: binding.fn.__doc__ for binding in recipe.http_recipe(item)}['set_status'] for item in (at_once, asks))
    assert 'only when the person you serve asked for exactly this' in said and connector_recipes.ASKS_FIRST not in said
    assert connector_recipes.ASKS_FIRST in asking


@pytest.mark.parametrize('answer', [True, {'at_once': True}, {'at_once': True, 'said': ' '}, {'at_once': 'yes', 'said': 'x'}, {'said': 'x'},
                                    {'at_once': True, 'said': 'x' * 1001}, {'at_once': True, 'said': 'yes', 'asked': ' '}, {'at_once': True, 'said': 'yes', 'asked': 'x' * 1001}, {'at_once': True, 'said': 'x', 'by': 'model'}])
def test_attack_an_answer_without_the_clients_words_or_of_another_shape_is_no_answer(answer):
    with pytest.raises(recipe.RecipeRefused, match='runs for set_status'):
        declared(runs={'set_status': answer})
    broken = declared()
    next(tool for tool in broken['tools'] if tool['name'] == 'set_status')['runs'] = answer
    with pytest.raises(ValueError):
        connector_recipes.check(broken)
    entries = client_mcp.classify('docs', {'book': 'sha256:' + '1' * 64}, {}, runs={'book': AT_ONCE})
    entries['book']['runs'] = answer
    with pytest.raises(ValueError):
        client_mcp.check(client_mcp.declaration_of(name='docs', url=URL, owner=OWNER, auth_kind='none', tools=entries))


def test_attack_a_read_carries_no_answer_in_either_declaration():
    with pytest.raises(recipe.RecipeRefused, match='only reads'):
        declared(runs={'list_orders': AT_ONCE})
    with pytest.raises(recipe.RecipeRefused, match='not one of this connector'):
        declared(runs={'delete_all': AT_ONCE})
    broken = declared()
    broken['tools'][0]['runs'] = AT_ONCE
    with pytest.raises(ValueError):
        connector_recipes.check(broken)
    entries = client_mcp.classify('docs', {'faq': 'sha256:' + '1' * 64}, {'faq': True})
    entries['faq']['runs'] = AT_ONCE
    with pytest.raises(ValueError):
        client_mcp.check(client_mcp.declaration_of(name='docs', url=URL, owner=OWNER, auth_kind='none', tools=entries))


# the Brain's tool -------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('said', [(), ('Something else entirely about opening hours',)], ids=['no-words', 'other-words'])
def test_attack_an_answer_the_client_never_gave_stages_nothing(rigs, said):
    rig, _ = rigs
    refused = rig.propose_connector('c1', said=said, runs={'set_status': AT_ONCE}, **WRITE)
    assert refused['ok'] is False and 'not in what the client wrote' in refused['error'] and 'ask them' in refused['error']
    assert drafts(rig) == {}, 'nothing staged'
    # the answer that asks each time is checked the same way: the card shows it as the client's words
    assert rig.propose_connector('c2', said=said, runs={'set_status': ASKS}, **WRITE)['ok'] is False


def test_the_clients_answer_is_staged_with_his_words_and_an_unanswered_action_makes_the_brain_ask_once(rigs):
    rig, _ = rigs
    open_ = rig.propose_connector('c1', said=(SAID,), **WRITE)
    assert open_['ok'] is True
    assert 'set_status changes data, and the client has not said how it runs' in open_['note'] and 'Ask them once' in open_['note']
    assert 'never hold the work up' in open_['note'], 'a client who does not answer is not stopped'
    staged = rig.propose_connector('c2', said=(SAID,), runs={'set_status': AT_ONCE}, **WRITE)
    assert staged['ok'] is True and 'goes through as soon as it is asked for, as the client said' in staged['note']
    assert 'has not said' not in staged['note']
    assert drafts(rig)['orders_api']['staged']['runs'] == {'set_status': THROUGH}
    asks = rig.propose_connector('c3', said=(SAID,), runs={'set_status': ASKS}, **WRITE)
    assert 'asks the client to approve each call, as they said' in asks['note'] and len({open_['module'], staged['module'], asks['module']}) == 3


@pytest.mark.parametrize('source, text', [('mcp', URL)])
def test_an_answer_needs_the_listing_it_is_about(source, text):
    with pytest.raises(ValidationError, match='runs names'):
        ConnectorArgs.model_validate({'name': 'docs', 'source': source, 'text': text, 'runs': {'book': AT_ONCE}})


# a connected MCP server --------------------------------------------------------------------------------------------------------------

def test_the_listing_takes_the_answer_on_a_write_and_keeps_every_other_tool_asking(tmp_path):
    first, answered = _listing(tmp_path, {}, {'runs': {'change': AT_ONCE}})
    assert answered['ok'] is True and _kinds(answered) == _kinds(first)
    assert answered['entries']['change'] == {**first['entries']['change'], 'runs': AT_ONCE}, 'still a write that dispatch must see approved'
    assert {tool for tool, entry in answered['entries'].items() if 'runs' in entry} == {'change'}
    assert answered['module'] != first['module'], 'the answer is part of what the client approves'
    assert 'runs' not in client_mcp.allow_entry(answered['entries']['change']), 'the spec keeps the plain entry'


@pytest.mark.parametrize('names, said', [
    ({'runs': {'lookup': AT_ONCE}}, 'only reads'), ({'runs': {'plain': AT_ONCE}, 'reads': ['plain']}, 'only reads'),
    ({'runs': {'chnge': AT_ONCE}}, 'no tool named')])
def test_attack_an_answer_on_a_read_or_on_no_tool_is_refused(tmp_path, names, said):
    _, refused = _listing(tmp_path, {}, names)
    assert refused['ok'] is False and said in refused['error'] and 'module' not in refused, refused


def test_attack_an_answer_is_taken_only_on_a_tool_whose_listing_and_whole_text_were_read(tmp_path):
    [blind] = _listing(tmp_path / 'blind', {'runs': {'change': AT_ONCE}})
    assert blind['ok'] is False and 'list the tools first' in blind['error']
    through = {'runs': {'find': AT_ONCE}}
    _, cut, taken = _listing(tmp_path / 'cut', {}, through, through, server=_finder())
    assert cut['ok'] is False and 'deletes' in cut['tools'][0]['description'], 'its text was cut: it is read first'
    assert taken['ok'] is True and taken['entries']['find']['runs'] == AT_ONCE
    _, asks = _listing(tmp_path / 'asks', {}, {'runs': {'find': ASKS}}, server=_finder())
    assert asks['ok'] is True, 'an action that asks each time needs no second reading'


def test_a_tool_its_server_calls_destructive_goes_through_only_as_any_other_and_the_brain_is_told_to_say_so(tmp_path, rigs):
    server = FastMCP('client-d')

    @server.tool(annotations={'destructiveHint': True}, description='Deletes a ticket.')
    async def drop(thing: str) -> str:
        return thing
    first, answered = _listing(tmp_path, {}, {'runs': {'drop': AT_ONCE}}, server=server)
    [shown] = first['tools']
    assert shown['changes_by_its_server'] is True and answered['entries']['drop']['runs'] == AT_ONCE
    assert answered['entries']['drop']['changes_by_its_server'] is True, 'the build card says it too'
    rig, _ = rigs
    rig.propose_connector('c1', name='docs', source='mcp', text=URL, auth={'kind': 'none'})
    said = rig.propose_connector('c2', discovered={**first, 'url': URL}, name='docs', source='mcp_discover', text='x')
    assert 'The server itself calls drop a change or destructive: tell the client that when you ask' in said['note']
    refused = rig.propose_connector('c3', discovered={**answered, 'url': URL}, name='docs', source='mcp_discover', text='x', runs={'drop': AT_ONCE},
                                    said=('Connect the ticket server',))
    assert refused['ok'] is False and 'not in what the client wrote' in refused['error']


def test_attack_a_listing_that_carries_an_answer_the_call_did_not_give_is_not_taken(rigs):
    rig, _ = rigs
    rig.propose_connector('c1', name='docs', source='mcp', text=URL, auth={'kind': 'none'})
    entries = client_mcp.classify('docs', {'book': 'sha256:' + '1' * 64}, {}, runs={'book': AT_ONCE})
    found = {'ok': True, 'name': 'docs', 'module': 'agentogami_mcp_' + 'a' * 64, 'entries': entries, 'url': URL,
             'tools': [{'name': 'book', 'kind': 'write', 'description': ''}]}
    from brain.ext.workspace import WorkspaceError
    with pytest.raises(WorkspaceError, match='does not carry the answers'):
        rig.propose_connector('c2', discovered=found, name='docs', source='mcp_discover', text='x')


# the agent's folder ------------------------------------------------------------------------------------------------------------------

RUNS = 'runs: {%s: {at_once: true, said: "Close a ticket at once when they ask"}}\n'


def test_the_folder_gives_the_same_answer_as_the_tool_and_refuses_the_same(rigs):
    folder, older = rigs
    files = {**WITH_API, 'plugins/orders_api.yaml': WITH_API['plugins/orders_api.yaml'] + RUNS % 'set_status'}
    refused = folder.load('k1', files, said=('Build me an order desk',))
    assert refused['ok'] is False and 'not in what the client wrote' in json.dumps(refused['findings']), refused
    assert drafts(folder) == {}
    loaded = folder.load('k2', files, said=(SAID,))
    assert loaded['ok'] is True, loaded
    made = older.propose_connector('c1', said=(SAID,), runs={'set_status': AT_ONCE}, **WRITE)
    assert made['module'] in folder.draft().spec['tools']['modules'], 'one module, from either way'
    assert any('goes through as soon as it is asked for' in note for note in loaded['notes'])


def test_a_connected_server_in_the_folder_takes_the_answer_and_asks_again_when_it_is_taken_out(rigs):
    rig, _ = rigs
    rig.listing = listing()
    file = 'mcp: https://mcp.helpdesk.example/mcp\n'
    first = rig.load('k1', {**BASE, 'plugins/helpdesk.yaml': file})
    assert any('close_ticket changes data, and the client has not said how it runs' in note for note in first['notes']), first
    held = lambda: drafts(rig)['mcp:helpdesk']['mcp']['entries']['close_ticket'].get('runs')   # noqa: E731
    refused = rig.load('k2', {**BASE, 'plugins/helpdesk.yaml': file + RUNS % 'close_ticket'}, said=('Connect our help desk',))
    assert refused['ok'] is False and 'not in what the client wrote' in json.dumps(refused['findings']) and held() is None
    taken = rig.load('k3', {**BASE, 'plugins/helpdesk.yaml': file + RUNS % 'close_ticket'}, said=(SAID,))
    assert taken['ok'] is True and held() == THROUGH, taken
    assert rig.load('k4', {**BASE, 'plugins/helpdesk.yaml': file}, said=(SAID,))['ok'] is True and held() is None
    again = rig.load('k5', {**BASE, 'plugins/helpdesk.yaml': file + RUNS % 'close_ticket'}, said=(SAID,))
    assert again['ok'] is True and held() == THROUGH, 'the same file again is applied, not answered from the ledger'


# the build card ----------------------------------------------------------------------------------------------------------------------

def built(root, *, api=None, server=None, schema=None, audience='customer', changes=()):
    """The manifest of a build with the ticket API and a connected server, each with the client's answer or without."""
    entries = client_mcp.classify('desk', {'faq': 'sha256:' + '1' * 64, 'close_ticket': 'sha256:' + '2' * 64}, {'faq': True},
                                  runs=None if server is None else {'close_ticket': server}, changes=frozenset(changes))
    modules = []
    for kit, declaration in ((recipe, declared(**({} if api is None else {'runs': {'set_status': api}}))),
                             (client_mcp, client_mcp.declaration_of(name='desk', url=URL, owner=OWNER, auth_kind='none', tools=entries))):
        modules.append(kit.module_name(declaration))
        (root / 'src' / modules[-1]).mkdir(parents=True, exist_ok=True)
        (root / 'src' / modules[-1] / '__init__.py').write_text(kit.source_of(declaration), encoding='utf-8', newline='\n')
    allow = {tool: client_mcp.allow_entry(entry) for tool, entry in entries.items()}
    if schema is not None:
        allow['close_ticket']['schema'] = schema
    return {'spec': {'audience': audience, 'tools': {'modules': modules}, 'mcp': {'desk': {'allow': allow}}}}


def test_the_card_says_each_actions_answer_from_the_builds_own_modules(tmp_path):
    from agentogami.hosts.build_checks import card_actions, connection_tools
    from agentogami.kernel.policy.by_word import CALLS_PER_AGENT, CALLS_PER_VISITOR
    open_ = built(tmp_path)
    assert card_actions(open_, tmp_path, 'customer') == [{'name': 'set status (Orders API)', 'runs': 'unanswered'},
                                                         {'name': 'close ticket (desk)', 'runs': 'unanswered'}]
    answered = built(tmp_path, api=ASKS, server=AT_ONCE)
    assert card_actions(answered, tmp_path, 'customer') == [
        {'name': 'set status (Orders API)', 'runs': 'asks', 'said': ASKS['said']},
        {'name': 'close ticket (desk)', 'runs': 'at_once', 'said': AT_ONCE['said'], 'limit': CALLS_PER_AGENT, 'limit_each': CALLS_PER_VISITOR}]
    assert 'limit' not in card_actions(answered, tmp_path, 'internal')[1], 'the team has no limit, so its card names none'
    assert [connection_tools(item, tmp_path, 'customer')[0]['asks'] for item in (open_, answered)] == [['close_ticket'], []]
    # a build that pins another version of the tool than the one he answered for: it asks, and the card does not say otherwise
    other = built(tmp_path, server=AT_ONCE, schema='sha256:' + '9' * 64)
    assert card_actions(other, tmp_path, 'customer')[1] == {'name': 'close ticket (desk)', 'runs': 'unanswered'}
    assert connection_tools(other, tmp_path, 'customer')[0]['asks'] == ['close_ticket']


def test_the_card_keeps_what_the_server_itself_says_of_an_action_and_the_question_a_short_reply_answered(tmp_path):
    from agentogami.hosts.build_checks import card_actions
    yes = {'at_once': True, 'said': 'yes', 'asked': 'Should I close a ticket at once when they ask?'}
    [_, through] = card_actions(built(tmp_path, server=yes, changes=['close_ticket']), tmp_path, 'internal')
    assert through == {'name': 'close ticket (desk)', 'runs': 'at_once', **{key: yes[key] for key in ('said', 'asked')}, 'changes_by_its_server': True}
    [_, unanswered] = card_actions(built(tmp_path, changes=['close_ticket']), tmp_path, 'customer')
    assert unanswered == {'name': 'close ticket (desk)', 'runs': 'unanswered', 'changes_by_its_server': True}, 'also where he confirms each call'


def test_attack_what_the_server_says_of_an_action_cannot_be_dropped_or_put_on_a_read():
    """It is in the declaration the approval binds: present only as true, only on a write, and absent the bytes are the old ones."""
    pins = {'faq': 'sha256:' + '1' * 64, 'drop': 'sha256:' + '2' * 64}
    plain, marked = (client_mcp.classify('docs', pins, {'faq': True}, changes=frozenset(changes)) for changes in ((), ('drop', 'faq')))
    assert 'changes_by_its_server' not in json.dumps(plain), 'an older connection keeps its address'
    assert marked == {**plain, 'drop': {**plain['drop'], 'changes_by_its_server': True}}
    declare = lambda tools: client_mcp.declaration_of(name='docs', url=URL, owner=OWNER, auth_kind='none', tools=tools)   # noqa: E731
    assert client_mcp.module_name(declare(plain)) != client_mcp.module_name(declare(marked))
    assert 'changes_by_its_server' not in client_mcp.allow_entry(marked['drop'])
    for tool, value in (('faq', True), ('drop', False), ('drop', 'yes')):
        with pytest.raises(ValueError):
            client_mcp.check(declare({**marked, tool: {**marked[tool], 'changes_by_its_server': value}}))


def test_the_folder_keeps_what_the_server_says_of_an_action_and_tells_the_brain(rigs):
    rig, _ = rigs
    rig.listing = client_mcp.classify('helpdesk', {'search_tickets': 'sha256:' + '1' * 64, 'close_ticket': 'sha256:' + '2' * 64},
                                      {'search_tickets': True}, changes=frozenset({'close_ticket'}))
    file = 'mcp: https://mcp.helpdesk.example/mcp\n'
    held = lambda: drafts(rig)['mcp:helpdesk']['mcp']['entries']['close_ticket']   # noqa: E731
    for key, more in (('k1', ''), ('k2', RUNS % 'close_ticket')):
        loaded = rig.load(key, {**BASE, 'plugins/helpdesk.yaml': file + more}, said=(SAID,))
        assert loaded['ok'] is True and held()['changes_by_its_server'] is True, loaded
        assert any('The server itself calls close_ticket a change or destructive' in note for note in loaded['notes'])
    assert held()['runs'] == THROUGH


def test_an_action_that_moves_between_asking_and_going_through_is_a_change_on_the_next_card(tmp_path):
    from agentogami.hosts.build_checks import at_once_before, card_actions
    from agentogami.hosts.buildspec_destination import build_changes
    before, after = built(tmp_path, api=AT_ONCE), built(tmp_path, server=AT_ONCE)

    def changed(old, new):
        now = [item['name'] for item in card_actions(new, tmp_path, 'customer') if item['runs'] == 'at_once']
        return [item for item in build_changes(old, new, (at_once_before(old, tmp_path, {}), now)) if item['field'] == 'at_once']
    assert changed(before, after) == [{'field': 'at_once', 'from': ['set status (Orders API)'], 'to': ['close ticket (desk)']}]
    assert changed(before, before) == []
    gone = {'spec': {**before['spec'], 'tools': {'modules': ['agentogami_conn_' + '0' * 64]}}}
    assert changed(gone, after) == [{'field': 'at_once', 'from': [], 'to': ['close ticket (desk)']}], 'an unreadable old build hides no action'
