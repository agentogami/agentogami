"""Build list item 5, verify before you add: a build adds only what was tried.

The check (hosts/build_checks.draft_checks) reads the workspace's trial receipts, which the host writes from what ran
(hosts/trial_receipts), for every named query, connector operation and custom tool of the draft, on the SAME content
hash. The tries here are the real host side of each try (hosts/brain_trials.BrainTrials, with the database and API stood in as
in tests/hosts/test_brain_trials.py), so the hash the check computes from the staged record is proven against the hash the try
wrote from the brain's own arguments. The refusal through brain.build_agent's real preparation is
tests/hosts/test_verify_before_add_build.py."""
import asyncio
import json

import httpx
import pytest

from test_brain_trials import GOOD, _connector_trials, _trials
from test_custom_tool_registration import CODE, HASH, MANIFEST
from agentogami.adapters.sql import SqlBinding, SqlDestination
from agentogami.contracts import Principal, PrincipalKind, SecretRef
from agentogami.hosts import build_checks as bc
from agentogami.hosts import trial_receipts as tr
from agentogami.hosts.brain_named_queries import named_query_of
from agentogami.hosts.kept_queries import stage_kept_query
from agentogami.hosts.product import ProductServices


def _who(subject='u1'):
    return Principal(client_id='c1', tenant_id='t1', subject_id=subject, kind=PrincipalKind.USER,
                     scopes=frozenset({'tools.read'}))


@pytest.fixture
def world(tmp_path):
    products = ProductServices(tmp_path / 'workspaces')
    root = tmp_path / 'client'
    (root / 'src').mkdir(parents=True)
    wid = products.create(_who())
    return products, products.owned(_who(), wid), wid, root


def _stage(products, wid, root, args):
    """What propose_named_query stages from the brain's arguments (NamedQueryHost.stage, the login stood in)."""
    who = _who()
    binding = SqlBinding(who.client_id, who.tenant_id, who.subject_id, SecretRef(secret=args['credential']), '3',
                         SqlDestination('db.client.test', 5432, 'shop', 'shop'))
    return stage_kept_query(products, who, wid, root, binding, named_query_of(args, dedicated=True), version=1)


def _try_query(monkeypatch, store, wid, args, **options):
    trials, _ = _trials(monkeypatch, **options)
    trials.record_receipt = lambda **receipt: tr.append_receipt(store, wid, run_id='run-1', **receipt)
    return asyncio.run(trials.named_query(args))


def _manifest(kept=(), modules=(), capabilities=None):
    return {'kept_queries': list(kept), 'spec': {'tools': {'modules': [*(r['module'] for r in kept), *modules]},
                                                 'capabilities': capabilities or {}}}


def _states(items):
    return [(item['kind'], item['name'], item.get('operation'), item['state']) for item in items]


def test_an_untried_query_is_named_with_its_try_and_after_a_try_of_the_same_query_it_passes(monkeypatch, world):
    products, store, wid, root = world
    record = _stage(products, wid, root, GOOD)
    items, folded = bc.draft_checks(store, wid, _manifest([record]), root)
    assert folded == 0 and _states(items) == [('named_query', 'big_orders', None, 'untried')]
    refusal = bc.untried_refusal(items, folded)
    assert refusal.startswith('brain.build_agent was refused (untried_before_build)'), refusal
    assert 'named query big_orders: try_named_query with its proposed arguments unchanged' in refusal
    assert 'Nothing was built and no approval was asked' in refusal
    # the brain's try: the same arguments plus an example value, and a limit and a name of its own (they are not the query)
    answer = _try_query(monkeypatch, store, wid, {**GOOD, 'name': None, 'examples': {'floor': 10}, 'limit': 5})
    assert answer['rows_read'] is True
    [item], _ = bc.draft_checks(store, wid, _manifest([record]), root)
    assert (item['state'], item['fact'], item['receipt']) == ('tried', {'rows': 1}, answer['receipt']['id'])


def test_the_card_says_what_every_try_of_a_query_returned_and_not_only_the_last(monkeypatch, world):
    """The Brain tries a value with rows and then one without: the card said "0 rows" of a query that works."""
    from agentogami.adapters.sql import SqlResult
    products, store, wid, root = world
    record, none = _stage(products, wid, root, GOOD), SqlResult(True, rows=(), columns=('id', 'tenant_id', 'total'))

    def fact():
        [item] = bc.card_view(store, wid, _manifest([record]), root)['checks']['items']
        return item['fact']
    _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 900}}, read=none)
    assert fact() == {'rows': 0}
    _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 10}})
    _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 990}}, read=none)
    assert fact() == {'rows': 1, 'tries': 3, 'with_rows': 1}
    _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 10}}, read=SqlResult(False, 'read_failed'))
    _try_query(monkeypatch, store, wid, {**GOOD, 'sql': GOOD['sql'] + ' ORDER BY total', 'examples': {'floor': 10}})
    assert fact() == {'rows': 1, 'tries': 3, 'with_rows': 1}, 'a try that read nothing, and a try of other SQL, say nothing of its rows'


