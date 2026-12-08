"""The agent as a folder of plain files, compiled by `load_agent` into the SAME typed draft
through the SAME validations a batch of `propose_agent_ops` passes.

Each round trip writes a small folder modelled on a baseline agent (the review-fixes baseline-cc folder: uc08 text-to-SQL with
an access list, uc09 a weekly report with one pure tool, uc22 follow-up emails with two pinned documents), loads it, and compares the
draft with what the equivalent operation batch produces today on another workspace. The attacks: what a batch is refused today is
refused through the folder too, and the refusal is recorded (a counted fix cycle in the draft's ledger) where today's is. The
deployment's validation is a fake except in the test, which uses the real composer. No model, no network, no database.
"""
import json
from types import SimpleNamespace

import pytest

from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.custom_tools import module_for
from agentogami.hosts.pure_tools import impurity
from brain import agent_folder
from brain import designer_ops as ops
from brain.build_destination import BrainBuildDestination
from brain.designer_destination import BrainDesignerDestination
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

MODEL = ('m:main', 1000)
INDEX = 'client-knowledge-m3'
RULES, PLAYBOOK, CATALOGUE = 'a' * 64, 'b' * 64, 'c' * 64
GOAL = 'Write the weekly sales report for the two managers'
STAFF = 'Only our two managers will read the report.'


def facts(kind='document', tokens=900, sha='d'):
    return {'kind': kind, 'chars': tokens * 4, 'chunks': 3, 'sha256': sha * 64, 'pin_tokens': tokens}


KNOWLEDGE = ((INDEX, RULES, 'Campaign rules.md', facts(sha='1')), (INDEX, PLAYBOOK, 'Email playbook.md', facts(sha='2')),
             (INDEX, CATALOGUE, 'Catalogue.pdf', facts(tokens=60_000, sha='3')))
QUERY = 'agentogami_kept_' + 'e' * 64


class Rig:
    """One workspace's designer destination, as the host builds it (the batch engine, the custom tool registrar and the purity
    check), with a fake deployment validation unless one is given."""

    def __init__(self, products, store, wid, actor, validate=lambda spec: [], tool_modules=(QUERY,)):
        self.products, self.store, self.wid, self.actor = products, store, wid, actor
        bound = BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid, principal=actor, budget_ceiling=1.0)
        self.destination = BrainDesignerDestination(bound, defaults=ops.Defaults(embedding_model='m:embed',
            tool_modules=tool_modules), validate=validate, base_model=MODEL, engine=engine, registrar=module_for, purity=impurity)
        self.store.write_file(wid, 'needs/user-needs.md', f'- [S1] {GOAL}\n', authority='brain')

    def action(self, key, tool='load_agent'):
        prepared = SimpleNamespace(tool=tool, tool_version='1', resource_key=self.destination.resource(),
                                   preconditions=self.destination.preconditions())
        return SimpleNamespace(prepared=prepared, idempotency_key=key)

    def load(self, key, files, *, said=(GOAL,), queries=None, query_findings=()):
        outcome = self.destination.load_folder(self.action(key), files, task='task_wb', user_texts=said, knowledge=KNOWLEDGE,
                                               queries=queries, query_findings=query_findings)
        return json.loads(outcome.model_result)

    def batch(self, key, *items, said=(GOAL,)):
        request = ops.OpsRequest.model_validate({'ops': list(items)})
        action = self.action(key, tool='propose_agent_ops')
        action.prepared.model_dump = lambda mode='json': {'args': request.model_dump(mode='json')}
        return json.loads(self.destination.execute(action, user_texts=said, knowledge=KNOWLEDGE).model_result)

    def draft(self):
        return self.destination.read()

    def passed(self, name, version, module):
        """The engine's record of a passing test_scaffold run (hosts/scaffold_execution writes it; the brain cannot)."""
        self.store.record_event(self.wid, 'sandbox_tests_passed', {'tool': name, 'version': version, 'module': module})


@pytest.fixture
def rigs(owned):
    products, store, wid, alice = owned
    other = products.create(alice)
    return Rig(products, store, wid, alice), Rig(products, products.owned(alice, other), other, alice)


def page(file):
    return {'kind': 'page', 'text': f'work/agent/{file}'}


