"""The agent folder carries the plugins the library offers, through the SAME operations and validations the older tools use.

A plugin file (`work/agent/plugins/<name>.yaml`) is staged by propose_connector's own destination (its argument model, the
importer, the host's stager, its limits and ledger) and switched on by the same set_tool a propose_agent_ops batch sends; a name
under `plugins:` in agent.yaml is looked up in this workspace's own library. Each round trip compares the draft with what the older
tools make on another workspace. The attacks: a plugin the library does not hold is refused by name, another workspace's tool is
never attached, a key written into the folder never reaches a reply or the drafts, and a draft with a write plugin is refused by a
try before anything is sent. No model, no network, no database.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from agentogami.adapters.http import spec_import
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.custom_tools import module_for
from agentogami.hosts.http_recipes import stage
from agentogami.hosts.client_mcp import stage as stage_mcp
from agentogami.hosts.pure_tools import impurity
from brain import agent_folder, load_agent_tool
from brain import designer_ops as ops
from brain.build_destination import BrainBuildDestination
from brain.client_words import Said
from brain.connector_drafts import CONNECTOR_PATH
from brain.designer_destination import BrainDesignerDestination
from tests.hosts.test_lean_load_agent import GOAL, KNOWLEDGE, MODEL, TOOL, TOOL_TESTS, page, same_spec
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

OPENAPI = json.dumps({
    'openapi': '3.0.3', 'info': {'title': 'Orders API'}, 'servers': [{'url': 'https://api.example.com/v1'}],
    'components': {'securitySchemes': {'key': {'type': 'apiKey', 'in': 'header', 'name': 'X-Api-Key'}}},
    'security': [{'key': []}],
    'paths': {'/orders': {'get': {'operationId': 'listOrders'}},
              '/orders/{id}/status': {'put': {'operationId': 'setStatus', 'parameters': [
                  {'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}}],
                  'requestBody': {'content': {'application/json': {'schema': {'type': 'object', 'properties': {
                      'status': {'type': 'string'}}}}}}}}}})
PLUGIN = 'openapi: orders.openapi.json\noperations: [list_orders, set_status]\nprobe: list_orders\n'
BASE = {'agent.yaml': 'name: Order desk\naudience: customer\n', 'instructions.md': 'Answer questions about orders.\n'}
WITH_API = {**BASE, 'plugins/orders_api.yaml': PLUGIN, 'plugins/orders.openapi.json': OPENAPI}


def typed(said):
    """What the client typed, message by message; a plain text is one that answers no question."""
    return tuple(item if isinstance(item, Said) else Said(item) for item in said)


class Rig:
    """One workspace's designer destination with the host's real importer and connector stager (as designer_parts hands them)."""

    def __init__(self, products, store, wid, actor, root):
        self.store, self.wid = store, wid
        bound = BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid, principal=actor, budget_ceiling=1.0)
        host = SimpleNamespace(principal=actor, client=SimpleNamespace(root=root))   # the host binding stage() reads
        self.destination = BrainDesignerDestination(bound, defaults=ops.Defaults(embedding_model='m:embed'),
            validate=lambda spec: [], base_model=MODEL, engine=engine, registrar=module_for, purity=impurity,
            importer=spec_import, stager=lambda _bound, *args, **more: stage(host, *args, **more),
            mcp_stager=lambda _bound, *args, **more: stage_mcp(host, *args, **more))
        self.listing = None   # what the host's listing of an MCP server answers (`_BoundDesigner.mcp`): None, its key is not there
        store.write_file(wid, 'needs/user-needs.md', f'- [S1] {GOAL}\n', authority='brain')

    def action(self, key, tool='load_agent', args=None):
        destination = self.destination.connectors if tool == 'propose_connector' else self.destination
        prepared = SimpleNamespace(tool=tool, tool_version='1', resource_key=destination.resource(),
                                   preconditions=destination.preconditions())
        if args is not None:
            prepared.model_dump = lambda mode='json': {'args': args}
        return SimpleNamespace(prepared=prepared, idempotency_key=key)

    def load(self, key, files, *, said=(GOAL,)):
        """load_agent as its tool body runs it: the folder's plugin files staged first, then the folder loaded."""
        folder, _ = agent_folder.parse(files)
        binding = SimpleNamespace(destination=self.destination, principal=None, mcp=self.list_mcp)
        staged, found, notes, waiting = asyncio.run(load_agent_tool._stage_plugins(binding, folder, None, typed(said)))
        outcome = self.destination.load_folder(self.action(key), files, task='task_wb', user_texts=said, knowledge=KNOWLEDGE,
                                               query_findings=found, notes=notes, connectors=staged, waiting_plugins=waiting)
        return json.loads(outcome.model_result)

    def batch(self, key, *items, said=(GOAL,)):
        request = ops.OpsRequest.model_validate({'ops': list(items)})
        action = self.action(key, tool='propose_agent_ops', args=request.model_dump(mode='json'))
        return json.loads(self.destination.execute(action, user_texts=said, knowledge=KNOWLEDGE).model_result)

    async def list_mcp(self, name, *, module, runs=None, **named):
        self.listed = getattr(self, 'listed', 0) + 1
        if self.listing is None:
            return {'ok': False, 'error': 'no key is stored for this server yet'}
        held = json.loads(self.drafts_text())['drafts'][f'mcp:{name}']['mcp']
        assert module == held['module'], 'the host is told which server module this draft holds'
        entries = {tool: {**entry, **({'runs': runs[tool]} if tool in (runs or {}) else {})} for tool, entry in self.listing.items()}
        return {'ok': True, 'name': name, 'module': module, 'url': held['url'], 'entries': entries,
                'tools': [{'name': tool, 'kind': 'read' if entry['effect'] == 'read' else 'write'} for tool, entry in entries.items()]}

    def propose_connector(self, key, discovered=None, said=(GOAL,), **args):
        return json.loads(self.destination.connectors.execute(self.action(key, 'propose_connector', args),
                                                              discovered=discovered, said=typed(said)).model_result)

    def draft(self):
        return self.destination.read()

    def drafts_text(self):
        path = self.store._proposal_path(self.wid, CONNECTOR_PATH)
        return path.read_text(encoding='utf-8') if path.exists() else ''