def test_an_edit_of_the_sql_after_the_try_needs_a_new_try(monkeypatch, world):
    products, store, wid, root = world
    _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 10}})
    edited = _stage(products, wid, root, {**GOOD, 'sql': GOOD['sql'] + ' ORDER BY total'})
    [item], _ = bc.draft_checks(store, wid, _manifest([edited]), root)
    assert item['state'] == 'untried', 'a receipt for other SQL never passes the check'
    for changed in ({'row_cap': 21}, {'parameters': {'floor': 'float'}}, {'tenant_column': 'id'}, {'credential': 'other_db'}):
        record = _stage(products, wid, root, {**GOOD, 'name': 'q_' + next(iter(changed)), **changed})
        [item], _ = bc.draft_checks(store, wid, _manifest([record]), root)
        assert item['state'] == 'untried', changed


def test_a_query_checked_on_a_shared_database_counts_as_checked_cannot_run_here(monkeypatch, world):
    products, store, wid, root = world
    answer = _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 10}}, dedicated=False)
    assert answer['ok'] is True and answer['rows_read'] is False
    [item], _ = bc.draft_checks(store, wid, _manifest([_stage(products, wid, root, GOOD)]), root)
    assert (item['state'], item['reason']) == ('cannot_run_here', 'shared_database')


def test_a_failed_try_does_not_pass_and_the_refusal_says_how_it_failed(monkeypatch, world):
    from agentogami.adapters.sql import SqlResult
    products, store, wid, root = world
    answer = _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 10}}, read=SqlResult(False, 'read_failed'))
    assert answer['rows_read'] is False
    items, folded = bc.draft_checks(store, wid, _manifest([_stage(products, wid, root, GOOD)]), root)
    code = answer['error']
    assert items[0]['state'] == 'untried' and items[0]['last'] == {'outcome': 'failed', 'reason': code}
    assert f'(its last try failed: {code}; fix it first)' in bc.untried_refusal(items, folded)


def test_a_connector_write_is_checked_cannot_run_here_without_a_try_and_each_read_needs_its_own(tmp_path, world):
    products, store, wid, _ = world
    trials, sent, module = _connector_trials(tmp_path, lambda r: httpx.Response(200, json={'id': 42}))
    trials.record_receipt = lambda **receipt: tr.append_receipt(store, wid, run_id='run-1', **receipt)
    items, folded = bc.draft_checks(store, wid, _manifest(modules=[module]), tmp_path)
    assert _states(items) == [('connector', 'shop_api', 'get_account', 'untried'),
                              ('connector', 'shop_api', 'get_order', 'untried'),
                              ('connector', 'shop_api', 'create_order', 'cannot_run_here')]
    assert items[2]['reason'] == 'changes_data' and 'try' not in items[2]
    refusal = bc.untried_refusal(items, folded)
    assert f'connector shop_api, read get_order: try_connector_read with connector {module} and operation get_order' in refusal
    assert 'create_order' not in refusal, 'a write is never asked to be tried'
    asyncio.run(trials.connector_read('shop_api', 'get_order', {'order_id': 42}))
    asyncio.run(trials.connector_read(module, 'get_account', {}))
    items, _ = bc.draft_checks(store, wid, _manifest(modules=[module]), tmp_path)
    assert [item['state'] for item in items] == ['tried', 'tried', 'cannot_run_here']
    assert items[1]['fact'] == {'status': 200} and {request.method for request in sent} == {'GET'}


def test_send_email_is_checked_cannot_run_here_never_a_refusal(world):
    _, store, wid, root = world
    items, _ = bc.draft_checks(store, wid, _manifest(capabilities={'email': {}}), root)
    assert items == [{'kind': 'email', 'name': 'send_email', 'state': 'cannot_run_here', 'reason': 'sends_email'}]
    assert bc.card_checks(items) == {'items': items}


def test_a_custom_tool_passes_on_its_engine_recorded_test_and_an_untested_one_names_test_scaffold(world):
    from agentogami.hosts.custom_tools import stage
    _, store, wid, root = world
    module = stage(root, MANIFEST, CODE, HASH)
    [item], _ = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    assert (item['kind'], item['name'], item['state']) == ('custom_tool', 'lookup_order', 'untried')
    assert item['try'] == 'test_scaffold on lookup_order version 1'
    # the engine's receipt of a passing test_scaffold run (hosts/scaffold_execution writes it beside its event)
    tr.append_receipt(store, wid, kind='custom_tool', content_hash=bc.custom_tool_hash(module), outcome='passed',
                      facts={'tests': 'passed'})
    [item], _ = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    assert (item['state'], item['fact']) == ('tried', {'tests': 'passed'})