def same_spec(a, b):
    """The two drafts' specs, equal up to the workspace-derived name."""
    left, right = dict(a.spec), dict(b.spec)
    left.pop('name'), right.pop('name')
    return left == right


# uc08: text-to-SQL for the team, reading the client's database through an approved list ------------------------------------
UC08 = {'agent.yaml': 'name: Brindle & Oak sales questions\naudience: internal\nquotes:\n  audience: "Only our two managers will '
                      'read the report."\n',
        'instructions.md': 'Answer the managers\' questions about sales with SQL over the approved tables.\n',
        'access.yaml': 'connection: brindle-db\nqueries:\n  run_sql:\n    tables:\n      public.orders: [order_id, total_gbp]\n'}


def test_uc08_a_text_to_sql_folder_loads_into_the_draft_its_operation_batch_makes(rigs):
    folder, batch = rigs
    loaded = folder.load('k1', UC08, said=(GOAL, STAFF), queries={'run_sql': QUERY})
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    assert loaded['spec_hash'] == 'sha256:' + folder.draft().spec_hash, 'the hash brain.build_agent takes'
    made = batch.batch('b1',
        {'op': 'set_audience', 'audience': 'internal', 'evidence': {'kind': 'client_words', 'text': STAFF}},
        {'op': 'set_purpose', 'text': UC08['instructions.md'].strip(), 'evidence': page('instructions.md')},
        {'op': 'set_tool', 'module': QUERY, 'evidence': page('access.yaml')},
        {'op': 'record_setting', 'setting': 'name', 'value': 'Brindle & Oak sales questions', 'evidence': page('agent.yaml')},
        said=(GOAL, STAFF))
    assert made['ok'] is True, made
    assert same_spec(folder.draft(), batch.draft())
    assert ops.design_audience(folder.draft()) == ('internal', STAFF) and ops.design_name(folder.draft()) == 'Brindle & Oak sales questions'


def test_access_yaml_becomes_the_arguments_propose_named_query_takes():
    from brain.named_query_tools import NamedQueryArgs
    folder, found = agent_folder.parse(UC08)
    assert found == []
    [args] = folder.access['queries'].values()
    assert NamedQueryArgs.model_validate(args).model_dump(exclude_defaults=True) == {
        'credential': 'brindle-db', 'name': 'run_sql', 'tables': {'public.orders': ['order_id', 'total_gbp']}}


# uc09: a weekly report with one pure tool -------------------------------------------------------------------------------------
TOOL = '''import csv


def weekly_figures(csv_text: str) -> dict:
    """Total revenue of a weekly CSV export, to the penny."""
    rows = list(csv.DictReader(csv_text.splitlines()))
    if not rows or 'revenue_gbp' not in rows[0]:
        raise ValueError('the export has no revenue_gbp column')
    return {'revenue_gbp': round(sum(float(row['revenue_gbp']) for row in rows), 2)}
'''
TOOL_TESTS = '''def test_sums_the_revenue():
    assert weekly_figures('revenue_gbp\\n1.5\\n2.25\\n') == {'revenue_gbp': 3.75}


def test_rejects_an_export_without_revenue():
    try:
        weekly_figures('orders\\n3\\n')
    except ValueError:
        return
    raise AssertionError('no refusal')
'''
UC09 = {'agent.yaml': 'name: Harbourside weekly report\ncapabilities: [memory]\nassumed:\n  - A week starts on Monday.\n',
        'instructions.md': 'Write the weekly report from the CSV the manager pastes. Call weekly_figures for every number.\n',
        'tools/weekly_figures.py': TOOL, 'tools/weekly_figures_test.py': TOOL_TESTS}


