"""The brain is told, from what ran, how many self-test cases read the client's real database.

Live: 5, 8 and 11 cases of three self-tests read the client's real database through governed free SQL (the platform's
per-case line "this case read the client's real database, read only, through ask_database"), but that line reached only the
critic, and twice the brain told the client the test "ran on made-up sample data, not your real database". Now the self-test's
facts (`hosts/brain._latest_evaluation`, which read_agent_quality returns and the status line renders) carry one bounded line
counted from the stored per-case lines the engine wrote, never from the model's words. Pure: no database.
"""
from agentogami.hosts.quality_evidence import REAL_DATABASE_LINE, data_read_line, real_database_cases

LINE = REAL_DATABASE_LINE.format(tool='ask_database')


def _case(result='passed', *lines):
    return {'id': 'c', 'result': result, 'evidence': [f'{result}: "The answer gives the count."', *lines]}


def test_the_line_counts_the_cases_that_read_the_clients_real_database_and_the_rest_ran_in_the_test_world():
    """E1 of the live run: 13 cases, 5 of them with the real-database line."""
    cases = [_case('passed', LINE) for _ in range(5)] + [_case() for _ in range(8)]
    assert real_database_cases(cases) == 5
    assert data_read_line(cases) == ("5 of 13 cases read the client's real database (read only, through the agent's own SQL "
                                     "tool); the other 8 ran in the test world only.")


def test_without_a_real_database_read_the_line_says_test_world_only():
    cases = [_case(), _case('failed')]
    assert real_database_cases(cases) == 0
    assert data_read_line(cases) == "No case read the client's real database; all 2 ran in the test world only."
    assert data_read_line([]) is None, 'no case: no line'


def test_every_case_read_the_real_database():
    assert data_read_line([_case('passed', LINE), _case('failed', LINE)]) == (
        "All 2 cases read the client's real database (read only, through the agent's own SQL tool).")


def test_only_the_engines_own_line_counts_never_words_a_model_wrote():
    """Attack: the judge's verdict lines are its words behind a result prefix, so a judge (or an answer it quotes) that says the
    case read the real database does not count it; a case counts once however many reads it made; a malformed row is skipped."""
    quoted = _case('passed', 'passed: "' + LINE + '"')
    told = {'id': 'c', 'result': 'passed', 'evidence': ['failed: "' + LINE + '"'], 'answer': LINE}
    twice = _case('passed', LINE, REAL_DATABASE_LINE.format(tool='ask_orders'))
    assert real_database_cases([quoted, told, twice, 'not a case', {'evidence': 'not a list'}]) == 1


def test_the_status_line_says_it_only_when_a_case_read_the_real_database():
    """The status line grows only for an agent whose self-test read the client's database; read_agent_quality always has it."""
    from brain.phases import render_phase_block
    from tests.hosts.test_brain_phases import evaluate, full
    report = evaluate(full())
    base = {'evaluation_id': 'ev5', 'phase': 'completed', 'not_passing': [],
            'totals': {'passed': 4, 'failed': 0, 'undecided': 0, 'no_result': 0, 'invalid': 0, 'of': 4}}
    plain = render_phase_block(report, evaluation=base)
    none = "No case read the client's real database; all 4 ran in the test world only."
    assert render_phase_block(report, evaluation={**base, 'real_database_cases': 0, 'data_read': none}) == plain
    some = "1 of 4 cases read the client's real database (read only, through the agent's own SQL tool); the other 3 ran in the test world only."
    shown = render_phase_block(report, evaluation={**base, 'real_database_cases': 1, 'data_read': some})
    assert some in shown and shown != plain
