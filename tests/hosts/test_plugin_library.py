"""The plugin library p14's `find_plugins` reads.

The library is made at each call from the catalogs the platform already has (the capability catalog compose builds from, the
credential card's database kinds, this workspace's staged connectors and listed MCP servers, the tools whose tests passed here), so
it lists what they hold and follows them when they change. Its listing is short (a name and one line each); a card says what the
plugin does, what the client supplies, whether it reads or writes, the lines that attach it in the agent folder and what try_agent
does with it. The attack: a workspace's library never offers another workspace's tool. No model, no network, no database.
"""
import json

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.hosts import brain_designer_ops as engine
from brain import plugin_library
from brain.connector_drafts import CONNECTOR_PATH
from tests.hosts.test_lean_load_agent import TOOL, TOOL_TESTS, Rig, module_for, agent_folder
from tests.hosts.test_quality_named_risk import owned  # noqa: F401  (fixture)


@pytest.fixture
def rigs(owned):
    products, store, wid, alice = owned
    other = products.create(alice)
    return Rig(products, store, wid, alice), Rig(products, products.owned(alice, other), other, alice)


def connector_drafts(rig, **drafts):
    """The connector drafts as propose_connector's destination writes them (setup: the file's own writer is not under test)."""
    rig.store._proposal_replace(rig.store._proposal_path(rig.wid, CONNECTOR_PATH),
                                json.dumps({'drafts': drafts, 'applied': []}))


ORDERS = {'spec': {'base_url': 'https://api.example.com'}, 'staged': {
    'module': 'agentogami_conn_' + 'a' * 64, 'refs': ['orders-api-key'], 'tools': ['list_orders', 'set_status'],
    'writes': ['set_status'], 'probe': 'list_orders'}}
HELPDESK = {'mcp': {'module': 'agentogami_mcp_' + 'b' * 64, 'modules': ['agentogami_mcp_' + 'b' * 64],
                    'entries': {'search_tickets': {'effect': 'read'}, 'close_ticket': {'effect': 'write'}}}}


def a_tested_tool(rig, name='weekly_figures'):
    """A tool of this workspace whose tests passed: staged by a folder load, then the engine's pass record."""
    rig.load('t1', {'agent.yaml': 'name: Report\n', 'instructions.md': 'Report.\n', f'tools/{name}.py': TOOL.replace(
        'weekly_figures', name), f'tools/{name}_test.py': TOOL_TESTS.replace('weekly_figures', name)})
    from brain.ext.scaffold import approval_hash
    module = module_for(agent_folder.tool_manifest(name, 1, 'Total revenue of a weekly CSV export, to the penny.'),
                        TOOL.replace('weekly_figures', name), approval_hash(rig.store, rig.wid, name, 1))
    rig.passed(name, 1, module)
    return module


def by_kind(entries):
    found = {}
    for entry in entries:
        found.setdefault(entry['kind'], set()).add(entry['name'])
    return found


def test_the_library_lists_what_each_catalog_holds_one_entry_per_thing(rigs):
    rig, _ = rigs
    connector_drafts(rig, orders_api=ORDERS, **{'mcp:helpdesk': HELPDESK})
    module = a_tested_tool(rig)
    entries = rig.destination.plugins(shop=('shop-key', 'shop-secret'))
    kinds = by_kind(entries)
    # every capability of the catalog compose builds from, knowledge and retrieval as one, the self-test's own `quality` never
    assert kinds['module'] == set(CATALOG) - {'quality', 'retrieval'}
    assert kinds['database'] == {'postgresql', 'mysql'}, 'the credential card\'s database kinds'
    assert kinds['connector'] == {'orders_api'} and kinds['mcp'] == {'helpdesk'} and kinds['tool'] == {'weekly_figures'}
    names = [entry['name'] for entry in entries]
    assert len(names) == len(set(names)), names
    for entry in entries:
        assert set(entry) >= {'name', 'kind', 'for', 'effect', 'client_supplies', 'folder', 'try'}, entry
    card = {entry['name']: entry for entry in entries}
    assert 'writes (set_status), each approved' in card['orders_api']['effect']
    assert 'orders-api-key' in card['orders_api']['client_supplies'] and 'kind http' in card['orders_api']['client_supplies']
    assert 'close_ticket' in card['helpdesk']['effect'] and 'search_tickets' not in card['helpdesk']['effect']
    assert 'shop-key' in card['woocommerce']['client_supplies'] and 'shop-secret' in card['woocommerce']['client_supplies']
    assert card['weekly_figures']['for'] == 'Total revenue of a weekly CSV export, to the penny.'
    assert module not in json.dumps(plugin_library.catalog(entries)), 'the listing names, never a module'


def test_the_library_follows_its_catalogs_with_no_copy_kept(rigs, monkeypatch):
    rig, _ = rigs
    before = by_kind(rig.destination.plugins())
    assert 'connector' not in before and 'tool' not in before and 'web' in before['module']
    monkeypatch.setattr(engine, 'CATALOG', {key: value for key, value in CATALOG.items() if key != 'web'})
    connector_drafts(rig, orders_api=ORDERS)
    after = by_kind(rig.destination.plugins())
    assert 'web' not in after['module'] and after['connector'] == {'orders_api'}


def test_every_capability_of_the_catalog_has_its_reads_and_writes_described():
    assert set(CATALOG) - {'quality', 'retrieval'} <= set(plugin_library.CAPABILITY_USE), \
        sorted(set(CATALOG) - set(plugin_library.CAPABILITY_USE))


def test_the_listing_is_a_name_and_one_line_each_and_a_name_returns_its_card(rigs):
    rig, _ = rigs
    entries = rig.destination.plugins()
    listing = plugin_library.find(entries, '')
    assert len(listing['plugins']) == len(entries) and all('\n' not in line and len(line) < 160 for line in listing['plugins'])
    assert 'email (module): ' in '\n'.join(listing['plugins'])
    [card] = plugin_library.find(rig.destination.plugins(card='email'), 'email')['cards']
    assert card['settings'] == {'account': '', 'allowed_recipients': ''}, 'the required settings of its config, read from it'
    assert card['folder'] == ('In work/agent/agent.yaml:\ncapabilities:\n  email: {account: <account>, '
                              'allowed_recipients: <allowed_recipients>}')
    assert 'smtp' in card['client_supplies'] and card['try'].startswith('try_agent runs it')
    [shop] = plugin_library.find(entries, 'woocommerce')['cards']
    assert 'refuses a draft that holds it' in shop['try'] and 'no shop connection' in shop['client_supplies']


def test_words_find_the_matching_cards_and_nothing_found_names_the_library(rigs):
    rig, _ = rigs
    found = plugin_library.find(rig.destination.plugins(), 'database')['cards']
    assert {card['name'] for card in found} == {'postgresql', 'mysql'}
    none = plugin_library.find(rig.destination.plugins(), 'fax machine')
    assert none['cards'] == [] and 'postgresql' in none['note'] and 'a tool you write' in none['note']


def test_attack_a_workspace_library_never_offers_another_workspaces_tool(rigs):
    rig, other = rigs
    a_tested_tool(other, 'fx_rate')
    assert 'fx_rate' in by_kind(other.destination.plugins())['tool']
    assert 'tool' not in by_kind(rig.destination.plugins()), 'the tool tested in the other workspace is not in this one'
    assert plugin_library.find(rig.destination.plugins(), 'fx_rate')['cards'] == []
