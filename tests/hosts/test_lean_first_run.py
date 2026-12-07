"""The platform faults that blocked the first live run of the lean profile p14 (run lean-uc09-p14-a-r1, workspace
ws_9c01deaa83ef; the review-fixes live comparison, lean-trial-comparison.md). Each test replays the run's own shape:
the folder's files as the designer wrote them and the calls in the order of `brain/brain-tools.jsonl`. No model, no network.
"""
import pytest

from brain import agent_folder

INSTRUCTIONS = 'Write the weekly report from the CSV the manager pastes.\n'
AGENT = 'name: Harbourside weekly sales report\ncapabilities: []\n'


def _access_findings(text):
    _, found = agent_folder.parse({'agent.yaml': AGENT, 'instructions.md': INSTRUCTIONS, 'access.yaml': text})
    return [item for item in found if item['file'] == 'work/agent/access.yaml']


# 1 (a): an agent with no database loads whatever access.yaml says "nothing" -------------------------------------------------
@pytest.mark.parametrize('text', [
    'queries: []\n',                                                                       # seq 27
    '# This agent reads no database: the export is pasted or attached in the chat.\n',     # seq 50
    '',                                                                                    # seq 63
    'queries: {}\n',                                                                       # seq 79
])
def test_an_access_yaml_that_holds_no_connection_and_no_queries_means_no_database_and_loads(text):
    folder, found = agent_folder.parse({'agent.yaml': AGENT, 'instructions.md': INSTRUCTIONS, 'access.yaml': text})
    assert found == [] and folder.access is None


@pytest.mark.parametrize('text, problem', [
    ('tables: []\n', 'tables is not a key of access.yaml'),                                # seq 101: a real mistake
    ('queries:\n  unused:\n    sql: SELECT 1\n    parameters: {}\n', 'queries.unused names no connection'),   # seq 95
    ('connection: none\nqueries: {}\n', 'a connection but no queries'),                    # seq 121
])
def test_a_real_mistake_in_access_yaml_still_gets_its_finding(text, problem):
    found = _access_findings(text)
    assert found and any(problem in item['problem'] for item in found), found


# 2: every finding of access.yaml names the file, what is wrong, and a correct way to write it --------------------------------
def test_the_unknown_key_finding_shows_where_tables_belong_and_that_no_database_needs_no_file():
    [found] = _access_findings('tables: []\n')
    fix = found['fix']
    assert 'queries:' in fix and '    tables:' in fix, 'tables go under one named query, and the fix shows that shape'
    assert '    sql:' in fix and 'parameters:' in fix
    assert 'reads no database' in fix, 'the other valid shape: an agent without a database'
    # the shape the fix shows is itself a folder that parses whole (with the connection ref filled in)
    shown = fix[fix.index('connection:'):].split('\n\n')[0].replace('<the ref the database card returned>', 'shop-db')
    folder, rest = agent_folder.parse({'agent.yaml': AGENT, 'instructions.md': INSTRUCTIONS, 'access.yaml': shown})
    assert rest == [] and set(folder.access['queries']) == {'weekly_sales', 'team_sql'}, (shown, rest)


def test_no_access_finding_tells_the_designer_to_write_a_top_level_tables_key():
    for text in ('connection: shop-db\n', 'connection: none\nqueries: {}\n', 'queries:\n  a: 3\n', 'queries:\n  a:\n    nope: 1\n',
                 'queries:\n  unused:\n    sql: SELECT 1\n'):
        for item in _access_findings(text):
            assert 'or its tables' not in item['fix'], item
            assert item['fix'].strip() and item['problem'].strip()


# 3: the repeated-call guard keys a tool that reads the workbench on what the workbench holds --------------------------------
import asyncio  # noqa: E402
import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from agentogami.api import NEVER, EffectClass, ToolSpec, tool  # noqa: E402
from agentogami.contracts import OutcomeKind, Principal, PrincipalKind, ToolOutcome  # noqa: E402
from agentogami.hosts import attempts as host_attempts  # noqa: E402
from agentogami.hosts.product import ProductServices  # noqa: E402
from brain import guards  # noqa: E402

# load_agent's refusal at seq 28 and 30, as the run's log holds it (shortened to its first finding)
LOAD_REFUSED = json.dumps({'ok': False, 'spec_hash': 'sha256:91d772c0', 'findings': [{'file': 'work/agent/access.yaml',
    'problem': 'access.yaml has no queries', 'fix': 'Write queries: ...'}], 'summary': 'Nothing was changed.'})


def _who():
    return Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset({'tools.read'}))


