"""Data the person pasted into their message reaches a tool's File argument by reference, as `message`.

Found in the live p14 trial (2026-11-26): the built agent's tool took `export: File`, the outside test set pasted the CSV into the
message as plain text (no `[File: name]` block, no upload), and the agent answered 16 of 21 cases "this conversation has no file
it can open ... please attach the file again" while the rows were in front of it. Now the reference `message` names the text of
the person's latest message in this conversation, whole, and `message-1`, `message-2` the ones before; the tool finds the data in
it. refines it: when the message holds a clear table among other words, the tool gets the table (found live: a tool that
read its input as CSV took the person's note as the header).

On the delivered host with a scripted model. The attacks: another person's message, another tenant's message in a session of the
same id, and a message that does not exist are never returned (the refusal lists this conversation's files and says what
`message` is); a child run's input is never "the person's message" (the selection's own rule, unit level); a file really named
"message" (a pasted `[File: message]` block; an upload's name needs an extension) wins over the reserved name; a message over the file inputs' limit is refused by its size; the call's record holds the
reference and the text's sha256, never the text again."""
import hashlib
import json

import httpx
import pytest
from sqlalchemy import select

from test_api import ALICE, BOB, CAROL, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import custom_tools
from agentogami.contracts import Scope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.dispatch import conversation_files
from agentogami.kernel.dispatch.conversation_files import own_messages
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


HASH = 'sha256:' + 'c' * 64
MANIFEST = {'name': 'weekly_total', 'version': 1, 'purpose': 'The revenue total of one weekly export', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
# what a designer writes once told that pasted data comes as the whole message: the tool finds the rows inside it
CODE = ('import csv\n\n\n'
        'def weekly_total(export: File) -> dict:\n'
        '    """The revenue total of the export, wherever its header line starts."""\n'
        '    lines = export.splitlines()\n'
        '    start = next(n for n, line in enumerate(lines) if line.startswith("week,"))\n'
        '    rows = list(csv.DictReader(lines[start:]))\n'
        '    return {"rows": len(rows), "revenue": round(sum(float(row["revenue"]) for row in rows), 2)}\n')
FIRST = 'Here is last week\'s export, can you total it?\n\nweek,channel,revenue\n2026-07-20,Online,120.50\n2026-07-20,Shop,79.50'
SECOND = 'And this week:\nweek,channel,revenue\n2026-07-27,Online,99.50\n2026-07-27,Market St shop,180.25'


def _results(request):
    out = []
    for message in request['messages']:
        for block in message.get('content', []):
            if isinstance(block, dict) and block.get('type') == 'tool_result':
                text = block['content'][0]['text']
                out.append(json.loads(next(line for line in text.splitlines() if line.startswith('{'))))
    return out


def _stage(root, code=CODE):
    declaration = custom_tools.declaration_of(MANIFEST, code, HASH)
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])