def test_uc09_a_pure_tool_waits_for_its_test_while_the_rest_loads_then_switches_on(rigs):
    folder, batch = rigs
    first = folder.load('k1', UC09)
    [waiting] = first['findings']
    assert first['ok'] is False and waiting['test_scaffold'] == [{'task': 'task_wb', 'name': 'weekly_figures', 'version': 1}]
    assert 'test_scaffold(task="task_wb", name="weekly_figures", version=1)' in waiting['fix']
    draft = folder.draft()
    assert draft.spec['capabilities'] == {'memory': {}} and draft.spec['tools']['modules'] == [], 'the rest landed, not the tool'
    assert folder.store.read_file(folder.wid, 'tools/weekly_figures/v1/tool.py') == TOOL, 'scaffolded as propose_domain_tool does'
    module = module_for(agent_folder.tool_manifest('weekly_figures', 1, 'Total revenue of a weekly CSV export, to the penny.'),
                        TOOL, __import__('brain.ext.scaffold', fromlist=['x']).approval_hash(folder.store, folder.wid,
                                                                                               'weekly_figures', 1))
    assert folder.load('k2', UC09)['findings'] == [waiting], 'still waiting: nothing but the engine registers a tool'
    folder.passed('weekly_figures', 1, module)
    second = folder.load('k3', UC09)
    assert second['ok'] is True and second['findings'] == [] and folder.draft().spec['tools']['modules'] == [module]
    batch.store.record_event(batch.wid, 'sandbox_tests_passed', {'tool': 'weekly_figures', 'version': 1, 'module': module})
    batch.destination.defaults = ops.Defaults(embedding_model='m:embed', tool_modules=(module,))
    made = batch.batch('b1',
        {'op': 'set_purpose', 'text': UC09['instructions.md'].strip(), 'evidence': page('instructions.md')},
        {'op': 'add_capability', 'capability': 'memory', 'config': {}, 'evidence': page('agent.yaml')},
        {'op': 'set_tool', 'module': module, 'evidence': page('tools/weekly_figures.py')},
        {'op': 'record_setting', 'setting': 'name', 'value': 'Harbourside weekly report', 'evidence': page('agent.yaml')},
        {'op': 'record_setting', 'setting': 'assumed', 'value': 'A week starts on Monday.', 'evidence': page('agent.yaml')})
    assert made['ok'] is True, made
    assert same_spec(folder.draft(), batch.draft())
    assert ops.design_assumptions(folder.draft()) == ('A week starts on Monday.',)


# uc22: follow-up emails carrying two short documents whole -------------------------------------------------------------------
UC22 = {'agent.yaml': 'name: Hollin & Reeve follow-ups\nknowledge:\n  pinned: [Campaign rules.md, Email playbook.md]\n',
        'instructions.md': 'Draft one follow-up email per lead, by the campaign rules and the playbook.\n'}


def test_uc22_two_pinned_documents_load_into_the_draft_their_add_knowledge_makes(rigs):
    folder, batch = rigs
    loaded = folder.load('k1', UC22)
    assert loaded['ok'] is True, loaded
    made = batch.batch('b1',
        {'op': 'set_purpose', 'text': UC22['instructions.md'].strip(), 'evidence': page('instructions.md')},
        {'op': 'add_knowledge', 'index': INDEX, 'sources': ['Campaign rules.md', 'Email playbook.md'],
         'pinned': ['Campaign rules.md', 'Email playbook.md'], 'evidence': page('agent.yaml')},
        {'op': 'record_setting', 'setting': 'name', 'value': 'Hollin & Reeve follow-ups', 'evidence': page('agent.yaml')})
    assert made['ok'] is True, made
    assert same_spec(folder.draft(), batch.draft())
    assert folder.draft().spec['capabilities']['retrieval']['pinned'] == [{'source': RULES, 'sha256': '1' * 64},
                                                                           {'source': PLAYBOOK, 'sha256': '2' * 64}]


# idempotence and removal --------------------------------------------------------------------------------------------------------
def test_loading_an_unchanged_folder_changes_nothing_and_says_so(rigs):
    folder, _ = rigs
    folder.load('k1', UC22)
    before = folder.destination._read_text()
    again = folder.load('k2', UC22)
    assert again['ok'] is True and again.get('unchanged') is True and 'Nothing changed' in again['summary']
    assert folder.destination._read_text() == before and again['spec_hash'] == 'sha256:' + folder.draft().spec_hash


def test_a_part_removed_from_the_folder_is_removed_from_the_draft(rigs):
    folder, _ = rigs
    folder.load('k1', {**UC08, 'agent.yaml': UC08['agent.yaml'] + 'capabilities: [memory, web]\n'}, said=(GOAL, STAFF),
                queries={'run_sql': QUERY})
    assert set(folder.draft().spec['capabilities']) == {'memory', 'web'} and folder.draft().spec['tools']['modules'] == [QUERY]
    trimmed = {key: value for key, value in UC08.items() if key != 'access.yaml'}
    loaded = folder.load('k2', {**trimmed, 'agent.yaml': UC08['agent.yaml'] + 'capabilities: [web]\n'}, said=(GOAL, STAFF))
    assert loaded['ok'] is True, loaded
    assert set(folder.draft().spec['capabilities']) == {'web'} and folder.draft().spec['tools']['modules'] == []