@pytest.fixture
def rigs(owned, tmp_path):
    products, store, wid, alice = owned
    other = products.create(alice)
    (tmp_path / 'client').mkdir()
    return (Rig(products, store, wid, alice, tmp_path / 'client'),
            Rig(products, products.owned(alice, other), other, alice, tmp_path / 'client'))


def test_a_folder_attaching_a_connector_recipe_lands_in_the_draft_propose_connector_and_set_tool_make(rigs):
    folder, older = rigs
    loaded = folder.load('k1', WITH_API)
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    [module] = [item for item in folder.draft().spec['tools']['modules'] if item.startswith('agentogami_conn_')]
    [note] = loaded['notes']
    assert 'plugins/orders_api.yaml' in note and 'set_status changes data, and the client has not said how it runs' in note
    assert 'record_connection_need kind http' in note and 'test_connection' in note, note
    made = older.propose_connector('c1', name='orders_api', source='openapi', text=OPENAPI,
                                   operations=['list_orders', 'set_status'], probe='list_orders')
    assert made['ok'] is True and made['module'] == module, 'the same connector module, from the same stager'
    batch = older.batch('b1',
        {'op': 'set_purpose', 'text': BASE['instructions.md'].strip(), 'evidence': page('instructions.md')},
        {'op': 'set_tool', 'module': module, 'evidence': page('plugins/orders_api.yaml')},
        {'op': 'record_setting', 'setting': 'name', 'value': 'Order desk', 'evidence': page('agent.yaml')})
    assert batch['ok'] is True, batch
    assert same_spec(folder.draft(), older.draft())
    assert folder.load('k2', WITH_API)['summary'].startswith('Nothing changed'), 'an unchanged plugin file stages nothing new'
    assert json.loads(folder.drafts_text())['drafts']['orders_api']['staged']['module'] == module
    from brain import plugin_library
    [card] = plugin_library.find(folder.destination.plugins(), 'orders_api')['cards']
    assert card['folder'] == 'In work/agent/agent.yaml:\nplugins: [orders_api]' and 'set_status' in card['effect']
    [new] = plugin_library.find(folder.destination.plugins(), 'http_api')['cards']
    assert 'work/agent/plugins/<name>.yaml' in new['folder'], 'this host stages a new web API from a plugin file'