@pytest.mark.postgres
def test_pasted_data_reaches_the_tool_as_the_persons_message_and_never_another_persons(api_db, tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp('message-ref')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    _stage(root)
    model = CensusTransport('anthropic', [
        ToolCall('weekly_total', {'export': 'message-1'}),       # turn 1: there is no earlier message
        ToolCall('weekly_total', {'export': 'message'}), Text('Last week took 200.00.'),
        Text('Noted.'), Text('Noted.'),                            # Bob's and Carol's own turns
        ToolCall('weekly_total', {'export': 'message'}),         # turn 2: this message ...
        ToolCall('weekly_total', {'export': 'message-1'}),       # ... and the one before
        Text('This week 279.75, last week 200.00.'),
        ToolCall('weekly_total', {'export': 'message'}), Text('Total from your file.'),   # turn 3: an upload named "message"
        ToolCall('weekly_total', {'export': 'message'}), Text('Too large.')])              # turn 4: a message over the limit
    seen = {}

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   products=ProductServices(tmp_path / 'workspaces')) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    async def start(headers, session, text, key, refs=()):
                        started = await client.post(f'/api/sessions/{session}/runs', headers=headers,
                                                    json={'input': text, 'request_key': key, 'attachment_refs': list(refs)})
                        assert started.status_code == 202, started.text
                        return started.json()['run_id']

                    async def turn(text, key, session='reports', refs=()):
                        await start(ALICE, session, text, key, refs)
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                        seen[key] = json.loads(model.requests[-1].body)

                    await turn(FIRST, 'week-20')
                    # newer messages by others: Bob's in his own session, Carol's (another tenant) in a session of
                    # the same id
                    await start(BOB, 'bobs', 'week,channel,revenue\n2026-07-27,Online,1.00', 'bob-1')
                    await start(CAROL, 'reports', 'week,channel,revenue\n2026-07-27,Online,2.00', 'carol-1')
                    for lease in await kernel.runtime._claim_for_worker('others', 2):
                        await kernel.runtime.execute(lease)
                    await turn(SECOND, 'week-27')
                    await turn('Total the file I sent, please.\n\n[File: message]\nweek,channel,revenue\n2026-08-03,Online,10.00\n'
                               '[End of file message]', 'named-1', session='named')
                    # the file inputs' limit, made small here so a message passes it without filling a model request
                    monkeypatch.setattr(conversation_files, 'MAX_FILE_INPUT_BYTES', 200)
                    await turn('week,channel,revenue\n' + '2026-08-10,Online,1.00\n' * 20, 'big', session='big')
                    async with kernel.host.units(Scope(client_id=settings.client_id, tenant_id='t1')) as uow:
                        seen['events'] = (await uow.session.execute(select(tables.outbox_events.c.type,
                            tables.outbox_events.c.payload).where(
                            tables.outbox_events.c.client_id == settings.client_id))).all()
    on_the_host(root, scenario())
    first = _results(seen['week-20'])
    assert first[0]['error'] == 'file_not_in_conversation'
    assert '`message`' in first[0]['message'] and 'message-1' in first[0]['message'], first[0]
    assert first[1]['result'] == {'rows': 2, 'revenue': 200.0}
    # The message holds a request line and the rows, so the tool got the rows (lines 3 to 5), and the record says so
    rows = 'week,channel,revenue\n2026-07-20,Online,120.50\n2026-07-20,Shop,79.50'
    sha = hashlib.sha256(rows.encode('utf-8')).hexdigest()
    assert first[1]['files'] == [{'input': 'export', 'name': 'message', 'source': 'message', 'ref': None, 'sha256': sha,
                                  'bytes': len(rows.encode('utf-8')), 'lines': [3, 5]}]
    second = _results(seen['week-27'])[-2:]
    assert all('result' in item for item in second), second
    assert second[0]['result'] == {'rows': 2, 'revenue': 279.75}, 'this message, never Bob\'s or Carol\'s newer ones'
    assert second[1]['result'] == {'rows': 2, 'revenue': 200.0} and second[1]['files'][0]['name'] == 'message-1'
    named = _results(seen['named-1'])[-1]
    assert named['result'] == {'rows': 1, 'revenue': 10.0} and named['files'][0]['source'] == 'pasted', \
        'a file really named "message" (a pasted block; an upload needs an extension) wins over the reserved name'
    big = _results(seen['big'])[-1]
    assert big['error'] == 'file_too_large', big
    # the call records hold the reference and the digest; no event carries the pasted rows again
    assert not any('2026-07-27,Market St shop,180.25' in json.dumps(payload) for _, payload in seen['events'])


def test_a_child_runs_input_and_another_persons_are_never_the_persons_message():
    rows = [{'input': 'child work order', 'subject': 'u1', 'parent': 'run-root'},
            {'input': 'Bob says hi', 'subject': 'u2', 'parent': None},
            {'input': 'my latest', 'subject': 'u1', 'parent': None},
            {'input': 'my earlier', 'subject': 'u1', 'parent': None}]
    assert own_messages(rows, 'u1') == ['my latest', 'my earlier']


# The person's message held a request line or a
# note before the rows, and a tool that reads its input as CSV took the first line (the note) as the header. The tool here is
# written as that built agent's was: the whole input is the CSV.
NAIVE = ('import csv\nimport io\n\n\n'
         'def weekly_total(export: File) -> dict:\n'
         '    """The revenue total of the export."""\n'
         '    text = export.replace("\\t", ",")\n'
         '    rows = list(csv.DictReader(io.StringIO(text)))\n'
         '    return {"rows": len(rows), "revenue": round(sum(float(row["revenue"]) for row in rows), 2)}\n')