@pytest.fixture
def bench(tmp_path):
    guards._TURNS.clear()
    host_attempts._OPEN.clear()
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(_who())
    yield products.owned(_who(), wid), wid, {'access.yaml': 'queries: []\n'}
    guards._TURNS.clear()


def _guarded(name, ran, folder, **wrap):
    from pydantic import BaseModel, ConfigDict

    class Args(BaseModel):
        model_config = ConfigDict(extra='allow')

    @tool(ToolSpec(name=name, version='1', input_model=Args, scopes=('tools.read',), effect=EffectClass.READ, approval=NEVER))
    async def run(action, ctx):
        ran.append(dict(folder))
        loads = folder['access.yaml'] in ('', 'queries: {}\n')
        return ToolOutcome.success(model_result=json.dumps({'ok': True})) if loads else \
            ToolOutcome.no_effect_failure(model_result=LOAD_REFUSED)
    return guards.guarded(run, **wrap)


def _send(binding, store, wid, folder, run, n, args=None):
    import hashlib

    async def workbench():   # the host's digest stands in: what the folder holds, changed by every edit
        return hashlib.sha256(json.dumps(folder, sort_keys=True).encode()).hexdigest()[:16]
    deps = SimpleNamespace(attempts=host_attempts.recorder(store, wid, run, workbench=workbench))
    action = SimpleNamespace(prepared=SimpleNamespace(call_key=(run, f'call-{n}'), tool='load_agent', args=args or {}),
                             idempotency_key=f'op-{run}-{n}', generation=0)
    return asyncio.run(binding.fn(action, SimpleNamespace(deps=deps)))


def _error(outcome):
    return json.loads(outcome.model_result).get('error')


def test_an_edited_folder_lifts_the_repeat_refusal_of_load_agent_and_an_unchanged_retry_is_still_caught(bench):
    store, wid, folder = bench
    ran = []
    load = _guarded('load_agent', ran, folder, reads_workbench=True)
    # seq 28 and 30: two loads of the same folder, refused for the same reason
    assert _send(load, store, wid, folder, 'run-3', 1).kind is OutcomeKind.NO_EFFECT_FAILURE
    assert _send(load, store, wid, folder, 'run-3', 2).kind is OutcomeKind.NO_EFFECT_FAILURE
    # an unchanged retry is still the same call: refused before the body runs, and recorded
    third = _send(load, store, wid, folder, 'run-3', 3)
    assert _error(third) == guards.REPEATED_CALL and len(ran) == 2
    assert "a change to the workbench's files" in json.loads(third.model_result)['reason'], 'the reason names what lifts it'
    rows, _ = host_attempts.read_attempts(store, wid)
    assert rows[-1]['code'] == guards.REPEATED_CALL
    # seq 50: the designer rewrites access.yaml (still refused by the old loader): the edited folder is a new call, so it runs
    folder['access.yaml'] = '# This agent reads no database: the export is pasted or attached in the chat.\n'
    assert _error(_send(load, store, wid, folder, 'run-3', 4)) is None and len(ran) == 3
    # seq 63: emptied: runs again, and (with fix 1) loads
    folder['access.yaml'] = ''
    assert _send(load, store, wid, folder, 'run-3', 5).kind is OutcomeKind.SUCCESS and len(ran) == 4


def test_a_tool_keyed_on_its_arguments_alone_is_not_lifted_by_a_workbench_edit(bench):
    """The attack: a tool with real arguments keeps its guard; an edit elsewhere on the workbench is not a way past it."""
    store, wid, folder = bench
    ran = []
    named = _guarded('try_named_query', ran, folder)
    for n in (1, 2):
        _send(named, store, wid, folder, 'run-1', n, {'name': 'orders'})
    folder['access.yaml'] = 'queries: [1]\n'
    assert _error(_send(named, store, wid, folder, 'run-1', 3, {'name': 'orders'})) == guards.REPEATED_CALL and len(ran) == 2


def test_without_a_workbench_read_the_call_is_keyed_on_its_arguments_as_before(bench):
    store, wid, folder = bench
    ran = []
    load = _guarded('load_agent', ran, folder, reads_workbench=True)

    def send(n):
        deps = SimpleNamespace(attempts=host_attempts.recorder(store, wid, 'run-1'))
        action = SimpleNamespace(prepared=SimpleNamespace(call_key=('run-1', f'call-{n}'), tool='load_agent', args={}),
                                 idempotency_key=f'op-{n}', generation=0)
        return asyncio.run(load.fn(action, SimpleNamespace(deps=deps)))
    send(1), send(2)
    folder['access.yaml'] = 'tables: []\n'
    assert _error(send(3)) == guards.REPEATED_CALL, 'an unreadable state never lifts the refusal'