def test_a_client_document_leaves_the_draft_only_on_the_clients_own_words_naming_it(rigs):
    folder, _ = rigs
    folder.load('k1', UC22)
    one = {**UC22, 'agent.yaml': 'name: Hollin & Reeve follow-ups\nknowledge:\n  pinned: [Campaign rules.md]\n'}
    refused = folder.load('k2', one)
    assert refused['ok'] is False and refused['failed_cycles'] == 1, 'refused and counted, as the batch is today'
    assert any(item.get('rule') == 'client-document' and 'Email playbook.md' in item['problem'] for item in refused['findings'])
    words = 'Please drop the email playbook, it is out of date.'
    with_quote = {**one, 'agent.yaml': one['agent.yaml'] + f'quotes:\n  knowledge: "{words}"\n'}
    landed = folder.load('k3', with_quote, said=(GOAL, words))
    assert landed['ok'] is True, landed
    assert folder.draft().spec['capabilities']['retrieval']['sources'] == [RULES]


# the attacks: each refusal class still refuses, and is recorded where today's is ---------------------------------------------
def test_an_impure_tool_is_refused_by_name_and_nothing_is_written(rigs):
    folder, _ = rigs
    impure = TOOL.replace('import csv', 'import csv\nimport os')
    found = folder.load('k1', {**UC09, 'tools/weekly_figures.py': impure})
    assert found['ok'] is False and folder.draft() is None, 'nothing was saved'
    [problem] = [item for item in found['findings'] if item['file'] == 'work/agent/tools/weekly_figures.py']
    assert 'not pure' in problem['problem'] and 'os' in problem['problem']


def test_an_internal_audience_on_words_the_client_never_wrote_is_refused_and_counted(rigs):
    folder, _ = rigs
    loaded = folder.load('k1', UC08, said=(GOAL,), queries={'run_sql': QUERY})
    assert loaded['ok'] is False and loaded['failed_cycles'] == 1
    [problem] = [item for item in loaded['findings'] if item.get('rule') == 'evidence']
    assert problem['file'] == 'work/agent/agent.yaml' and problem['problem'].startswith('audience:')
    assert folder.draft().failed_cycles == 1 and 'audience' not in folder.draft().spec, 'the refusal is in the draft\'s ledger'
    # With no quote at all the folder is no longer refused; it loads for customers, and the reply says so (test_d755_*)
    missing = folder.load('k2', {**UC08, 'agent.yaml': 'audience: internal\n'}, said=(GOAL, STAFF), queries={'run_sql': QUERY})
    assert missing['ok'] is True and agent_folder.AUDIENCE_NOTE in missing['notes'] and 'audience' not in folder.draft().spec


def test_after_three_refused_loads_the_reply_states_the_reasons_and_the_next_good_load_lands(rigs):
    """at p14: three loads refused in a row bring the reasons side by side as a fact, never a block; the evidence check still
    refuses words the client never wrote, so the designer cannot approve its own audience."""
    folder, _ = rigs
    for number in (1, 2, 3):
        loaded = folder.load(f'k{number}', UC08, said=(GOAL,), queries={'run_sql': QUERY})
        assert loaded['ok'] is False and loaded['failed_cycles'] == number and 'ask_the_client' not in loaded
    fact = loaded['refused_in_a_row']
    assert fact['fact'].startswith('3 batches in a row were refused') and len(fact['reasons']) == 3
    assert all(batch and batch[0].startswith('evidence: ') for batch in fact['reasons'])
    landed = folder.load('k4', UC08, said=(GOAL, STAFF), queries={'run_sql': QUERY})
    assert landed['ok'] is True and folder.draft().failed_cycles == 0 and folder.draft().spec.get('audience') == 'internal'


def test_a_pinned_document_that_was_never_read_into_the_workspace_is_refused(rigs):
    folder, _ = rigs
    loaded = folder.load('k1', {**UC22, 'agent.yaml': 'knowledge:\n  pinned: [Campaign rules.md, Price list.pdf]\n'})
    assert loaded['ok'] is False
    assert any('Price list.pdf' in item['problem'] and 'not a knowledge source' in item['problem'] for item in loaded['findings'])
    assert 'retrieval' not in folder.draft().spec['capabilities']


