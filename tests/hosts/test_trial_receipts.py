"""Build list item 1 (docs/use-cases/BRAIN-VISION-GAPS.md, "Trial receipts"): every dry run leaves a receipt.

The host side of each try (hosts/brain_trials.BrainTrials) appends one receipt to the workspace file store
(`project/trials.json`, engine-owned: no public write surface can plant one) with an id the try's result shows. A receipt holds
what was tried as a content hash, the outcome (passed, failed, or checked but cannot run here), a fixed reason code and a few
bounded facts: never a row value and never a secret. The newest 50 are kept; older ones fold into a count. A tried line may cite
a receipt id of its own workspace only; a made-up id is refused. These tests run offline on a real workspace store; the dry runs
use the fakes of tests/hosts/test_brain_trials.py (the real dispatch path is tests/hosts/test_brain_trials_dispatch.py)."""
import asyncio
import json
import re

import httpx
import pytest

from test_brain_trials import GOOD, _connector_trials, _trials
from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import trial_receipts as tr
from agentogami.hosts.product import ProductServices

SECRET = 'sk-' + 'B' * 40


def _who(subject='u1'):
    return Principal(client_id='c1', tenant_id='t1', subject_id=subject, kind=PrincipalKind.USER,
                     scopes=frozenset({'tools.read'}))


@pytest.fixture
def workspace(tmp_path):
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(_who())
    return products, products.owned(_who(), wid), wid


def _bind(trials, store, wid, run_id='run-1'):
    trials.record_receipt = lambda **receipt: tr.append_receipt(store, wid, run_id=run_id, **receipt)
    return trials


def _file(store, wid):
    return (store._find(wid) / tr.RECEIPTS_PATH).read_text(encoding='utf-8')


def test_a_try_writes_one_receipt_with_the_content_hash_and_its_result_shows_the_id(monkeypatch, workspace, tmp_path):
    _, store, wid = workspace
    trials, _ = _trials(monkeypatch)
    _bind(trials, store, wid)
    answer = asyncio.run(trials.named_query({**GOOD, 'examples': {'floor': 10}}))
    receipt_id = answer['receipt']['id']
    assert re.fullmatch(r'tr_[0-9a-f]{12}', receipt_id), answer['receipt']
    receipts, folded = tr.read_receipts(store, wid)
    assert folded == 0 and [r['id'] for r in receipts] == [receipt_id], 'one try, one receipt'
    [receipt] = receipts
    assert set(receipt) == {'id', 'kind', 'content_hash', 'outcome', 'reason', 'facts', 'run_id', 'at'}
    assert (receipt['kind'], receipt['outcome'], receipt['reason'], receipt['run_id']) == ('named_query', 'passed', None, 'run-1')
    assert receipt['facts'] == {'columns': ['id', 'tenant_id', 'total'], 'row_count': 1, 'capped': False, 'limit': 20}
    assert re.fullmatch(r'sha256:[0-9a-f]{64}', receipt['content_hash'])
    assert re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', receipt['at'])
    # the hash is of what would be proposed: the name, the example values and the limit of the try do not change it; the SQL does
    again = asyncio.run(trials.named_query({**GOOD, 'name': None, 'examples': {'floor': 99}, 'limit': 3}))
    changed = asyncio.run(trials.named_query({**GOOD, 'sql': GOOD['sql'] + ' AND id > 0', 'examples': {'floor': 10}}))
    by_id = {r['id']: r for r in tr.read_receipts(store, wid)[0]}
    assert by_id[again['receipt']['id']]['content_hash'] == receipt['content_hash']
    assert by_id[changed['receipt']['id']]['content_hash'] != receipt['content_hash']
    assert tr.named_query_hash(GOOD) == receipt['content_hash'], 'the function a later check uses gives the same hash'