def test_the_three_tools_that_read_the_workbench_are_keyed_on_it():
    import inspect
    from brain import exam_tools, load_agent_tool, trial_tools
    for module, name in ((load_agent_tool, 'load_agent'), (trial_tools, 'try_agent'), (exam_tools, 'run_exam')):
        assert f'{name} = guarded({name}' in inspect.getsource(module) and 'reads_workbench=True' in inspect.getsource(module)


# 4: every refusal and note a p14 tool returns names only what p14 offers ---------------------------------------------------
def _p14_lacks():
    import glob
    import re
    from brain.tool_text import P14_SPILL_READERS, P14_TOOLS
    names = set()
    for path in glob.glob('clients/brain/src/brain/**/*.py', recursive=True) + glob.glob('agentogami/**/*.py', recursive=True):
        names |= set(re.findall(r"ToolSpec\(\s*name\s*=\s*['\"]([a-z_.]+)['\"]", open(path, encoding='utf-8').read()))
    lacks = {name for name in names if '_' in name and name not in {*P14_TOOLS, *P14_SPILL_READERS}}
    assert {'propose_agent_ops', 'propose_named_query', 'try_draft', 'create_task'} <= lacks
    return re.compile(r'\b(' + '|'.join(sorted(lacks)) + r')\b')


def _texts(path):
    """Every string literal of a module that is not a docstring: the words its code can return."""
    import ast
    tree = ast.parse(open(path, encoding='utf-8').read())
    docs = {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body
            and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in docs]


def test_the_batch_paths_words_reach_a_load_agent_reply_in_the_folders_words_only():
    lacks = _p14_lacks()
    for path in ('agentogami/hosts/brain_designer_ops.py', 'clients/brain/src/brain/designer_destination.py'):
        for text in _texts(path):
            if text == 'skill_search':   # a spec key, never words for the designer
                continue
            left = lacks.findall(agent_folder.in_folder_words(text))
            assert not left, (path, left, text[:160])


def test_a_load_reply_translates_the_designers_words_and_never_the_data():
    from brain.designer_destination import ASSUMED_NOTE, _load_reply
    reply = json.loads(_load_reply(False, 'ab', [{'file': 'work/agent/agent.yaml', 'problem': 'refused by add_knowledge',
        'fix': 'Send propose_agent_ops again', 'current': 'set_purpose is data here'}], 'summary',
        notes=['queries.x: record it with record_setting assumed'], assumed=ASSUMED_NOTE,
        profile={'queries.x': {'note': 'add_knowledge'}}))
    text = json.dumps({key: reply[key] for key in ('findings', 'notes', 'assumed')})
    assert not _p14_lacks().findall(text.replace('set_purpose is data here', '')), text
    assert reply['findings'][0]['current'] == 'set_purpose is data here' and reply['profile'] == {'queries.x': {'note': 'add_knowledge'}}


def test_every_words_try_agent_can_refuse_with_name_only_what_p14_offers():
    from agentogami.hosts import agent_trial, draft_trial as dt
    lacks = _p14_lacks()
    said = [dt.NO_FOLDER_DRAFT, dt.FIX_FOLDER, dt.NO_DOCUMENTS, dt.TOO_MANY_DOCUMENTS, dt.ONE_AT_A_TIME, dt.NOT_DESIGN, dt.WOKEN,
            dt.NOT_STAFF, agent_trial.unsupported_refusal(['the web'])]
    for text in said:
        # AgentTrials.answer says try_draft's own refusals as try_agent's
        left = lacks.findall(text.replace('try_draft refused', 'try_agent refused'))
        assert not left, (left, text)


# 5: a tool's sibling files, and the purity check's words in the folder's file names ----------------------------------------
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: E402,F401  (fixtures)

CALC = 'def calculate(operation: str, values: str) -> dict:\n    """Exact sums."""\n    return {"result": values}\n'
CALC_TESTS = ('from calculate import calculate\n\n\ndef test_sums():\n    assert calculate("sum", "1")["result"] == "1"\n\n\n'
              'def test_rejects_bad():\n    assert calculate("x", "")["result"] == ""\n')


def test_a_test_file_that_imports_its_own_tool_is_told_the_tests_run_beside_it():
    """seq 28: `from calculate import calculate` in calculate's tests was refused as 'not stdlib and not vetted'. both test
    runners accept that import since (4), so the folder no longer refuses it either; `import calculate` is still told."""
    _, found = agent_folder.parse({'agent.yaml': AGENT, 'instructions.md': INSTRUCTIONS, 'tools/calculate.py': CALC,
                                   'tools/calculate_test.py': CALC_TESTS})
    assert found == []
    plain_import = 'import calculate\n' + CALC_TESTS.split('\n', 1)[1]
    _, found = agent_folder.parse({'agent.yaml': AGENT, 'instructions.md': INSTRUCTIONS, 'tools/calculate.py': CALC,
                                   'tools/calculate_test.py': plain_import})
    [item] = found
    assert item['file'] == 'work/agent/tools/calculate_test.py' and item['line'] == 1
    assert 'same module' in item['problem'] and 'Remove the line' in item['fix'] and 'calculate(' in item['fix']


