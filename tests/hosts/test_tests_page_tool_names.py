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
