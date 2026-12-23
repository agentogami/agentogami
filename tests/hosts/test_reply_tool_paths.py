"""the paths a designer actually takes: a `-> Reply` tool must pass every gate from the file it writes to the built agent's
answer.

Found live (home stack, lean pack p14, 2026-11-26): the designer wrote `def weekly_report(export: File, week_start: str = "") ->
Reply:` as the format line told it, `load_agent` refused it as "not pure ... annotate it with one of -> bool, -> dict, ...", the
designer changed it to `-> str`, and no reply tool reached the built agent in 25 runs. The purity rule (`hosts/pure_tools.py`,
) knew only the six plain return types; it gates `load_agent` (p14), `test_scaffold` on the workbench (both packs) and a try
(`trial_parts.left_out`). Here, each gate on the way:

- the purity rule takes `-> Reply`, and its refusal names Reply among the accepted annotations;
- the scaffold's own test driver runs a reply tool's tests (it defines `Reply`);
- p14: `load_agent` on a folder whose tool says `-> Reply` waits for its test (not "not pure"), then switches on the module whose
  declaration says `reply: true`, and a try does not refuse it;
- the module, staged as the passing test stages it from the folder's own manifest, reaches the built agent (`reply_tools`) and its
  self-test: the model's request offers the tool with the reply sentence, the model writes only the marker, the case run's saved
  answer holds the report, and the case passes on it (the checker and the judge read the run's saved answer, never the marker).
"""
import json

import pytest

from agentogami import custom_tools
from agentogami.hosts.custom_tools import module_for
from agentogami.hosts.pure_tools import impurity
from brain import agent_folder
from tests.hosts.test_lean_load_agent import Rig, owned, principal, rigs  # noqa: F401  (fixtures)
from tests.hosts.test_tool_conversation_files import _driver_run
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401

PURPOSE = 'The weekly report, ready to send.'
CODE = ('import csv\n\n\n'
        'def weekly_report(export: File, week_start: str = "") -> Reply:\n'
        '    """The weekly report, ready to send."""\n'
        '    rows = [row for row in csv.DictReader(export.splitlines()) if not week_start or row["week"] == week_start]\n'
        '    total = round(sum(float(row["revenue"]) for row in rows), 2)\n'
        '    return "Weekly report " + (week_start or "all weeks") + "\\n\\nRevenue: " + str(total) + "\\nOrders: " + str(len(rows))\n')
TESTS = ('def test_reports_the_week():\n'
         '    text = weekly_report(File("week,revenue\\n2026-07-27,1.5\\n2026-07-27,2.25\\n"), "2026-07-27")\n'
         '    assert isinstance(text, str) and "Revenue: 3.75" in text\n\n\n'
         'def test_refuses_an_export_without_revenue():\n'
         '    try:\n        weekly_report(File("week\\n2026-07-27\\n"))\n    except KeyError:\n        return\n'
         '    raise AssertionError("no refusal")\n')
MANIFEST = agent_folder.tool_manifest('weekly_report', 1, PURPOSE)


def test_the_purity_rule_takes_reply_and_its_refusal_names_it():
    assert impurity(MANIFEST, CODE, TESTS) is None
    why = impurity(MANIFEST, CODE.replace('-> Reply', ''), TESTS)
    assert why is not None and '-> Reply' in why and '-> dict' in why


def test_the_scaffold_driver_runs_a_reply_tools_own_tests(tmp_path):
    passed, ran = _driver_run(tmp_path, CODE, TESTS, {})
    assert passed, ran.stderr.decode()[-1500:]


FOLDER = {'agent.yaml': 'name: Harbourside weekly report\n',
          'instructions.md': 'Write the weekly report from the export the manager gives you; place the tool\'s report.\n',
          'tools/weekly_report.py': CODE, 'tools/weekly_report_test.py': TESTS}