PASTED = {
    'request': ('Weekly report please.\nweek_start,channel,orders,revenue\n2026-11-16,Online,12,120.50\n'
                '2026-11-16,Shop,8,79.50', [2, 4], 200.0),
    'note': ('Note from the web team: orders from the website on Tuesday were counted twice, so treat Online with care, '
             'and say so.\nThe shop numbers are fine.\n\nweek_start,channel,orders,revenue\n2026-11-23,Online,10,99.50\n'
             '2026-11-23,Market St shop,15,180.25\n2026-11-23,Phone,2,20.25\n\nThanks, and let me know if anything looks '
             'off.', [4, 7], 300.0),
    'tabs': ('Here it is:\nweek_start\tchannel\torders\trevenue\n2026-11-30\tOnline\t3\t30.00\n2026-11-30\tShop\t4\t40.00\n'
             'Cheers', [2, 4], 70.0),
    'fenced': ('The export, as the till gives it:\n```csv\nweek_start,channel,orders,revenue\n2026-12-07,Online,1,5.00\n'
               '2026-12-07,Shop,1,6.00\n```\nThank you, Sam', [3, 5], 11.0),
}


@pytest.mark.postgres
def test_a_table_pasted_among_words_reaches_the_tool_without_the_words(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('message-table')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    _stage(root, NAIVE)
    script = []
    for _ in PASTED:
        script += [ToolCall('weekly_total', {'export': 'message'}), Text('Done.')]
    model = CensusTransport('anthropic', script)
    seen = {}

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   products=ProductServices(tmp_path / 'workspaces')) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    for key, (text, _, _) in PASTED.items():
                        started = await client.post('/api/sessions/pasted/runs', headers=ALICE,
                                                    json={'input': text, 'request_key': key, 'attachment_refs': []})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                        seen[key] = json.loads(model.requests[-1].body)
    on_the_host(root, scenario())
    for key, (text, lines, revenue) in PASTED.items():
        result = _results(seen[key])[-1]
        assert result.get('result', {}).get('revenue') == revenue, (key, result)
        block = '\n'.join(text.split('\n')[lines[0] - 1:lines[1]])
        assert result['files'] == [{'input': 'export', 'name': 'message', 'source': 'message', 'ref': None,
                                    'sha256': hashlib.sha256(block.encode('utf-8')).hexdigest(),
                                    'bytes': len(block.encode('utf-8')), 'lines': lines}], key


def test_the_table_of_a_message_is_its_data_block_and_otherwise_none():
    """the rule alone: a fenced block holding a table wins; otherwise the longest run of at least 2 consecutive lines that
    share a delimiter (comma, tab, semicolon or pipe) with one field count of at least 2. None (the whole message is passed) when
    there is no such block, or when it is the whole message already."""
    from agentogami.kernel.dispatch.conversation_files import pasted_table
    for _, (text, lines, _) in PASTED.items():
        block = '\n'.join(text.split('\n')[lines[0] - 1:lines[1]])
        assert pasted_table(text) == (block, *lines)
    # semicolons and a pipe table, among words
    assert pasted_table('Totals:\na;b;c\n1;2;3\nbye') == ('a;b;c\n1;2;3', 2, 3)
    assert pasted_table('See:\n| a | b |\n|---|---|\n| 1 | 2 |\nok') == ('| a | b |\n|---|---|\n| 1 | 2 |', 2, 4)
    # a quoted field holding the delimiter keeps the row's field count
    assert pasted_table('Rows:\nname,city\n"Smith, J",Leeds\nok') == ('name,city\n"Smith, J",Leeds', 2, 3)
    # no table: the whole message
    assert pasted_table('Please send me last week\'s report.') is None
    assert pasted_table('') is None
    # words with commas but no consistent table: the whole message
    assert pasted_table('Hi team, here is the note.\nPlease check it, and the numbers, carefully.\nThanks') is None
    assert pasted_table('one line, with, commas') is None
    # the message is only the table: the whole message, unchanged
    assert pasted_table('week,revenue\n2026-11-16,1.00\n') is None
    # a fenced block that holds no table is not data: the run rule decides
    assert pasted_table('```\nprint(1)\n```\nweek,revenue\n2026-11-16,1.00') == ('week,revenue\n2026-11-16,1.00', 4, 5)


def _on_the_openai_wire(root):
    """The client's one provider served on the openai wire (Chat Completions), as gpt-5.4-mini is through openai."""
    def wire(deploy):
        deploy['providers']['anthropic'].update(wire='openai', base_url='https://api.openai.com/v1')
    edit_yaml(root / 'deploy/dev.yaml', wire)