def test_the_outcome_says_passed_failed_or_checked_but_cannot_run_here(monkeypatch, workspace, tmp_path):
    _, store, wid = workspace
    shared, _ = _trials(monkeypatch, dedicated=False)
    _bind(shared, store, wid)
    checked = asyncio.run(shared.named_query({**GOOD, 'examples': {'floor': 10}}))
    wrong = asyncio.run(shared.named_query({**GOOD, 'sql': GOOD['sql'].replace('total FROM', 'amount FROM'),
                                            'examples': {'floor': 1}}))
    connector, sent, module = _connector_trials(tmp_path / 'api', lambda r: httpx.Response(200, json={'id': 42}))
    _bind(connector, store, wid)
    read = asyncio.run(connector.connector_read('shop_api', 'get_order', {'order_id': 42}))
    write = asyncio.run(connector.connector_read('shop_api', 'create_order', {'sku': 'A1'}))
    missing = asyncio.run(connector.connector_read('nope', 'get_order', {}))
    by_id = {r['id']: r for r in tr.read_receipts(store, wid)[0]}
    got = [(by_id[a['receipt']['id']]['kind'], by_id[a['receipt']['id']]['outcome'], by_id[a['receipt']['id']]['reason'])
           for a in (checked, wrong, read, write, missing)]
    assert got == [('named_query', 'cannot_run_here', 'shared_database'), ('named_query', 'failed', 'check_problems'),
                   ('connector_read', 'passed', None), ('connector_read', 'cannot_run_here', 'changes_data'),
                   ('connector_read', 'failed', 'no_such_connector')], got
    assert by_id[read['receipt']['id']]['facts'] == {'operation': 'get_order', 'status': 200, 'body_chars': read['body_chars'],
                                                     'cut': False}
    assert len(sent) == 1, 'a write is never sent; its receipt says it was checked and cannot run here'
    # a connector operation's hash names its module, recipe version and operation; the example arguments do not change it
    again = asyncio.run(connector.connector_read(module, 'get_order', {'order_id': 7}))
    [latest] = [r for r in tr.read_receipts(store, wid)[0] if r['id'] == again['receipt']['id']]
    assert latest['content_hash'] == by_id[read['receipt']['id']]['content_hash'] and latest['id'] != read['receipt']['id']
    assert by_id[write['receipt']['id']]['content_hash'] != latest['content_hash'], 'another operation, another hash'


def test_a_credential_shaped_value_in_a_row_never_reaches_the_receipt(monkeypatch, workspace):
    from agentogami.adapters.sql import SqlResult
    _, store, wid = workspace
    trials, _ = _trials(monkeypatch, read=SqlResult(True, rows=({'id': 1, 'tenant_id': 't1', 'total': SECRET, 'label': 'Alice'},),
                                                    columns=('id', 'tenant_id', 'total', SECRET)))
    _bind(trials, store, wid)
    answer = asyncio.run(trials.named_query({**GOOD, 'examples': {'floor': 1}}))
    assert answer['rows_read'] is True
    text = _file(store, wid)
    assert SECRET not in text and 'Alice' not in text, 'a row value or a secret-shaped column reached the receipt'
    [receipt] = tr.read_receipts(store, wid)[0]
    assert receipt['facts']['columns'] == ['id', 'tenant_id', 'total', tr.WITHHELD] and receipt['facts']['row_count'] == 1
    # the append function itself keeps only bounded facts: rows, bodies and any secret-shaped text are never stored
    tr.append_receipt(store, wid, kind='draft_trial', content_hash='sha256:' + 'a' * 64, outcome='failed', reason='no_answer',
                      facts={'rows': [{'total': SECRET}], 'body': 'Alice', 'note': SECRET, 'values': ['Alice'], 'answered': False},
                      run_id='run-2')
    text = _file(store, wid)
    assert SECRET not in text and 'Alice' not in text
    assert tr.read_receipts(store, wid)[0][-1]['facts'] == {'note': tr.WITHHELD, 'answered': False}


def test_a_receipt_of_another_kind_outcome_or_hash_shape_is_refused(workspace):
    _, store, wid = workspace
    good = dict(kind='named_query', content_hash='sha256:' + 'a' * 64, outcome='passed', reason=None, facts={}, run_id='r')
    for bad in ({'kind': 'anything'}, {'outcome': 'approved'}, {'content_hash': 'abc'}, {'reason': 'Has Spaces'}):
        with pytest.raises(ValueError):
            tr.append_receipt(store, wid, **{**good, **bad})
    assert tr.read_receipts(store, wid) == ([], 0), 'nothing was written'


