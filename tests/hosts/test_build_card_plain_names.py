"""The build card names every action, read and connection as a person does: by the short description the connection's own document gives
it, else by its id in words, and the same way in every part of the card. A connection that changed is one change, not one added and one
removed. No live model, no network."""
import json

import pytest

from agentogami.adapters.http import recipe, spec_import
from agentogami.hosts import build_checks as bc
from agentogami.hosts.buildspec_destination import build_changes
from test_verify_bound_reads import _add, _for

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
TOOLS = ('get_health', 'get_task_project', 'get_open_tasks', 'desk_file_sample_task')
ANSWER = {'said': 'File the sample tasks at once'}


def tasks(*, title='Task desk', runs=None, summary='File a sample task', keep=None, without=()):
    """A task API: a lookup by a number, a list, and one action."""
    number = {'name': 'taskNumber', 'in': 'path', 'required': True, 'schema': {'type': 'string'}}
    document = {'openapi': '3.0.3', 'info': {'title': title}, 'servers': [{'url': 'https://api.example.com/v1'}], 'paths': {
        '/health': {'get': {'operationId': 'getHealth'}},
        '/tasks/{taskNumber}/project': {'get': {'operationId': 'getTaskProject', 'parameters': [number]}},
        '/tasks': {'get': {'operationId': 'getOpenTasks', 'summary': 'The open tasks.'},
                   'post': {'operationId': 'deskFileSampleTask', **({'summary': summary} if summary else {})}}}}
    declared = recipe.declaration_of(spec_import.from_openapi(json.dumps(document)), name='desk_demo', owner=OWNER,
                                    probe='get_health',
                                    operations=[name for name in TOOLS if name not in without])
    for tool in declared['tools']:
        if tool['name'] == 'desk_file_sample_task' and runs is not None:
            tool['runs'] = {'at_once': runs, **ANSWER}
        if tool['name'] == 'get_open_tasks' and keep:
            tool['keep'] = keep
    return declared


@pytest.mark.parametrize('name, words', [
    ('get_task_project', 'get task project'), ('userId', 'user id'), ('order.deliveryDate', 'order delivery date'), ('SKU', 'SKU'),
    ('taskURL', 'task URL'), ('search-docs', 'search docs'), ('stock', 'stock'), ('_', '_')])
def test_an_identifier_is_said_in_words(name, words):
    assert bc.humanised(name) == words


def test_an_action_and_a_read_are_named_by_their_description_and_else_by_their_id_in_words(tmp_path):
    manifest = _for('customer', [_add(tmp_path, tasks())])
    names = bc.tool_names(manifest, tmp_path)
    assert names == {'desk_file_sample_task': 'File a sample task', 'get_open_tasks': 'The open tasks'}, 'one name for the whole card'
    assert [item['name'] for item in bc.card_actions(manifest, tmp_path, 'customer')] == ['File a sample task']
    assert bc.visitor_lines(manifest, tmp_path)['team'][:1] == ['health']
    bare = _for('customer', [_add(tmp_path, tasks(summary=None))])
    assert [item['name'] for item in bc.card_actions(bare, tmp_path, 'customer')] == ['desk file sample task']


LONG = 'Simulate deletion of one matching sample task only after the business owner confirms; no changes persist'


@pytest.mark.parametrize('summary, name', [
    ('Files a task. ' * 12, 'Files a task'),
    ('File one sample task, e.g. for a demo; the desk keeps nothing of it and tells nobody that it was there at all.', 'File one sample task, e.g. for a demo'),
    (LONG, 'Simulate deletion of one matching sample task only after the business owner…'),
    ('示例任务' * 30, '示例任务' * 19 + '示例任' + '…')])
def test_a_long_description_still_names_its_action_in_every_section(tmp_path, summary, name):
    """A longer description (such as one a change of mind added to) turned the action's name back into its id on the whole card."""
    manifest = _for('customer', [_add(tmp_path, tasks(summary=summary))])
    assert bc.tool_names(manifest, tmp_path)['desk_file_sample_task'] == name and len(name) <= bc.NAME_CHARS
    assert [item['name'] for item in bc.card_actions(manifest, tmp_path, 'customer')] == [name]


def test_a_change_of_a_connection_says_the_action_by_the_start_of_its_long_description(tmp_path):
    before = _for('customer', [_add(tmp_path, tasks(summary='Delete a sample task', runs=True))])
    after = _for('customer', [_add(tmp_path, tasks(summary=LONG, runs=False))])
    [change] = bc.connection_changes(before, after, tmp_path)
    assert change['asks'] == ['Simulate deletion of one matching sample task only after the business owner…']


@pytest.mark.parametrize('summary', ['The open tasks', 'The open tasks. Files one more too, whatever the desk already holds of the same person at that time.'])
def test_a_description_two_tools_share_names_neither(tmp_path, summary):
    names = bc.tool_names(_for('customer', [_add(tmp_path, tasks(summary=summary))]), tmp_path)
    assert 'desk_file_sample_task' not in names


@pytest.mark.parametrize('name, by, record', [
    ('get_task_project', 'task_number', 'task'), ('get_task_project', 'taskNumber', 'task'), ('find_order', 'number', 'order'),
    ('find_customer', 'phone_number', 'customer'), ('get_order_status', 'order_id', 'order'), ('find_invoice', 'email', 'invoice')])