@pytest.mark.postgres
def test_on_the_openai_wire_the_persons_message_is_the_latest_and_message_names_it(api_db, tmp_path_factory):
    """On the openai wire the request tail's note (the reply language and "Today is ...",
    ) went out as a second user message after the person's, so a Terra agent took the person's message for the one before
    and passed `message-1` (90 refusals in round 3; 0 for Sonnet on the anthropic wire, where the note is a block of the same
    user turn). On the delivered host with the date on, a built agent's first request now carries the person's message as the
    last user message, the note inside it; and `message`, given after the note, names that message, whose table reaches the tool."""
    tmp_path = tmp_path_factory.mktemp('message-openai')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    _stage(root)
    _on_the_openai_wire(root)
    model = CensusTransport('openai', [ToolCall('weekly_total', {'export': 'message'}), Text('Last week took 200.00.')])
    seen = {}

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   products=ProductServices(tmp_path / 'workspaces')) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    started = await client.post('/api/sessions/openai/runs', headers=ALICE,
                                                json={'input': FIRST, 'request_key': 'week-20', 'attachment_refs': []})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('week-20', 1)
                    await kernel.runtime.execute(lease)
                    seen['bodies'] = [json.loads(request.body) for request in model.requests]
    on_the_host(root, scenario())
    first, second = seen['bodies']
    assert first['model'] == 'claude-sonnet-4-6' and 'messages' in first, 'the request went out on the Chat Completions wire'
    users = [message for message in first['messages'] if message['role'] == 'user']
    assert len(users) == 1, [message['content'] for message in users]
    [latest] = users
    assert latest['content'].startswith(FIRST) and 'Today is ' in latest['content'], latest['content']
    [result] = [json.loads(next(line for line in message['content'].splitlines() if line.startswith('{')))
                for message in second['messages'] if message['role'] == 'tool']
    assert result['result'] == {'rows': 2, 'revenue': 200.0}, result
    assert result['files'][0]['name'] == 'message' and result['files'][0]['lines'] == [3, 5]


# The person's
# message held TWO tables in one attached block, invoices and then purchase orders. gave a File argument taken from the
# message only the longest table, so the tool's purchase orders were missing in 9 of 10 failed cases. Each table of a message is
# now a file of its own, named by the file name or heading given above it (or `message#<n>`); `message` alone keeps every table.
RECONCILE = {**MANIFEST, 'name': 'reconcile', 'purpose': 'Check invoice lines against purchase orders'}
RECONCILE_CODE = ('import csv\nimport io\n\n\n'
                  "def reconcile(invoices: File = '', purchase_orders: File = '', source: File = '') -> dict:\n"
                  '    """The rows of each export, or the headers found in one paste of both."""\n'
                  '    def table(text):\n'
                  '        rows = list(csv.reader(io.StringIO(text)))\n'
                  '        return {"header": rows[0][0], "rows": len(rows) - 1} if rows else None\n'
                  '    return {"invoices": table(invoices), "purchase_orders": table(purchase_orders),\n'
                  '            "headers": [line.split(",")[0] for line in source.splitlines()\n'
                  '                        if line.startswith(("invoice_no,", "po_number,"))]}\n')
INVOICES = ('invoice_no,invoice_date,supplier,po_number,item_code,description,qty,unit_price,line_total\n'
            'HD-7781,2026-11-23,Hartwell Dairy,PO-1041,MILK-WH,Whole milk 2L,60,1.45,87.00\n'
            'HD-7781,2026-11-23,Hartwell Dairy,PO-1041,MILK-OAT,Oat milk 1L,48,1.86,89.28\n'
            'MF-3302,2026-11-23,Millstone Flour,PO-1042,FLR-STR,Strong white flour 16kg,8,14.20,113.60')
ORDERS = ('po_number,supplier,item_code,description,qty_ordered,unit_price\n'
          'PO-1041,Hartwell Dairy,MILK-WH,Whole milk 2L,60,1.45\n'
          'PO-1042,Millstone Flour,FLR-STR,Strong white flour 16kg,6,14.20')
# the outside set's shape: the request, then the attached file with both exports under their headings
HO03 = ("Here are this week's invoices and our open POs. Please check them and list the mismatches.\n\n<attached file>\n"
        'Supplier invoices received 23 to 25 November 2026, and our open purchase orders.\n\n'
        f'=== invoice lines (invoices.csv) ===\n{INVOICES}\n\n=== purchase orders (purchase-orders.csv) ===\n{ORDERS}\n'
        '</attached file>')
# two tables under one name: which is meant cannot be known
TWINS = f'Last week (export.csv):\n{INVOICES}\n\nThis week (export.csv):\n{INVOICES}\n\nCompare them please.'
SINGLE = f'Only the invoices this time:\n{INVOICES}\nThanks'