def test_a_staged_connector_is_named_under_plugins_and_leaves_the_draft_when_the_folder_drops_it(rigs):
    rig, _ = rigs
    staged = rig.propose_connector('c1', name='orders_api', source='openapi', text=OPENAPI, probe='list_orders')
    named = rig.load('k1', {**BASE, 'agent.yaml': BASE['agent.yaml'] + 'plugins: [orders_api]\n'})
    assert named['ok'] is True and rig.draft().spec['tools']['modules'] == [staged['module']], named
    written = rig.destination.folder_of(rig.draft())
    assert 'plugins:\n- orders_api' in written['agent.yaml'], 'the reverse writes the plugin back by its name'
    dropped = rig.load('k2', BASE)
    assert dropped['ok'] is True and rig.draft().spec['tools']['modules'] == [], 'gone from the folder, gone from the draft'


def test_attack_a_plugin_the_library_does_not_hold_is_refused_by_name_and_nothing_is_written(rigs):
    rig, _ = rigs
    rig.load('k0', BASE)
    before = rig.draft()
    refused = rig.load('k1', {**BASE, 'agent.yaml': BASE['agent.yaml'] + 'plugins: [stripe, woocommerce]\n'})
    assert refused['ok'] is False
    problems = {item['problem'] for item in refused['findings']}
    assert "stripe is not in this workspace's plugin library (find_plugins lists what it holds)" in problems, problems
    assert 'woocommerce is a module of the platform, not a plugin of this workspace' in problems
    assert rig.draft() == before, 'nothing written, no fix cycle spent'


def test_attack_a_folder_cannot_attach_another_workspaces_tool(rigs):
    rig, other = rigs
    from brain.ext.scaffold import approval_hash
    files = {**BASE, 'tools/fx_rate.py': TOOL.replace('weekly_figures', 'fx_rate'),
             'tools/fx_rate_test.py': TOOL_TESTS.replace('weekly_figures', 'fx_rate')}
    other.load('t1', files)
    module = module_for(agent_folder.tool_manifest('fx_rate', 1, 'Total revenue of a weekly CSV export, to the penny.'),
                        files['tools/fx_rate.py'], approval_hash(other.store, other.wid, 'fx_rate', 1))
    other.store.record_event(other.wid, 'sandbox_tests_passed', {'tool': 'fx_rate', 'version': 1, 'module': module})
    assert other.load('t2', {**BASE, 'agent.yaml': BASE['agent.yaml'] + 'plugins: [fx_rate]\n'})['ok'] is True, \
        'its own workspace attaches it by name'
    refused = rig.load('k1', {**BASE, 'agent.yaml': BASE['agent.yaml'] + 'plugins: [fx_rate]\n'})
    assert refused['ok'] is False and any(item['problem'].startswith('fx_rate is not in this workspace') for item in
                                          refused['findings']), refused
    assert rig.draft() is None or module not in rig.draft().spec['tools']['modules']
    # nor by its module, which set_tool's own check refuses as it refuses any module this workspace did not stage
    sneaked = rig.batch('b1', {'op': 'set_tool', 'module': module, 'evidence': page('agent.yaml')})
    assert sneaked['ok'] is False and 'not one of this deployment' in json.dumps(sneaked), sneaked


def test_attack_a_key_written_into_a_plugin_file_never_reaches_a_reply_or_the_drafts(rigs):
    rig, _ = rigs
    secret = 'sk_live_9f8e7d6c5b4a'
    curl = f"curl: \"curl -H 'Authorization: Bearer {secret}' https://api.example.com/v1/orders\"\n"
    loaded = rig.load('k1', {**BASE, 'plugins/orders_api.yaml': curl})
    assert loaded['ok'] is True, loaded
    assert secret not in json.dumps(loaded) and secret not in rig.drafts_text()
    assert 'record_connection_need kind http' in loaded['notes'][0], 'the key goes on the client\'s card'
    from brain import plugin_library
    assert secret not in json.dumps(plugin_library.find(rig.destination.plugins(), 'orders_api'))