def test_a_tool_that_imports_a_sibling_file_is_told_to_carry_the_helper_itself():
    figures = ('from calculate import calculate\n\n\ndef weekly_figures(text: str) -> dict:\n    """Weekly totals."""\n'
               '    return calculate("sum", text)\n')
    _, found = agent_folder.parse({'agent.yaml': AGENT, 'instructions.md': INSTRUCTIONS, 'tools/calculate.py': CALC,
                                   'tools/calculate_test.py': CALC_TESTS.split('\n', 1)[1],
                                   'tools/weekly_figures.py': figures, 'tools/weekly_figures_test.py': 'def test_a():\n    pass\n'})
    [item] = [item for item in found if item['file'] == 'work/agent/tools/weekly_figures.py']
    assert 'one file' in item['problem'] and 'calculate' in item['problem']
    assert 'Copy' in item['fix'] and 'tools/weekly_figures.py' in item['fix']


def test_an_impure_tool_is_named_by_the_designers_own_file_not_the_scaffolds(owned):
    from tests.hosts.test_lean_load_agent import UC09, Rig
    products, store, wid, alice = owned
    rig = Rig(products, store, wid, alice)
    tests = UC09['tools/weekly_figures_test.py'] + '\n\ndef test_reads():\n    assert re._compile\n'
    loaded = rig.load('k1', {**UC09, 'tools/weekly_figures_test.py': 'import re\n' + tests})
    [item] = [item for item in loaded['findings'] if 'not pure' in item['problem']]
    assert 'tools/weekly_figures_test.py' in item['problem'] and 'test_tool.py' not in item['problem'].replace(
        'weekly_figures_test.py', ''), item


# 6: test_scaffold of a version not staged yet says so, never "could not be authorized" ---------------------------------------
def test_a_test_of_a_version_not_staged_yet_names_the_newest_version_instead_of_could_not_be_authorized(owned):
    """seq 116: test_scaffold(weekly_figures, version 6) before load_agent (seq 118) staged version 6 answered "This call could
    not be authorized."; the same call passed at seq 119. Not a flaky authorisation: a refusal without its reason."""
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.scaffold_execution import capture
    from tests.hosts.test_lean_load_agent import UC09, Rig
    products, store, wid, alice = owned
    rig = Rig(products, store, wid, alice)
    rig.load('k1', UC09)   # stages weekly_figures version 1
    with pytest.raises(GuardViolation) as refused:
        capture(products, alice, wid, 'weekly_figures', 2)
    reason = getattr(refused.value, 'model_reason', None)
    assert reason and 'version 2' in reason and 'newest staged version is 1' in reason, reason
    assert not _p14_lacks().findall(reason), reason
    with pytest.raises(GuardViolation) as never:
        capture(products, alice, wid, 'no_such_tool', 1)
    assert 'no staged tool no_such_tool' in (getattr(never.value, 'model_reason', None) or ''), never.value
    assert capture(products, alice, wid, 'weekly_figures', 1)['version'] == 1, 'the staged version is still captured'


# 1 (b): the designer can take a part out of the folder: an empty file is no file ---------------------------------------------
def test_an_emptied_tool_file_takes_the_tool_out_of_the_folder_as_a_removed_file_would():
    """p14 has no delete (P14_TOOLS: ws_write, ws_edit, ...): a file written empty is read as absent, so a tool, its tests or
    access.yaml can be taken out with ws_write alone. A file the format needs (instructions.md) is still missing when empty."""
    files = {'agent.yaml': AGENT, 'instructions.md': INSTRUCTIONS, 'tools/calculate.py': '', 'tools/calculate_test.py': '\n',
             'access.yaml': ''}
    folder, found = agent_folder.parse(files)
    assert found == [] and folder.tools == {} and folder.access is None
    _, missing = agent_folder.parse({**files, 'instructions.md': '  \n'})
    assert [item['problem'] for item in missing] == ['the folder has no instructions']


def test_the_format_the_prompt_shows_says_where_tables_go_and_that_an_empty_file_is_none():
    assert 'empty file' in agent_folder.FORMAT and 'queries:' in agent_folder.FORMAT
    assert 'or free-SQL `tables`' not in agent_folder.FORMAT