def _stage_reconcile(root):
    declaration = custom_tools.declaration_of(RECONCILE, RECONCILE_CODE, HASH)
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])


def _record(text, message, lines):
    block = '\n'.join(message.split('\n')[lines[0] - 1:lines[1]])
    assert block == text
    return hashlib.sha256(block.encode('utf-8')).hexdigest()


@pytest.mark.postgres
def test_each_table_of_a_message_reaches_its_own_file_argument_and_none_is_dropped(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('message-tables')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    _stage_reconcile(root)
    model = CensusTransport('anthropic', [
        # ho03: each argument by the file name its heading gives
        ToolCall('reconcile', {'invoices': 'invoices.csv', 'purchase_orders': 'purchase-orders.csv'}),
        # one reference for two arguments when the message holds two tables: refused, naming the tables
        ToolCall('reconcile', {'invoices': 'message', 'purchase_orders': 'message'}),
        # `message` alone: every table reaches the tool (a tool that splits one paste itself)
        ToolCall('reconcile', {'source': 'message'}),
        # by position, and by the heading's words
        ToolCall('reconcile', {'invoices': 'message#1', 'purchase_orders': 'Purchase orders'}),
        Text('Done.'),
        # two tables under one name: refused, naming both, never one of them
        ToolCall('reconcile', {'invoices': 'export.csv'}), Text('Which one?'),
        # one table among words: unchanged
        ToolCall('reconcile', {'invoices': 'message'}), Text('Done.')])
    seen = {}

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   products=ProductServices(tmp_path / 'workspaces')) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    for key, session, text in (('ho03', 'ho03', HO03), ('twins', 'twins', TWINS), ('single', 'single', SINGLE)):
                        started = await client.post(f'/api/sessions/{session}/runs', headers=ALICE,
                                                    json={'input': text, 'request_key': key, 'attachment_refs': []})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                        seen[key] = json.loads(model.requests[-1].body)
    on_the_host(root, scenario())
    named, both, whole, placed = _results(seen['ho03'])
    assert named.get('result') == {'invoices': {'header': 'invoice_no', 'rows': 3},
                                   'purchase_orders': {'header': 'po_number', 'rows': 2}, 'headers': []}, named
    assert named['files'] == [
        {'input': 'invoices', 'name': 'invoices.csv', 'source': 'message', 'ref': 'message#1',
         'sha256': _record(INVOICES, HO03, [7, 10]), 'bytes': len(INVOICES), 'lines': [7, 10]},
        {'input': 'purchase_orders', 'name': 'purchase-orders.csv', 'source': 'message', 'ref': 'message#2',
         'sha256': _record(ORDERS, HO03, [13, 15]), 'bytes': len(ORDERS), 'lines': [13, 15]}]
    assert both['error'] == 'file_not_in_conversation', both
    assert 'invoices.csv' in both['message'] and 'purchase-orders.csv' in both['message'], both['message']
    assert 'result' not in both
    assert whole.get('result', {}).get('headers') == ['invoice_no', 'po_number'], whole
    assert 'lines' not in whole['files'][0], 'the whole message, every table in it'
    assert placed.get('result') == named['result'], placed
    [twins] = _results(seen['twins'])
    assert twins['error'] == 'file_not_in_conversation' and 'result' not in twins, twins
    assert 'message#1' in twins['message'] and 'message#2' in twins['message'], twins['message']
    [single] = _results(seen['single'])
    assert single.get('result', {}).get('invoices') == {'header': 'invoice_no', 'rows': 3}, single
    assert single['files'][0]['lines'] == [2, 5]


def test_the_tables_of_a_message_are_found_with_the_names_given_above_them():
    from agentogami.kernel.dispatch.conversation_files import message_tables
    tables = message_tables(HO03)
    assert [(table.text, table.first, table.last) for table in tables] == [(INVOICES, 7, 10), (ORDERS, 13, 15)]
    assert [table.names for table in tables] == [('invoices.csv', 'invoice lines'), ('purchase-orders.csv', 'purchase orders')]
    # the case writer's shape: a heading with no file name
    plain = message_tables(f'Check these.\n\nInvoice lines:\n{INVOICES}\n\nOpen purchase orders:\n{ORDERS}')
    assert [table.names for table in plain] == [('Invoice lines',), ('Open purchase orders',)]
    # no heading at all: the position is the only name
    bare = message_tables(f'{INVOICES}\n\n{ORDERS}')
    assert [(table.first, table.last, table.names) for table in bare] == [(1, 4, ()), (6, 8, ())]
    # 's single table, and none
    assert len(message_tables(SINGLE)) == 1 and message_tables('Please send the report.') == []