def test_a_custom_tool_tested_before_receipts_existed_passes_on_the_engines_test_event(world):
    from agentogami.hosts.custom_tools import stage
    _, store, wid, root = world
    module = stage(root, MANIFEST, CODE, HASH)
    store.record_event(wid, 'sandbox_tests_passed', {'tool': 'lookup_order', 'version': 1, 'module': module})
    [item], _ = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    assert item['state'] == 'tried'


# --- attacks: only the host's receipts of this workspace, on this content, count ---------------------------------------------

def test_a_tried_line_or_a_note_claiming_a_try_does_not_pass_the_check(world):
    products, store, wid, root = world
    record = _stage(products, wid, root, GOOD)
    store.write_file(wid, 'notes/claims.md', 'tried: big_orders; result: passed, 12 rows (receipt tr_aaaaaaaaaaaa)',
                     authority='brain')
    [item], _ = bc.draft_checks(store, wid, _manifest([record]), root)
    assert item['state'] == 'untried', 'words never pass the check'
    from brain.ext.workspace import AuthorityError
    with pytest.raises(AuthorityError):   # the receipts file is the engine's: the brain's file surface cannot plant one
        store.write_file(wid, tr.RECEIPTS_PATH, json.dumps({'schema': 1, 'folded': 0, 'receipts': []}), authority='brain')


def test_a_receipt_of_another_workspace_does_not_pass(monkeypatch, world):
    products, store, wid, root = world
    other = products.create(_who())
    _try_query(monkeypatch, products.owned(_who(), other), other, {**GOOD, 'examples': {'floor': 10}})
    [item], _ = bc.draft_checks(store, wid, _manifest([_stage(products, wid, root, GOOD)]), root)
    assert item['state'] == 'untried'


def test_a_folded_receipt_forces_one_new_try_and_the_refusal_says_so(monkeypatch, world):
    products, store, wid, root = world
    _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 10}})
    for number in range(tr.RECEIPTS_MAX):
        tr.append_receipt(store, wid, kind='named_query', content_hash=tr.content_hash({'other': number}), outcome='failed',
                          reason='check_problems')
    record = _stage(products, wid, root, GOOD)
    items, folded = bc.draft_checks(store, wid, _manifest([record]), root)
    assert folded == 1 and items[0]['state'] == 'untried'
    assert 'Only the newest 50 tries are kept (1 older ones are folded), so a part tried long ago needs one new try' in \
        bc.untried_refusal(items, folded)
    _try_query(monkeypatch, store, wid, {**GOOD, 'examples': {'floor': 10}})
    [item], _ = bc.draft_checks(store, wid, _manifest([record]), root)
    assert item['state'] == 'tried', 'one new try is enough'


@pytest.mark.parametrize('facts,shown', [
    ({'tests': 'passed', 'pure': True}, True),          # the engine's workbench run of a pure tool
    ({'tests': 'passed', 'pure': False}, False),        # an approved-task run: tested, never called pure
    ({'tests': 'passed', 'pure': 'true'}, False),       # only the engine's own boolean counts
    ({'tests': 'passed'}, False),                       # a receipt written before 
])
def test_d629_the_card_calls_a_tool_pure_only_when_the_engines_receipt_says_so(world, facts, shown):
    """by its attack: a tool whose tests did not run as a pure tool on the workbench is never shown as pure, whatever
    else its receipt holds; the card still shows its purpose, inputs and code hash."""
    from agentogami.hosts.custom_tools import stage
    _, store, wid, root = world
    module = stage(root, MANIFEST, CODE, HASH)
    tr.append_receipt(store, wid, kind='custom_tool', content_hash=bc.custom_tool_hash(module), outcome='passed', facts=facts)
    [item], _ = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    assert item['state'] == 'tried' and item['tool']['pure'] is shown
    assert item['tool']['code_hash'].startswith('sha256:') and bc.card_checks([item])['items'][0]['tool'] == item['tool']


def test_d629_a_tool_tested_before_receipts_existed_is_not_shown_as_pure(world):
    from agentogami.hosts.custom_tools import stage
    _, store, wid, root = world
    module = stage(root, MANIFEST, CODE, HASH)
    store.record_event(wid, 'sandbox_tests_passed', {'tool': 'lookup_order', 'version': 1, 'module': module, 'pure': True})
    [item], _ = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    assert item['state'] == 'tried' and item['tool']['pure'] is False
