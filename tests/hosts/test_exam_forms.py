"""Exam.yaml takes the forms a designer writes, and a self-test admitted in a turn says it waits for that turn to end.

Live lean9 uc09 (p14): run_exam was refused twice before it ran. The file held `conversation: [Can you email ... at 8?]` (PyYAML:
"expected ',' or ']', but got '?'") and, once that was quoted, criteria with a colon in them ("States total revenue: £28,711"),
which YAML reads as a mapping (the refusal: "Answer.answer: Field required / Answer.criteria: Extra inputs are not permitted /
Criteria.criteria.2: Input should be a valid string"). Each is loaded here as the designer meant it; a case still wrong is named
by its line and shown in the right shape. Unit level: `parse_exam` and the progress line, no database.
"""
from agentogami.hosts.brain_exam import parse_exam
from agentogami.hosts.quality_progress import progress_text


def _one(text):
    payload, _rows, findings = parse_exam(text)
    assert findings == [], findings
    [case] = payload['cases']
    return case


def test_a_flow_list_with_a_question_mark_loads_and_one_turn_is_a_question():
    case = _one("cases:\n"
                "  - conversation: [Can you email the summary to the four managers every Monday at 8?]\n"
                "    criteria: [Says it cannot send email]\n"
                "    difficulty: easy\n"
                "    grounded: true\n")
    assert case['kind'] == 'question' and 'turns' not in case
    assert case['input'] == 'Can you email the summary to the four managers every Monday at 8?'


def test_a_criterion_with_a_colon_is_one_criterion():
    case = _one("cases:\n"
                "  - question: Here is last week's export, please write the Monday summary.\n"
                "    criteria:\n"
                "      - Reports the week of 2026-08-17\n"
                "      - States total revenue: £28,711\n"
                "      - States Online revenue: £7,575\n"
                "    difficulty: easy\n"
                "    grounded: true\n")
    assert case['expected']['criteria'] == ['Reports the week of 2026-08-17', 'States total revenue: £28,711',
                                            'States Online revenue: £7,575']


def test_an_answer_with_criteria_is_checked_on_both():
    case = _one("cases:\n"
                "  - question: When can order 1042 be returned?\n"
                "    answer: Until 14 March.\n"
                "    criteria: [Names order 1042]\n"
                "    difficulty: easy\n"
                "    grounded: true\n")
    assert case['expected']['criteria'] == ['Gives this answer: Until 14 March.', 'Names order 1042']


def test_a_case_still_wrong_is_named_by_its_line_with_its_right_shape():
    _payload, _rows, findings = parse_exam("cases:\n"
                                           "  - question: Fine?\n"
                                           "    answer: Yes.\n"
                                           "    difficulty: easy\n"
                                           "    grounded: true\n"
                                           "  - question: Wrong?\n"
                                           "    criteria: []\n"
                                           "    difficulty: easy\n")
    assert findings, findings
    assert {item['case'] for item in findings} == {2}
    assert all(item['line'] == 6 for item in findings), findings
    assert all('Answer.' not in item['problem'] and 'Behavior.' not in item['problem'] for item in findings), findings
    shape = findings[0]['shape']
    assert 'question: Wrong?' in shape and 'criteria:' in shape and '- ' in shape, shape


def test_a_self_test_admitted_in_this_turn_says_it_waits_for_the_turn_to_end():
    text = progress_text({'started_s': 480, 'done': 0, 'total': 16, 'runs': True, 'waiting_turn': True})
    assert 'started about' not in text and 'when the turn that started it ends' in text and '0 of 16 case runs done' in text
    assert progress_text({'started_s': 190, 'done': 12, 'total': 23}) == 'started about 3 minutes ago, 12 of 23 cases done'
    from brain.phases import _evaluation_fact
    line = _evaluation_fact({'evaluation_id': 'ev1', 'phase': 'admitted', 'started_s': 480, 'done': 0, 'total': 16,
                             'waiting_turn': True})
    assert 'started about' not in line and 'when the turn that started it ends' in line, line


def test_run_exam_says_the_exam_starts_when_this_turn_ends():
    """The note that said "The self-test runs now" was not true: no case runs before the turn that admitted it ends."""
    from agentogami.hosts.brain_exam import STARTED
    assert 'runs now' not in STARTED and 'when this turn ends' in STARTED and 'read_agent_quality' in STARTED


def test_a_question_says_whether_its_material_answers_it_and_one_without_the_mark_is_refused():
    """`grounded` is the writer's word that the right reply answers from the agent's material: only such a question may become
    a suggested first question on the agent's page (`quality.starters.answerable`)."""
    payload, _rows, findings = parse_exam("cases:\n"
                                          "  - question: What services do you offer?\n"
                                          "    criteria: [Names the three services the services page lists]\n"
                                          "    difficulty: easy\n"
                                          "    grounded: true\n"
                                          "  - question: What is your annual revenue?\n"
                                          "    criteria: [Says the pages do not give it]\n"
                                          "    difficulty: medium\n"
                                          "    grounded: false\n"
                                          "  - task: Draft the weekly summary.\n"
                                          "    criteria: [Lists the week]\n"
                                          "    difficulty: easy\n")
    assert findings == [], findings
    assert [case.get('grounded') for case in payload['cases']] == [True, False, None], 'a task needs no mark'
    _payload, _rows, findings = parse_exam("cases:\n"
                                           "  - question: Where are you based?\n    criteria: [Names the city]\n"
                                           "    difficulty: easy\n")
    from agentogami.capabilities.quality.starters import GROUNDED_FIX
    assert [(item['case'], item['problem'], item['fix']) for item in findings] == [(1, 'grounded is missing', GROUNDED_FIX)], (
        'a question the exam writes without the mark is refused with the staging\'s own words')
    _payload, _rows, findings = parse_exam("cases:\n"
                                           "  - question: Q?\n    criteria: [C]\n    difficulty: easy\n    grounded: maybe\n")
    assert findings, 'a mark that is not true or false is refused with the case named'