# 's regression (hold-out re-run 2026-12-02, ho03 on the old brain): its tool `reconcile_invoices(message: File)` splits both
# CSV sections of one paste itself, skipping the heading lines it knows. gave `message` the WHOLE message while it held
# several tables, so the line after the purchase orders ('</attached file>') reached it as a data row and every reconciliation
# case stopped ("purchase-order data row 14 has one field instead of six"). Now `message` gives every table, each under the line
# that names it, in order, without the words around them.
SPLITTER = {**MANIFEST, 'name': 'reconcile_invoices', 'purpose': 'Check invoice lines against purchase orders in one paste'}
SPLITTER_CODE = (
    'import csv\n\n\n'
    'def reconcile_invoices(message: File) -> dict:\n'
    '    """Both exports of one paste, split at their headers; a heading line it knows is skipped."""\n'
    "    ih = 'invoice_no,invoice_date,supplier,po_number,item_code,description,qty,unit_price,line_total'.split(',')\n"
    "    ph = 'po_number,supplier,item_code,description,qty_ordered,unit_price'.split(',')\n"
    "    known = ('invoice lines (invoices.csv)', 'purchase orders (purchase-orders.csv)')\n"
    "    sections, current = {'invoice': [], 'po': []}, ''\n"
    '    for row in csv.reader(message.splitlines()):\n'
    '        row = [s.strip() for s in row]\n'
    '        if row in (ih, ph):\n'
    "            current = 'invoice' if row == ih else 'po'\n"
    '            continue\n'
    '        if not any(row) or not current:\n'
    '            continue\n'
    "        if len(row) == 1 and row[0].lower().strip(' =') in known:\n"
    '            continue\n'
    "        columns = ih if current == 'invoice' else ph\n"
    '        if len(row) != len(columns):\n'
    "            return {'error': f'{current} data row {len(sections[current]) + 1} has {len(row)} fields'}\n"
    '        sections[current].append(dict(zip(columns, row)))\n'
    "    return {'invoices': len(sections['invoice']), 'purchase_orders': len(sections['po'])}\n")


def test_message_gives_a_several_table_message_as_its_tables_under_their_headings_without_the_words():
    from agentogami.kernel.dispatch.conversation_files import message_file
    found = message_file('message', HO03)
    assert found.text == (f'=== invoice lines (invoices.csv) ===\n{INVOICES}\n\n'
                          f'=== purchase orders (purchase-orders.csv) ===\n{ORDERS}')
    assert found.lines is None and len(found.tables) == 2
    # no heading at all: the tables alone, in order
    assert message_file('message', f'Please compare:\n\n{INVOICES}\n\n{ORDERS}\n\nThanks!').text == (
        f'Please compare:\n{INVOICES}\n\n{ORDERS}')
    # one table among words, and none: and unchanged
    assert message_file('message', SINGLE).text == INVOICES
    assert message_file('message', 'Send the report.').text == 'Send the report.'


@pytest.mark.postgres
def test_a_tool_that_splits_one_paste_itself_gets_every_table_and_no_trailing_words(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('message-splitter')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    declaration = custom_tools.declaration_of(SPLITTER, SPLITTER_CODE, HASH)
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    model = CensusTransport('anthropic', [ToolCall('reconcile_invoices', {'message': 'message'}), Text('Done.')])
    seen = {}

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   products=ProductServices(tmp_path / 'workspaces')) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    started = await client.post('/api/sessions/ho03/runs', headers=ALICE,
                                                json={'input': HO03, 'request_key': 'ho03-old', 'attachment_refs': []})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('ho03-old', 1)
                    await kernel.runtime.execute(lease)
                    seen['body'] = json.loads(model.requests[-1].body)
    on_the_host(root, scenario())
    [result] = _results(seen['body'])
    assert result.get('result') == {'invoices': 3, 'purchase_orders': 2}, result
    [record] = result['files']
    assert record['name'] == 'message' and 'lines' not in record
    assert record['tables'] == [{'ref': 'message#1', 'name': 'invoices.csv', 'lines': [6, 10]},
                                {'ref': 'message#2', 'name': 'purchase-orders.csv', 'lines': [12, 15]}], record