def test_load_agent_takes_a_reply_tool_and_switches_on_its_reply_module_once_tested(rigs):
    folder, _ = rigs
    first = folder.load('k1', FOLDER)
    [waiting] = first['findings']
    assert 'not pure' not in json.dumps(first), first
    assert waiting['test_scaffold'] == [{'task': 'task_wb', 'name': 'weekly_report', 'version': 1}], first
    from brain.ext.scaffold import approval_hash
    source_hash = approval_hash(folder.store, folder.wid, 'weekly_report', 1)
    module = module_for(MANIFEST, CODE, source_hash)
    folder.passed('weekly_report', 1, module)
    second = folder.load('k2', FOLDER)
    assert second['ok'] is True and folder.draft().spec['tools']['modules'] == [module], second
    declaration = custom_tools.declaration_of(MANIFEST, CODE, source_hash)
    assert custom_tools.module_name(declaration) == module and declaration['reply'] is True
    [tool] = custom_tools.custom_tool(declaration)
    assert tool.spec.reply is True and '[[result:weekly_report]]' in tool.fn.__doc__


def test_a_try_does_not_refuse_a_reply_tool(tmp_path):
    from agentogami.hosts.custom_tools import stage
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.trial_parts import left_out, refused_parts
    root = tmp_path / 'client'
    (root / 'src').mkdir(parents=True)
    module = stage(root, MANIFEST, CODE, 'sha256:' + 'e' * 64)
    import sys
    sys.path.insert(0, str(root / 'src'))
    try:
        spec = AgentSpec.model_validate({'spec_version': 1, 'name': 'a', 'version': '1', 'profile': 'assist', 'instructions': 'Answer.',
            'models': {'main': {'model': 'anthropic:claude-opus-4-6', 'max_output_tokens': 1000}}, 'tools': {'modules': [module]}})
        assert refused_parts(spec, root) == [] and left_out(spec, root) == ()
    finally:
        sys.path.remove(str(root / 'src'))


P13_CODE = ('def weekly_report(revenue: str, week: str = "") -> Reply:\n'
            '    """The weekly report, ready to send."""\n'
            '    total = round(sum(float(item) for item in revenue.split()), 2)\n'
            '    return "Weekly report " + (week or "all weeks") + "\\n\\nRevenue: " + str(total)\n')
P13_TESTS = ('def test_reports_the_week():\n    assert "Revenue: 3.75" in weekly_report("1.5 2.25", "2026-07-27")\n\n\n'
             'def test_rejects_a_revenue_that_is_not_a_number():\n'
             '    try:\n        weekly_report("ten")\n    except ValueError:\n        return\n'
             '    raise AssertionError("no refusal")\n')


@pytest.mark.postgres
def test_p13_a_proposed_reply_tool_is_tested_on_the_workbench_without_a_card_and_registered_with_its_flag(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch):
    """p13's path: propose_domain_tool, then test_scaffold on the workbench (the purity gate decides there is no card), then the
    engine registers the module from the tested files with `reply: true`."""
    from tests.hosts.test_pure_tool_journey import WORDS, _harness, _operations, _test, manifest
    from agentogami.testing.census.models import Text, ToolCall
    from test_database_design_journey import _tool_results

    def steps(capture):
        return [ToolCall('record_needs', {'statements': WORDS}),
                ToolCall('propose_domain_tool', {'name': 'weekly_report', 'code': P13_CODE, 'tests': P13_TESTS,
                                                 'manifest': json.dumps(manifest(name='weekly_report'))}), Text('Proposed'),
                _test(name='weekly_report')(capture), Text('Tested')]

    async def body(h, capture):
        await h.turn('propose')
        said = _tool_results(capture['model'], 'propose_domain_tool')
        assert said, 'no propose_domain_tool result'
        proposed = json.loads(said[-1]) if said[-1].lstrip().startswith('{') else {'raw': said[-1]}
        assert proposed.get('ok') is True, proposed
        tested = await h.turn('test')
        assert await h.pending() == [], 'a reply tool is pure: its tests need no card'
        [operation] = await _operations(h.host, tested)
        assert (operation['tool'], operation['status']) == ('test_scaffold', 'succeeded') and operation['preconditions']['pure']
        source = (capture['brain_client'] / 'src' / proposed['module'] / '__init__.py').read_text(encoding='utf-8')
        assert custom_tools.read_declaration(proposed['module'], source)['reply'] is True, 'registered with its reply flag'
    _harness(brain_api_db, brain_client, tmp_path_factory, monkeypatch, steps, body)