def test_the_51st_receipt_folds_the_oldest_into_a_count(workspace):
    _, store, wid = workspace
    ids = [tr.append_receipt(store, wid, kind='connector_read', content_hash='sha256:' + f'{n:064x}', outcome='failed',
                             reason='http_500', facts={'status': 500}, run_id='run-1')['id'] for n in range(tr.RECEIPTS_MAX + 1)]
    receipts, folded = tr.read_receipts(store, wid)
    assert tr.RECEIPTS_MAX == 50 and folded == 1 and [r['id'] for r in receipts] == ids[1:]
    assert tr.find_receipt(store, wid, ids[0]) is None and tr.find_receipt(store, wid, ids[-1])['id'] == ids[-1]


def test_a_tried_line_citing_a_made_up_folded_or_foreign_receipt_is_refused(workspace):
    from brain.project_record import ProjectRefused
    from agentogami.hosts.project_record import tried_evidence
    products, store, wid = workspace
    other = products.create(_who())
    mine = tr.append_receipt(store, wid, kind='named_query', content_hash='sha256:' + 'b' * 64, outcome='passed', reason=None,
                             facts={}, run_id='run-1')['id']
    theirs = tr.append_receipt(products.owned(_who(), other), other, kind='named_query', content_hash='sha256:' + 'c' * 64,
                               outcome='passed', reason=None, facts={}, run_id='run-9')['id']

    def lookup(receipt_id):
        return tr.find_receipt(products.owned(_who(), wid), wid, receipt_id)
    # no database unit is opened for a receipt id: `units` is never called
    assert asyncio.run(tried_evidence(None, _who(), wid, f' {mine} ', receipts=lookup)) == ('receipt', mine)
    for forged in ('tr_000000000000', theirs, mine.upper(), 'tr_' + mine[3:9]):
        with pytest.raises(ProjectRefused, match="is in this agent's records"):
            asyncio.run(tried_evidence(None, _who(), wid, forged, receipts=lookup))


def test_another_workspace_or_person_cannot_read_a_receipt(workspace):
    from starlette.exceptions import HTTPException
    products, store, wid = workspace
    rid = tr.append_receipt(store, wid, kind='named_query', content_hash='sha256:' + 'd' * 64, outcome='passed', reason=None,
                            facts={}, run_id='run-1')['id']
    other = products.create(_who())
    assert tr.read_receipts(products.owned(_who(), other), other) == ([], 0)
    assert tr.find_receipt(products.owned(_who(), other), other, rid) is None
    with pytest.raises(HTTPException):
        products.owned(_who('u2'), wid)   # the only way to a workspace's store refuses another person
    # the public write surface cannot plant or edit a receipt: the file is engine-owned
    from brain.ext.workspace import AuthorityError
    for authority in ('brain', 'tools', 'compaction'):
        with pytest.raises(AuthorityError):
            store.write_file(wid, tr.RECEIPTS_PATH, json.dumps({'receipts': []}), authority=authority)
    assert [r['id'] for r in tr.read_receipts(store, wid)[0]] == [rid]


def test_progress_trials_md_lists_every_kept_receipt_with_its_id(workspace):
    from brain import project_files as pf
    _, store, wid = workspace
    first = tr.append_receipt(store, wid, kind='named_query', content_hash='sha256:' + 'e' * 64, outcome='passed', reason=None,
                              facts={'columns': ['id', 'total'], 'row_count': 12, 'capped': False}, run_id='run-1')
    second = tr.append_receipt(store, wid, kind='connector_read', content_hash='sha256:' + 'f' * 64, outcome='cannot_run_here',
                               reason='changes_data', facts={'operation': 'create_order'}, run_id='run-2')
    text = pf.render_trials(*tr.read_receipts(store, wid))
    assert pf.TRIALS in dict(pf.TREE) and text.startswith('# Dry runs (receipts)')
    lines = [line for line in text.splitlines() if line.startswith('- ')]
    assert first['id'] in lines[0] and 'query' in lines[0] and 'passed' in lines[0] and '12 rows' in lines[0]
    assert 'sha256:eeeeeeeeeeee' in lines[0] and 'id, total' in lines[0]
    assert second['id'] in lines[1] and 'checked, cannot run here (changes_data)' in lines[1]
    assert '_No dry run is recorded yet._' in pf.render_trials([], 0)
    assert '3 earlier receipts are folded into this count' in pf.render_trials([], 3)