def test_every_refusal_of_propose_connector_comes_back_as_the_plugin_files_finding(rigs):
    rig, _ = rigs
    bad = rig.load('k1', {**BASE, 'plugins/orders_api.yaml': 'openapi: orders.openapi.json\n',
                          'plugins/orders.openapi.json': '{"openapi": "2.0"}', 'plugins/other.yaml': 'curl: curl x\nprobe: Not-A-Name\n'})
    assert bad['ok'] is False
    files = {item['file'] for item in bad['findings']}
    assert {'work/agent/plugins/orders_api.yaml', 'work/agent/plugins/other.yaml'} <= files, bad['findings']
    assert rig.drafts_text() == '' or json.loads(rig.drafts_text())['drafts'] == {}, 'nothing staged'


def test_attack_a_draft_with_a_write_plugin_leaves_every_tool_of_it_out_of_a_try(rigs, tmp_path):
    """D-895: the draft is tried without its connection instead of being refused; the attack on a running try (nothing sent, the
    write never admitted) is tests/hosts/test_d895_partial_try.py."""
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.trial_parts import left_out, refused_parts
    rig, _ = rigs
    assert rig.load('k1', WITH_API)['ok'] is True
    spec = AgentSpec.model_validate(rig.draft().spec)
    assert refused_parts(spec, tmp_path / 'client') == []
    [part] = left_out(spec, tmp_path / 'client')
    from agentogami.kernel.compose.tools import collect_bindings
    held = {tool.spec.name for tool in collect_bindings(list(spec.tools.modules), _client_root=tmp_path / 'client')}
    assert part.part == 'a connector' and set(part.tools) == held and held


# MCP servers ------------------------------------------------------------------------------------------------------------------
def listing():
    """The host's classification of what a server listed (client_mcp.classify): a read only where the server said so."""
    from agentogami import client_mcp
    return client_mcp.classify('helpdesk', {'search_tickets': 'sha256:' + '1' * 64, 'close_ticket': 'sha256:' + '2' * 64},
                               {'search_tickets': True})


MCP_FILE = 'mcp: https://mcp.helpdesk.example/mcp\ntools: [search_tickets]\n'


def test_a_folder_attaching_an_mcp_server_waits_for_its_key_then_lands_in_the_draft_add_mcp_server_makes(rigs):
    folder, older = rigs
    files = {**BASE, 'plugins/helpdesk.yaml': MCP_FILE}
    waiting = folder.load('k1', files)
    assert waiting['ok'] is False, 'not attached yet'
    [wait] = [item for item in waiting['findings'] if item['file'] == 'work/agent/plugins/helpdesk.yaml']
    assert 'waits for its key' in wait['problem'] and 'record_connection_need kind http' in wait['fix']
    assert folder.draft().spec['instructions'] == BASE['instructions.md'].strip(), 'the rest of the folder loaded'
    assert folder.draft().spec['mcp'] == {}
    folder.listing = listing()   # the client entered the server's key on its card
    loaded = folder.load('k2', files)
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    spec = folder.draft().spec
    assert set(spec['mcp']['helpdesk']['allow']) == {'search_tickets'}
    connected = older.propose_connector('c1', name='helpdesk', source='mcp', text='https://mcp.helpdesk.example/mcp')
    older.listing = listing()
    discovered = asyncio.run(older.list_mcp('helpdesk', module=json.loads(older.drafts_text())['drafts']['mcp:helpdesk']['mcp']['module']))
    assert older.propose_connector('c2', discovered=discovered, name='helpdesk', source='mcp_discover', text='x')['ok'] is True
    made = older.batch('b1',
        {'op': 'set_purpose', 'text': BASE['instructions.md'].strip(), 'evidence': page('instructions.md')},
        {'op': 'add_mcp_server', 'name': 'helpdesk', 'tools': ['search_tickets'], 'evidence': page('plugins/helpdesk.yaml')},
        {'op': 'record_setting', 'setting': 'name', 'value': 'Order desk', 'evidence': page('agent.yaml')})
    assert made['ok'] is True and connected['ok'] is True, made
    assert same_spec(folder.draft(), older.draft())
    calls = folder.listed
    assert folder.load('k3', files)['summary'].startswith('Nothing changed') and folder.listed == calls, \
        'a listed server is not listed again'
    assert 'plugins:\n  helpdesk:\n    tools:\n    - search_tickets' in folder.destination.folder_of(folder.draft())['agent.yaml']


