"""The calls the designer was refused for form in the
lean trial's live runs now succeed, in both profiles where the same code serves both (`propose_agent_ops`' batch path and the
lean `load_agent`). Where the platform keeps a fact about the call, the result says it; nothing blocks.

Each test replays the refusal the runs met (the review-fixes audit `refusals-audit-2026-11-25.md`, kept outside the repository). The refusals
that stay (a boundary, the confinement of designed tools, a real error) keep their own tests. No model, no network, no database.
"""
import pytest

from agentogami.hosts import brain_designer_ops as engine
from brain import agent_folder
from brain import designer_ops as ops
from tests.hosts.test_brain_designer_ops import EMBED, base, batch, purpose
from tests.hosts.test_lean_load_agent import GOAL, QUERY, STAFF, TOOL, TOOL_TESTS, UC08, UC09, UC22, Rig  # noqa: F401
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

CASE = 'a' * 64
CHANGES = ({'op': 'set_purpose', 'text': 'Answer shorter.', 'evidence': {'kind': 'test', 'text': f'case:{CASE}'}},
           {'op': 'set_guardrail', 'setting': 'model_requests', 'value': 20, 'evidence': {'kind': 'test', 'text': f'case:{CASE}'}},
           {'op': 'set_model', 'role': 'main', 'model': 'm:other', 'max_output_tokens': 500,
            'evidence': {'kind': 'test', 'text': f'case:{CASE}'}})


@pytest.fixture
def rig(owned):
    products, store, wid, alice = owned
    return Rig(products, store, wid, alice)


# lean2-uc09-p14 call 71, lean4-uc08-p14 call 131: "instructions.md changes a built agent, so it needs a why" -----------------
@pytest.mark.parametrize('item', CHANGES, ids=[item['op'] for item in CHANGES])
def test_a_built_agents_change_without_a_why_lands_and_its_history_says_none_was_given(item):
    applied = engine.apply_ops(base(), batch(item), defaults=EMBED, improving=True)
    [line] = applied.history
    assert line['why'] == ops.NO_WHY and line['case'] == CASE and line['kind'] == 'test'


# lean4-uc08-p14 call 135: "instructions: String should have at most 200 characters" (the why) --------------------------------
def test_a_long_or_many_line_why_lands_and_the_history_keeps_it_as_one_line():
    long_why = 'The assistant named the wrong person.\nThe new data-access document says who to refer to. ' + 'x' * 300
    applied = engine.apply_ops(base(), batch({**CHANGES[0], 'why': long_why}), defaults=EMBED, improving=True)
    [line] = applied.history
    assert '\n' not in line['why'] and line['why'].startswith('The assistant named the wrong person. The new data-access')
    assert len(line['why']) <= 200
    ops.HistoryEntry.model_validate({'seq': 1, 'batch': 1, 'before': 'h1', 'after': 'h2', **{key: line[key] for key in (
        'part', 'setting', 'what', 'why', 'kind', 'case', 'evidence')}})   # what a stored history holds, as before


# lean2-uc09-p14 calls 24, 26, 71 and lean4-uc08-p14 call 71: "assumed: String should have at most 500 characters" ----------------
ASSUMED = tuple(f'Condition {n}, the report week is the latest week in the file unless the person names another one.'
                for n in range(1, 9))


def test_an_assumed_list_longer_than_500_characters_is_recorded_whole_by_a_batch():
    value = '\n'.join(ASSUMED)
    assert len(value) > 500
    applied = engine.apply_ops(base(), batch({'op': 'record_setting', 'setting': ops.ASSUMED_SETTING, 'value': value,
                                              'evidence': {'kind': 'page', 'text': 'work/agent/agent.yaml'}}), defaults=EMBED)
    assert [entry.value for entry in applied.entries] == [value]


def test_an_assumed_list_longer_than_500_characters_loads_from_the_folder(rig):
    files = {**UC22, 'agent.yaml': UC22['agent.yaml'] + 'assumed:\n' + ''.join(f'  - {line}\n' for line in ASSUMED)}
    loaded = rig.load('k1', files)
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    assert ops.design_assumptions(rig.draft()) == ASSUMED


# lean2-uc09-p14 calls 24, 26 and lean8-uc09-p14 calls 52, 55, 58: "audience internal (staff only) needs the client's own sentence"
def test_an_internal_audience_without_the_clients_sentence_loads_and_the_reply_says_who_it_serves(rig):
    files = {**UC08, 'agent.yaml': 'name: Brindle & Oak sales questions\naudience: internal\n'}
    loaded = rig.load('k1', files, said=(GOAL, STAFF), queries={'run_sql': QUERY})
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    assert any('audience' in note and 'customer' in note and 'build card' in note for note in loaded['notes']), loaded
    # the boundary stays: without the client's words the agent is not made internal; the build card asks them
    assert 'audience' not in rig.draft().spec and ops.design_audience(rig.draft()) is None
    assert rig.draft().spec['instructions'] == UC08['instructions.md'].strip(), 'the rest of the folder landed'


# lean2-uc09-p14 calls 24, 26 and lean8-uc09-p14 calls 52, 55, 58: a tool's tests importing the tool's own function by its name,
# which both test runners resolve since (4), was still refused by the folder ("there is no module weekly_figures to import")
def test_a_tool_test_importing_the_tools_own_function_by_its_name_is_no_finding():
    tests = 'from weekly_figures import weekly_figures\n\n\n' + TOOL_TESTS
    folder, found = agent_folder.parse({**UC09, 'tools/weekly_figures_test.py': tests})
    assert found == [], found
    assert folder.tools['weekly_figures']['tests'] == tests
    # a sibling file is still not carried with the tool, and the finding says so
    sibling = 'from helpers import parse\n\n\n' + TOOL_TESTS
    _, found = agent_folder.parse({**UC09, 'tools/weekly_figures_test.py': sibling, 'tools/helpers.py': 'def parse():\n    pass\n'})
    assert any('another file of the folder' in item['problem'] for item in found), found