def test_a_capability_the_deployment_cannot_build_is_refused_by_the_builds_own_check(owned):
    """The real composer of a deployment without the code sandbox, through the designer's validation."""
    from tests.hosts.test_code_sandbox_build import ROOT, _composer_without_the_code_sandbox
    from agentogami.hosts.brain_designer_tools import designer_hooks
    from agentogami.hosts.client import load_client
    routes = SimpleNamespace(bounded=lambda spec, **_: None, composer=_composer_without_the_code_sandbox())
    _defaults, validate, _base = designer_hooks(SimpleNamespace(routes=routes, client=load_client(ROOT / 'clients' / 'brain', 'dev')))
    products, store, wid, alice = owned
    rig = Rig(products, store, wid, alice, validate=validate)
    rig.destination.base_model = ('anthropic:claude-sonnet-4-6', 1000, 'USD', 0.5)   # the example deployment's own
    folder = {**UC08, 'agent.yaml': UC08['agent.yaml'] + 'capabilities: [code_sandbox]\n'}
    folder.pop('access.yaml')
    loaded = rig.load('k1', folder, said=(GOAL, STAFF))
    assert loaded['ok'] is False
    [problem] = [item for item in loaded["findings"] if item.get("rule") == "execute"]
    assert 'cannot run on this deployment' in problem['problem'] and rig.draft().failed_cycles == 1


def test_several_problems_of_a_folder_come_back_in_one_reply(rigs):
    folder, _ = rigs
    broken = {'agent.yaml': 'name: X\nmcp: {shop: {}}\naudence: internal\ncapabilities: [telepathy, memory]\nknowledge:\n'
                            '  pinned: [Price list.pdf]\n',
              'tools/weekly_figures.py': TOOL}
    loaded = folder.load('k1', broken)
    problems = ' | '.join(f"{item['file']}: {item['problem']}" for item in loaded['findings'])
    # An MCP server is a plugin now, so the key is pointed to plugins: (it was refused as outside the folder)
    for expected in ('mcp: a connector or an MCP server is a plugin of the agent', 'audence is not a key of agent.yaml',
                     'the folder has no instructions', 'the tool weekly_figures has no tests', 'telepathy', 'Price list.pdf'):
        assert expected in problems, (expected, problems)
    assert loaded['ok'] is False and folder.draft() is None, 'a malformed folder writes nothing and spends no fix cycle'
    assert any(item.get('line') == 2 for item in loaded['findings']), 'the line, where it is cheap'


# the reverse: an existing draft written out as its folder ---------------------------------------------------------------------
def test_an_existing_draft_written_as_a_folder_loads_back_unchanged(rigs):
    folder, batch = rigs
    made = batch.batch('b1',
        {'op': 'set_purpose', 'text': 'Draft follow-ups.', 'evidence': {'kind': 'client_words', 'text': GOAL}},
        {'op': 'set_audience', 'audience': 'internal', 'evidence': {'kind': 'client_words', 'text': STAFF}},
        {'op': 'add_capability', 'capability': 'memory', 'config': {}, 'evidence': page('agent.yaml')},
        {'op': 'add_knowledge', 'index': INDEX, 'sources': ['Campaign rules.md', 'Catalogue.pdf'], 'pinned': ['Campaign rules.md'],
         'evidence': page('agent.yaml')},
        {'op': 'record_setting', 'setting': 'assumed', 'value': 'Leads are in the UK.', 'evidence': page('agent.yaml')},
        said=(GOAL, STAFF))
    assert made['ok'] is True, made
    files = agent_folder.folder_files(batch.draft())
    assert set(files) == {'agent.yaml', 'instructions.md'}
    before = batch.destination._read_text()
    again = batch.load('k1', files, said=(GOAL, STAFF))
    assert again['ok'] is True and again.get('unchanged') is True, again
    assert batch.destination._read_text() == before