def test_a_lookup_is_said_as_the_record_its_detail_identifies(name, by, record):
    """"Anyone who has the task number of one task can see": the noun is the record's, never the name of the action that reads it."""
    assert bc._record(name, by) == record


def test_the_fields_a_read_gives_are_said_in_words(tmp_path):
    manifest = _for('customer', [_add(tmp_path, tasks(keep=['id', 'userId', 'project.dueDate']))])
    shows = bc.visitor_lines(manifest, tmp_path)['shows']
    assert shows == [{'name': 'The open tasks', 'fields': ['id', 'user id', 'due date']}]


def test_each_line_of_what_was_tried_carries_the_connections_own_title(tmp_path):
    items = [bc._item('connector', 'desk_demo', operation='get_open_tasks', title='Task desk', reason='changes_data')]
    assert bc.card_checks(items)['items'][0]['title'] == 'Task desk'


def test_every_kind_of_connection_a_build_reaches_is_listed_with_its_host_with_or_without_a_key(tmp_path):
    from agentogami import client_mcp
    from test_kept_query_visitor import BINDING, query
    from agentogami.adapters.sql.kept import _candidate
    declared = [client_mcp.declaration_of(name=name, url=f'https://{name}.example.com/mcp', owner=OWNER, auth_kind=kind)
                for name, kind in (('docs', 'none'), ('desk', 'bearer'))]
    for item in declared:
        path = tmp_path / 'src' / client_mcp.module_name(item)
        path.mkdir(parents=True)
        (path / '__init__.py').write_text(client_mcp.source_of(item), encoding='utf-8')
    kept = [{**_candidate(BINDING, query(name=name)), 'module': name} for name in ('my_plan', 'my_seats')]
    manifest = _for('customer', [_add(tmp_path, tasks()), *map(client_mcp.module_name, declared), 'agentogami_conn_' + '0' * 64],
                    kept_queries=kept)
    assert bc.reached(manifest, tmp_path) == [
        {'name': 'Task desk', 'host': 'api.example.com', 'keys': []}, {'name': 'docs', 'host': 'docs.example.com', 'keys': []},
        {'name': 'desk', 'host': 'desk.example.com', 'keys': ['mcp_desk_key']},
        {'name': None, 'host': 'db.example-client.test', 'keys': ['shop_db']}], 'a part that cannot be read hides no other'
    assert bc.reached({'spec': {}}, tmp_path) == []


# what a new build changes -----------------------------------------------------------------------------------------------------------

def changed(before, after, root):
    at_once = [item['name'] for item in bc.card_actions(after, root, 'customer') if item['runs'] == 'at_once']
    return build_changes(before, after, (bc.at_once_before(before, root, bc.tool_names(after, root)), at_once),
                         bc.connection_changes(before, after, root))


def test_an_action_that_now_goes_through_at_once_is_one_change_of_its_connection(tmp_path):
    before, after = (_for('customer', [_add(tmp_path, tasks(runs=runs))]) for runs in (False, True))
    [connections] = [item for item in changed(before, after, tmp_path) if item['field'] == 'connections']
    assert connections['changed'] == [{'name': 'Task desk', 'at_once': ['File a sample task']}]
    [back] = [item for item in changed(after, before, tmp_path) if item['field'] == 'connections']
    assert back['changed'] == [{'name': 'Task desk', 'asks': ['File a sample task']}]


def test_a_change_the_card_cannot_name_still_says_that_the_connection_changed(tmp_path):
    before, after = (_for('customer', [_add(tmp_path, tasks(keep=keep))]) for keep in (['id'], ['id', 'title']))
    assert bc.connection_changes(before, after, tmp_path) == [{'name': 'Task desk'}]
    assert bc.connection_changes(before, before, tmp_path) == bc.connection_changes(None, after, tmp_path) == []


def test_a_connection_that_is_new_or_gone_is_no_change_inside_one(tmp_path):
    one, other = _add(tmp_path, tasks()), _add(tmp_path, tasks(title='Another desk'))
    assert bc.connection_changes(_for('customer', [one]), _for('customer', [other]), tmp_path) == []
    fewer = _add(tmp_path, tasks(without=('desk_file_sample_task', 'get_task_project')))
    assert bc.connection_changes(_for('customer', [one]), _for('customer', [fewer]), tmp_path) == [
        {'name': 'Task desk', 'removed': ['File a sample task', 'get task project']}]


def test_an_action_described_in_other_words_is_no_change_of_what_goes_through(tmp_path):
    before, after = (_for('customer', [_add(tmp_path, tasks(runs=True, summary=summary))]) for summary in ('File a task', 'Put a task in'))
    assert not [item for item in changed(before, after, tmp_path) if item['field'] == 'at_once']


def test_the_self_tests_ceiling_is_a_change_only_when_the_card_is_for_it():
    """The platform sizes it from the number of test cases, so it moves a little with any build; the card says it in its own section."""
    build = lambda amount, text: {'spec': {'instructions': text}, 'self_test_cap': {'amount': amount, 'currency': 'USD'}}   # noqa: E731
    assert [item['field'] for item in build_changes(build(34_110_000, 'a'), build(37_570_000, 'b'))] == ['instructions']
    assert build_changes(build(34_110_000, 'a'), build(37_570_000, 'a')) == [
        {'field': 'self_test_cap', 'from': 'USD 34.11', 'to': 'USD 37.57'}]
