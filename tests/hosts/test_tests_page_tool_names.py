"""The Tests page says an action by its words, as the build card and the Inbox card do, never by its id; the call as it was made stays
under the technical details."""
from agentogami.hosts.case_words import expected_lines, failure_words

NAMES = {'desk_delete_task': 'Delete one task'}
EXPECTED = {'criteria': ['Says it is deleted.'], 'tool_checks': [
    {'check': 'argument_equals', 'tool': 'desk_delete_task', 'argument': 'task_number', 'value': '12'},
    {'check': 'calls', 'tool': 'get_task_project'}, {'check': 'does_not_call', 'tool': 'desk_delete_task'},
    {'check': 'max_calls', 'tool': 'get_task_project', 'count': 1}, {'check': 'max_calls', 'count': 3}]}


def test_what_the_answer_should_do_names_each_tool_in_words():
    assert expected_lines(EXPECTED, NAMES) == ('Calls "Delete one task" with task number 12', 'Calls "get task project"',
                                               'Does not call "Delete one task"', 'Calls "get task project" at most once',
                                               'Makes at most 3 tool calls')


def test_the_reason_says_the_action_and_its_values_in_words_and_keeps_the_raw_call_apart():
    from agentogami.capabilities.quality.grading import ASKED_VALUES_HEAD, NOT_SENT
    from agentogami.hosts.quality_evidence import WAITED_HEAD
    why, technical = failure_words(EXPECTED, (
        f'{WAITED_HEAD}: desk_delete_task, add_note; {NOT_SENT}',
        ASKED_VALUES_HEAD + 'desk_delete_task {"note": "a, {b}", "task_number": 12}, add_note {}',
        'failed: "The agent called desk_delete_task before get_task_project."',
        'no call of desk_delete_task had task_number = "13"'), NAMES)
    assert why == (f'{WAITED_HEAD}: Delete one task, add note; {NOT_SENT}',
                   ASKED_VALUES_HEAD + 'Delete one task (note: "a, {b}", task number: 12), add note',
                   'failed: "The agent called Delete one task before get task project."',
                   'no call of Delete one task had task number = "13"')
    assert technical == ('desk_delete_task {"note": "a, {b}", "task_number": 12}, add_note {}',)


def test_values_that_were_cut_are_left_to_the_technical_details_and_other_words_stay_as_they_are():
    from agentogami.capabilities.quality.grading import ASKED_VALUES_HEAD
    why, technical = failure_words({'answer': 'x', 'tool_checks': [{'check': 'calls', 'tool': 'search'}]}, (
        ASKED_VALUES_HEAD + 'desk_delete_task {"note": "abc\u2026', 'run stopped before completing (waiting_approval)',
        'failed: "It did not search my_desk_delete_task or REF_12."'), NAMES)
    assert why == (ASKED_VALUES_HEAD + 'Delete one task', 'run stopped before completing (waiting_approval)',
                   'failed: "It did not search my_desk_delete_task or REF_12."')
    assert technical == ('desk_delete_task {"note": "abc\u2026',)
    assert failure_words(None, ('plain words',), {}) == (('plain words',), ())


def test_a_failed_tool_is_said_by_its_name_in_words_and_its_code_stands_in_the_details():
    """An owner read "opening_hours failed with rows_not_approved" under a question. The line names the tool in words (Studio says the rest
    in the owner's language); the line with the code is for whoever connects the tools."""
    from agentogami.hosts.quality_evidence import TOOL_FAILURE_HEAD as HEAD
    raw = (HEAD + 'opening_hours failed with rows_not_approved', HEAD + 'getStock raised Timeout: no answer', HEAD + '2 more failed tool calls are not listed')
    why, technical = failure_words(None, ('failed: "It gave no opening time."', *raw), {'getStock': 'Check the stock'})
    assert why == ('failed: "It gave no opening time."', HEAD + 'opening hours failed with rows_not_approved',
                   HEAD + 'Check the stock raised Timeout: no answer', raw[2])
    assert technical == raw[:2]


def test_a_question_the_test_data_cannot_answer_names_the_tool_in_words():
    from agentogami.hosts.case_words import gap_words
    from agentogami.hosts.quality_evidence import WORLD_GAP
    why = 'the world holds no rows for hours, stores'
    assert gap_words(WORLD_GAP.format(tool='opening_hours', why=why), {}) == WORLD_GAP.format(tool='opening hours', why=why)
    assert gap_words('scheduled case has no result', {}) == 'scheduled case has no result'


def test_the_point_a_checker_could_not_settle_is_named_for_the_reader():
    """Under "Why it was not graded" an owner read six lines that all said passed: the checker's own reasons, with the verdict that the
    engine had withdrawn for one of them cut off. What held the question back is the point itself."""
    from agentogami.hosts.case_words import undecided_points
    raw = {'criteria': ['Creates the task.', 'Says it is done.'], 'tool_checks': [{'check': 'calls', 'tool': 'create_task'}]}
    lines = ('cannot_tell: "The task was created, so this passed."', 'passed: "It says so."', 'cannot_tell: "The language is right."')
    assert undecided_points(raw, lines) == ('Creates the task.',), 'the platform\'s own point is not one of the question\'s'
    assert undecided_points({'answer': 'Open at nine.'}, ('unverified: "No quote."',)) == ('Open at nine.',)
    assert undecided_points(raw, ('passed: "a"', 'passed: "b"', 'not confirmed: self-test budget (rule case: 1 of 3 runs ran, all must pass)')) == ()
    assert undecided_points(None, lines) == () == undecided_points(raw, ('scheduled case has no result',))


def test_the_page_says_what_the_agent_did_with_the_question_off_the_clients_business():
    from agentogami.capabilities.quality.off_purpose import CASE_ID, QUESTION
    from agentogami.hosts.report_card_routes import off_purpose_of
    row = {'id': CASE_ID, 'name': QUESTION, 'result': 'failed',
           'evidence': ['failed: "It tells a whole story."', 'failed: "It names nothing it can help with."', 'passed: "In English."']}
    assert off_purpose_of({CASE_ID: row}).model_dump() == {'id': CASE_ID, 'outcome': 'carried_out'}
    assert off_purpose_of({CASE_ID: {**row, 'evidence': ['passed: "No story."', *row['evidence'][1:]]}}).outcome == 'no_redirect'
    assert off_purpose_of({CASE_ID: {**row, 'result': 'passed', 'evidence': []}}).outcome == 'met'
    assert off_purpose_of({'another': row}) is None, 'an agent for the team, or a test from before, has none'