def test_a_draft_with_a_tested_tool_is_written_as_a_folder_with_that_tools_files_and_loads_back_unchanged(rigs):
    folder, _ = rigs
    folder.load('k1', UC09)
    from brain.ext.scaffold import approval_hash
    module = module_for(agent_folder.tool_manifest('weekly_figures', 1, 'Total revenue of a weekly CSV export, to the penny.'),
                        TOOL, approval_hash(folder.store, folder.wid, 'weekly_figures', 1))
    folder.passed('weekly_figures', 1, module)
    assert folder.load('k2', UC09)['ok'] is True
    files = folder.destination.folder_of(folder.draft())
    assert files['tools/weekly_figures.py'] == TOOL and files['tools/weekly_figures_test.py'] == TOOL_TESTS
    before = folder.destination._read_text()
    again = folder.load('k3', files)
    assert again['ok'] is True and again.get('unchanged') is True and folder.destination._read_text() == before
    changed = folder.load('k4', {**files, 'tools/weekly_figures.py': TOOL.replace('to the penny', 'to the pound')})
    [waiting] = changed['findings']
    assert waiting['test_scaffold'][0]['version'] == 2 and folder.draft().spec['tools']['modules'] == [module], \
        'the tested version stays on until the new one passes'


def test_each_access_query_goes_through_the_named_query_stager_and_its_refusal_comes_back_by_name():
    import asyncio
    from agentogami.hosts.brain_named_queries import QueryRefused
    from brain.load_agent_tool import _stage_queries
    staged = []

    async def stage(args):
        staged.append(args)
        if args['name'] == 'by_month':
            raise QueryRefused('That connection has not passed its read-only test. Test the connection first.')
        return {'module': QUERY, 'name': args['name'], 'version': 1, 'tool': args['name'], 'left_out': {'public.orders': ['email']},
                'profile': {'public.orders': {'total_gbp': {'nulls': 0.0, 'min': 1, 'max': 9}}, 'values': False}}
    files = {**UC08, 'access.yaml': UC08['access.yaml'] + '  by_month:\n    sql: SELECT 1 AS n WHERE %(m)s = %(m)s\n'
                                                          '    parameters: {m: str}\n    tenant_column: tenant_id\n'
                                                          '  bad:\n    sql: 7\n'}
    parsed, found = agent_folder.parse(files)
    assert found == []
    bound = SimpleNamespace(named_queries=SimpleNamespace(stage=stage))
    modules, problems, notes, profiles = asyncio.run(_stage_queries(bound, parsed, None))
    assert modules == {'run_sql': QUERY} and [args['name'] for args in staged] == ['run_sql', 'by_month']
    assert {item['problem'].split(':')[0] for item in problems} == {'queries.by_month', 'queries.bad.sql'}
    assert notes and 'email' in notes[0]
    # The stager's column profile, kept as propose_named_query keeps it (the host computed it; nothing is added here)
    assert profiles == {'queries.run_sql': {'public.orders': {'total_gbp': {'nulls': 0.0, 'min': 1, 'max': 9}}, 'values': False}}


def test_the_load_reply_carries_the_column_profile_of_each_access_list_with_its_note(rigs):
    from brain.designer_destination import PROFILE_NOTE
    folder, _ = rigs
    profile = {'public.orders': {'total_gbp': {'nulls': 0.0, 'min': 1, 'max': 9}}, 'values': False}
    outcome = folder.destination.load_folder(folder.action('k1'), UC08, task='task_wb', user_texts=(GOAL, STAFF),
                                             knowledge=KNOWLEDGE, queries={'run_sql': QUERY}, profiles={'queries.run_sql': profile})
    loaded = json.loads(outcome.model_result)
    assert loaded['ok'] is True and loaded['profile'] == {'queries.run_sql': profile} and loaded['profile_note'] == PROFILE_NOTE


def test_prompt_p13_offers_no_load_agent():
    import brain.kernel as kernel
    from brain import tool_text
    assert tool_text.PROMPT == 'p13' and 'load_agent' not in kernel.__all__ and not hasattr(kernel, 'load_agent')


def test_the_example_the_prompt_shows_is_a_folder_that_parses_whole():
    folder, found = agent_folder.parse({'agent.yaml': agent_folder.EXAMPLE, 'instructions.md': 'Write the report.'})
    assert found == [], found
    assert (folder.audience, folder.capabilities, folder.knowledge['pinned'], folder.assumed) == (
        'internal', {'memory': {}}, ['Reporting rules.md'], ('A week starts on Monday.',))
    assert len(agent_folder.EXAMPLE.splitlines()) <= 12