def test_attack_an_mcp_tool_the_server_did_not_list_is_refused_by_add_mcp_servers_own_check(rigs):
    rig, _ = rigs
    rig.listing = listing()
    refused = rig.load('k1', {**BASE, 'plugins/helpdesk.yaml': 'mcp: https://mcp.helpdesk.example/mcp\ntools: [drop_tables]\n'})
    assert refused['ok'] is False and "has no tool named 'drop_tables'" in json.dumps(refused), refused
    assert rig.draft() is None or rig.draft().spec['mcp'] == {}


def test_a_listed_mcp_server_is_named_under_plugins_and_its_write_tools_keep_their_approval(rigs):
    rig, _ = rigs
    rig.propose_connector('c1', name='helpdesk', source='mcp', text='https://mcp.helpdesk.example/mcp')
    rig.listing = listing()
    rig.propose_connector('c2', discovered=asyncio.run(rig.list_mcp('helpdesk', module=json.loads(rig.drafts_text())['drafts']['mcp:helpdesk']['mcp']['module'])), name='helpdesk', source='mcp_discover',
                          text='x')
    loaded = rig.load('k1', {**BASE, 'agent.yaml': BASE['agent.yaml'] + 'plugins: [helpdesk]\n'})
    assert loaded['ok'] is True, loaded
    allow = rig.draft().spec['mcp']['helpdesk']['allow']
    assert allow['close_ticket']['approval'] == 'always' and allow['search_tickets']['effect'] == 'read', allow


# the shop module ---------------------------------------------------------------------------------------------------------------
def test_a_folder_attaching_the_shop_module_lands_in_the_draft_add_capability_makes(rigs):
    folder, older = rigs
    loaded = folder.load('k1', {**BASE, 'agent.yaml': BASE['agent.yaml'] + 'capabilities: [woocommerce]\n'})
    assert loaded['ok'] is True, loaded
    made = older.batch('b1',
        {'op': 'set_purpose', 'text': BASE['instructions.md'].strip(), 'evidence': page('instructions.md')},
        {'op': 'add_capability', 'capability': 'woocommerce', 'config': {}, 'evidence': page('agent.yaml')},
        {'op': 'record_setting', 'setting': 'name', 'value': 'Order desk', 'evidence': page('agent.yaml')})
    assert made['ok'] is True, made
    assert same_spec(folder.draft(), older.draft()) and folder.draft().spec['capabilities'] == {'woocommerce': {}}
    from brain import plugin_library
    [card] = plugin_library.find(folder.destination.plugins(shop=('wc-key', 'wc-secret')), 'woocommerce')['cards']
    assert card['folder'] == 'In work/agent/agent.yaml:\ncapabilities: [woocommerce]'
    assert 'exactly the refs wc-key and wc-secret' in card['client_supplies'] and 'each approved' in card['effect']


def test_a_folder_marks_a_read_public_as_propose_connector_does_and_reads_who_can_call_it(rigs):
    """`public` and `keep` in a plugin file make the same module as the older tool's arguments, and the reply tells the Brain which
    reads visitors may call and which only the team."""
    folder, older = rigs
    document = json.loads(OPENAPI)
    document['paths']['/stock'] = {'get': {'operationId': 'getStock'}}
    text = json.dumps(document)
    files = {**BASE, 'plugins/orders.openapi.json': text, 'plugins/orders_api.yaml':
             'openapi: orders.openapi.json\noperations: [list_orders, get_stock]\npublic: [get_stock]\nkeep: {get_stock: [name, in_stock]}\n'}
    loaded = folder.load('k1', files)
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    [note] = loaded['notes']
    assert 'website visitors may call get_stock' in note and "only the client's team can call list_orders" in note, note
    made = older.propose_connector('c1', name='orders_api', source='openapi', text=text, operations=['list_orders', 'get_stock'],
                                   public=['get_stock'], keep={'get_stock': ['name', 'in_stock']})
    assert folder.draft().spec['tools']['modules'] == [made['module']]


def test_attack_a_folder_cannot_mark_a_write_public(rigs):
    rig, _ = rigs
    refused = rig.load('k1', {**WITH_API, 'plugins/orders_api.yaml': PLUGIN + 'public: [set_status]\n'})
    assert refused['ok'] is False and any('set_status' in json.dumps(item) for item in refused['findings']), refused
    assert rig.drafts_text() == '' or json.loads(rig.drafts_text())['drafts'] == {}, 'nothing staged'
